"""Unit tests for the plain-Python Shopify API helpers: HMAC verification,
token exchange, and the GraphQL client's throttle/error handling. All HTTP
calls are mocked; nothing here ever reaches a real Shopify endpoint.
"""

import base64
import hashlib
import hmac as hmac_module
import json
from unittest.mock import MagicMock, patch

from odoo.tests.common import BaseCase, tagged

from ..models import shopify_api


def _sign(body, secret):
    digest = hmac_module.new(secret.encode(), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode('ascii')


def _response(status_code=200, json_body=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.json.return_value = json_body if json_body is not None else {}
    resp.headers = headers or {}
    return resp


@tagged('post_install', '-at_install', 'standard')
class TestShopifyHmac(BaseCase):

    def test_valid_signature_verifies(self):
        body = b'{"id": 123}'
        secret = 'shh-secret'
        self.assertTrue(shopify_api.verify_shopify_hmac(body, _sign(body, secret), secret))

    def test_wrong_secret_fails(self):
        body = b'{"id": 123}'
        self.assertFalse(
            shopify_api.verify_shopify_hmac(body, _sign(body, 'secret-a'), 'secret-b')
        )

    def test_tampered_body_fails(self):
        secret = 'shh-secret'
        header = _sign(b'{"id": 123}', secret)
        self.assertFalse(
            shopify_api.verify_shopify_hmac(b'{"id": 124}', header, secret)
        )

    def test_missing_header_or_secret_fails(self):
        self.assertFalse(shopify_api.verify_shopify_hmac(b'{}', '', 'secret'))
        self.assertFalse(shopify_api.verify_shopify_hmac(b'{}', 'abc==', ''))

    def test_string_body_is_encoded_before_hashing(self):
        secret = 'shh-secret'
        body_str = '{"id": 123}'
        header = _sign(body_str.encode('utf-8'), secret)
        self.assertTrue(shopify_api.verify_shopify_hmac(body_str, header, secret))


@tagged('post_install', '-at_install', 'standard')
class TestShopifyTokenExchange(BaseCase):

    @patch('requests.post')
    def test_successful_token_exchange_reads_real_expires_in(self, mock_post):
        mock_post.return_value = _response(200, {
            'access_token': 'tok_abc', 'scope': 'read_orders,read_customers', 'expires_in': 86399,
        })
        token, scope, expires_in = shopify_api.request_access_token(
            'shop.myshopify.com', 'cid', 'csecret',
        )
        self.assertEqual(token, 'tok_abc')
        self.assertEqual(scope, 'read_orders,read_customers')
        self.assertEqual(expires_in, 86399)  # the real returned value, not a hardcoded 24h

        sent_url = mock_post.call_args.args[0]
        sent_body = mock_post.call_args.kwargs['json']
        self.assertEqual(sent_url, 'https://shop.myshopify.com/admin/oauth/access_token')
        self.assertEqual(sent_body['grant_type'], 'client_credentials')
        self.assertEqual(sent_body['client_id'], 'cid')
        self.assertEqual(sent_body['client_secret'], 'csecret')
        self.assertNotIn('scope', sent_body)  # Shopify documents this as ignored; never sent

    @patch('requests.post')
    def test_bad_credentials_raise_loudly(self, mock_post):
        mock_post.return_value = _response(401, {'error': 'invalid_client'})
        with self.assertRaises(shopify_api.ShopifyAPIError):
            shopify_api.request_access_token('shop.myshopify.com', 'bad', 'bad')

    @patch('requests.post')
    def test_missing_access_token_in_response_raises(self, mock_post):
        mock_post.return_value = _response(200, {'scope': 'read_orders', 'expires_in': 86399})
        with self.assertRaises(shopify_api.ShopifyAPIError):
            shopify_api.request_access_token('shop.myshopify.com', 'cid', 'csecret')

    def test_missing_arguments_raise_before_any_request(self):
        with patch('requests.post') as mock_post:
            with self.assertRaises(shopify_api.ShopifyAPIError):
                shopify_api.request_access_token('', 'cid', 'csecret')
            mock_post.assert_not_called()

    @patch('requests.post', side_effect=shopify_api.requests.ConnectionError('down'))
    def test_network_failure_is_retryable(self, mock_post):
        with self.assertRaises(shopify_api.ShopifyAPIError) as ctx:
            shopify_api.request_access_token('shop.myshopify.com', 'cid', 'csecret')
        self.assertTrue(ctx.exception.retryable)

    def test_secret_never_appears_in_exception_text(self):
        with patch('requests.post', return_value=_response(401, {'error': 'nope'})):
            try:
                shopify_api.request_access_token('shop.myshopify.com', 'cid', 'super-secret-value')
            except shopify_api.ShopifyAPIError as exc:
                self.assertNotIn('super-secret-value', str(exc))


@tagged('post_install', '-at_install', 'standard')
class TestShopifyGraphQLClient(BaseCase):

    @patch('requests.post')
    def test_successful_query_returns_data(self, mock_post):
        mock_post.return_value = _response(200, {'data': {'shop': {'name': 'Test'}}})
        data = shopify_api.graphql_request('shop.myshopify.com', '2026-10', 'tok', 'query {}', {})
        self.assertEqual(data, {'shop': {'name': 'Test'}})
        sent_headers = mock_post.call_args.kwargs['headers']
        self.assertEqual(sent_headers['X-Shopify-Access-Token'], 'tok')
        self.assertNotIn('Authorization', sent_headers)

    @patch('requests.post')
    def test_no_access_token_raises_without_any_call(self, mock_post):
        with self.assertRaises(shopify_api.ShopifyAPIError):
            shopify_api.graphql_request('shop.myshopify.com', '2026-10', '', 'query {}')
        mock_post.assert_not_called()

    @patch('requests.post')
    def test_http_200_with_errors_array_is_not_treated_as_success(self, mock_post):
        mock_post.return_value = _response(200, {
            'errors': [{'message': 'Field does not exist'}],
        })
        with self.assertRaises(shopify_api.ShopifyAPIError):
            shopify_api.graphql_request('shop.myshopify.com', '2026-10', 'tok', 'query {}')

    @patch('time.sleep')
    @patch('requests.post')
    def test_throttled_error_is_retried_then_succeeds(self, mock_post, mock_sleep):
        throttled = _response(200, {
            'errors': [{'message': 'Throttled', 'extensions': {'code': 'THROTTLED'}}],
        })
        success = _response(200, {'data': {'ok': True}})
        mock_post.side_effect = [throttled, success]
        data = shopify_api.graphql_request('shop.myshopify.com', '2026-10', 'tok', 'query {}')
        self.assertEqual(data, {'ok': True})
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called()  # the documented 1s-class backoff was honoured

    @patch('time.sleep')
    @patch('requests.post')
    def test_429_http_status_is_retried(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _response(429, {}, headers={'Retry-After': '0'}),
            _response(200, {'data': {'ok': True}}),
        ]
        data = shopify_api.graphql_request('shop.myshopify.com', '2026-10', 'tok', 'query {}')
        self.assertEqual(data, {'ok': True})

    @patch('time.sleep')
    @patch('requests.post')
    def test_bounded_retries_eventually_raise(self, mock_post, mock_sleep):
        mock_post.return_value = _response(503, {})
        with self.assertRaises(shopify_api.ShopifyAPIError) as ctx:
            shopify_api.graphql_request('shop.myshopify.com', '2026-10', 'tok', 'query {}')
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(mock_post.call_count, shopify_api.MAX_RETRIES)

    def test_check_user_errors_raises_on_non_empty_list(self):
        with self.assertRaises(shopify_api.ShopifyAPIError):
            shopify_api.check_user_errors({'userErrors': [{'field': 'x', 'message': 'bad'}]})

    def test_check_user_errors_passes_on_empty_list(self):
        shopify_api.check_user_errors({'userErrors': []})  # must not raise
        shopify_api.check_user_errors({})  # missing key treated as empty


@tagged('post_install', '-at_install', 'standard')
class TestShopifySanitize(BaseCase):

    def test_sensitive_keys_are_redacted(self):
        payload = {
            'client_secret': 'super-secret',
            'access_token': 'tok-123',
            'order': {'id': 1, 'password': 'nope'},
        }
        clean = shopify_api.sanitize_for_log(payload)
        self.assertEqual(clean['client_secret'], '***redacted***')
        self.assertEqual(clean['access_token'], '***redacted***')
        self.assertEqual(clean['order']['password'], '***redacted***')
        self.assertEqual(clean['order']['id'], 1)

    def test_deep_nesting_is_truncated_not_crashed(self):
        value = {}
        node = value
        for _ in range(20):
            node['child'] = {}
            node = node['child']
        result = shopify_api.sanitize_for_log(value)  # must not raise RecursionError
        self.assertIsNotNone(result)
