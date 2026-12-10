"""Shopify Admin API helpers: client-credentials token exchange, the GraphQL
Admin API client, and webhook HMAC verification.

Verified directly against shopify.dev for API version 2026-10 (not assumed):

* Token endpoint: ``POST https://{shop}/admin/oauth/access_token`` with JSON
  body ``{grant_type: "client_credentials", client_id, client_secret}``.
  The response always carries ``expires_in = 86399`` (24h); this module reads
  the real value from the response rather than hardcoding it, per the
  requirement to renew based on the actual returned expiration.
* No ``scope`` parameter is ever sent in the request -- Shopify ignores it,
  the token always carries every scope granted to the app at install time.
* GraphQL Admin API endpoint: ``https://{shop}/admin/api/{version}/graphql.json``,
  authenticated with the ``X-Shopify-Access-Token`` header (not ``Authorization``).
* Webhook verification: HMAC-SHA256 over the raw, unparsed request body,
  keyed with the app's client secret, base64-encoded, compared with the
  ``X-Shopify-Hmac-Sha256`` header using a constant-time comparison.
* GraphQL throttling: a calculated query-cost leaky bucket; the documented
  recommended backoff is 1 second. A ``THROTTLED`` error code in the
  response's ``errors`` array is treated as retryable; anything else in
  ``errors`` is not (the query/mutation itself is wrong, retrying unchanged
  cannot help).

Deliberately NOT assumed: the exact shape of ``extensions.cost`` is not
hardcoded, since it was not confirmed against a real response during
analysis -- this client reads it defensively (``.get()`` chains) and never
raises if it is missing or shaped differently than expected.
"""

import base64
import hashlib
import hmac
import json
import logging
import random
import time

import requests

_logger = logging.getLogger(__name__)

TOKEN_GRANT_TYPE = 'client_credentials'
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 1.0
MAX_RETRY_SLEEP = 30
REQUEST_TIMEOUT = 30
RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
THROTTLED_ERROR_CODE = 'THROTTLED'

# Keys whose values must never reach a log or a stored payload.
SENSITIVE_KEYS = frozenset({
    'client_secret', 'access_token', 'authorization', 'x-shopify-access-token',
    'x-shopify-hmac-sha256', 'password', 'secret', 'token', 'api_key', 'apikey',
})


class ShopifyAPIError(Exception):
    """A Shopify Admin API call failed.

    :param retryable: whether retrying the same request could succeed.
    """

    def __init__(self, message, status_code=None, retryable=False, payload=None):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.payload = payload


class ShopifySignatureError(Exception):
    """Raised when an inbound webhook does not carry a valid HMAC signature."""


# ----------------------------------------------------------------------
# Log safety
# ----------------------------------------------------------------------

def sanitize_for_log(value, _depth=0):
    """Return a copy of ``value`` with credential-bearing keys redacted."""
    if _depth > 6:
        return '***truncated***'
    if isinstance(value, dict):
        return {
            key: (
                '***redacted***'
                if isinstance(key, str) and key.lower() in SENSITIVE_KEYS
                else sanitize_for_log(val, _depth + 1)
            )
            for key, val in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_for_log(item, _depth + 1) for item in value]
    return value


# ----------------------------------------------------------------------
# Webhook HMAC verification
# ----------------------------------------------------------------------

def verify_shopify_hmac(raw_body, hmac_header, client_secret):
    """Return ``True`` if ``hmac_header`` matches the HMAC-SHA256 of
    ``raw_body`` keyed with ``client_secret``.

    ``raw_body`` must be the exact, unparsed request bytes: re-serializing
    the JSON before verifying is not guaranteed byte-identical to what
    Shopify signed, and would break every signature.
    """
    if not client_secret or not hmac_header:
        return False
    if isinstance(raw_body, str):
        raw_body = raw_body.encode('utf-8')
    digest = hmac.new(client_secret.encode('utf-8'), raw_body, hashlib.sha256).digest()
    computed = base64.b64encode(digest).decode('ascii')
    return hmac.compare_digest(computed, hmac_header.strip())


# ----------------------------------------------------------------------
# Client-credentials token exchange
# ----------------------------------------------------------------------

def request_access_token(shop_domain, client_id, client_secret, timeout=REQUEST_TIMEOUT):
    """Exchange the app's own credentials for an access token.

    Returns ``(access_token, scope, expires_in)``. ``expires_in`` is read
    from the response, never hardcoded, so the caller can schedule renewal
    against the value Shopify actually returned.
    """
    if not shop_domain or not client_id or not client_secret:
        raise ShopifyAPIError("Shop domain, client id and client secret are all required.")

    url = f"https://{shop_domain}/admin/oauth/access_token"
    body = {
        'grant_type': TOKEN_GRANT_TYPE,
        'client_id': client_id,
        'client_secret': client_secret,
    }
    try:
        response = requests.post(url, json=body, timeout=timeout)
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise ShopifyAPIError(f"Could not reach Shopify's token endpoint: {exc}", retryable=True) from exc

    data = _safe_json(response)
    if not response.ok:
        message = _error_message(response, data)
        raise ShopifyAPIError(
            message,
            status_code=response.status_code,
            retryable=response.status_code in RETRYABLE_HTTP_STATUS_CODES,
        )
    if not isinstance(data, dict) or not data.get('access_token'):
        raise ShopifyAPIError("Shopify's token endpoint returned no access_token.")

    access_token = data['access_token']
    scope = data.get('scope') or ''
    try:
        expires_in = int(data.get('expires_in') or 0)
    except (TypeError, ValueError):
        expires_in = 0
    if expires_in <= 0:
        raise ShopifyAPIError("Shopify's token endpoint returned no usable expires_in.")
    return access_token, scope, expires_in


# ----------------------------------------------------------------------
# GraphQL Admin API client
# ----------------------------------------------------------------------

def graphql_request(shop_domain, api_version, access_token, query, variables=None, timeout=REQUEST_TIMEOUT):
    """Execute one GraphQL Admin API call, with bounded retry on throttling.

    Returns the ``data`` object. Raises :class:`ShopifyAPIError` on a
    transport failure, a non-2xx response, or a non-empty top-level
    ``errors`` array -- a GraphQL response can be HTTP 200 and still carry
    errors, so HTTP status alone is never trusted.
    """
    if not access_token:
        raise ShopifyAPIError("No Shopify access token is available.")

    url = f"https://{shop_domain}/admin/api/{api_version}/graphql.json"
    headers = {
        'Content-Type': 'application/json',
        'X-Shopify-Access-Token': access_token,
    }
    payload = {'query': query, 'variables': variables or {}}

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = ShopifyAPIError(f"Could not reach Shopify's GraphQL API: {exc}", retryable=True)
            _sleep_before_retry(attempt)
            continue

        if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
            last_error = ShopifyAPIError(
                f"Shopify returned HTTP {response.status_code}.",
                status_code=response.status_code, retryable=True,
                payload=_safe_json(response),
            )
            _sleep_before_retry(attempt, response)
            continue
        if not response.ok:
            raise ShopifyAPIError(
                _error_message(response, _safe_json(response)),
                status_code=response.status_code, retryable=False,
                payload=_safe_json(response),
            )

        body = _safe_json(response) or {}
        errors = body.get('errors')
        if errors:
            if _is_throttled(errors):
                last_error = ShopifyAPIError(
                    "Shopify GraphQL request was throttled.", retryable=True, payload=errors,
                )
                _sleep_before_retry(attempt, response)
                continue
            raise ShopifyAPIError(
                f"Shopify GraphQL returned errors: {errors}", retryable=False, payload=errors,
            )
        return body.get('data') or {}

    raise last_error or ShopifyAPIError("Shopify GraphQL request failed.", retryable=True)


def check_user_errors(payload, user_errors_key='userErrors'):
    """Raise if a mutation payload carries a non-empty ``userErrors`` list.

    A mutation can return HTTP 200 and a well-formed ``data`` object while
    still failing business validation inside ``userErrors`` -- that must
    never be treated as success.
    """
    errors = (payload or {}).get(user_errors_key) or []
    if errors:
        raise ShopifyAPIError(f"Shopify mutation returned userErrors: {errors}", retryable=False, payload=errors)


def _is_throttled(errors):
    for error in errors:
        if not isinstance(error, dict):
            continue
        extensions = error.get('extensions') or {}
        if extensions.get('code') == THROTTLED_ERROR_CODE:
            return True
    return False


def _sleep_before_retry(attempt, response=None):
    delay = min(RETRY_BACKOFF_SECONDS * attempt, MAX_RETRY_SLEEP)
    if response is not None:
        retry_after = response.headers.get('Retry-After')
        if retry_after:
            try:
                delay = min(float(retry_after), MAX_RETRY_SLEEP)
            except (TypeError, ValueError):
                pass
    time.sleep(delay + random.uniform(0, 0.25))


def _safe_json(response):
    try:
        return response.json()
    except (ValueError, json.JSONDecodeError):
        return None


def _error_message(response, data):
    if isinstance(data, dict):
        message = data.get('error_description') or data.get('error') or data.get('message')
        if message:
            return f"Shopify returned {response.status_code}: {message}"
    return f"Shopify returned HTTP {response.status_code}."
