"""Public endpoint receiving Shopify order-creation webhooks.

The controller does the minimum amount of work that must happen inline:
resolve which connection this is for (from the X-Shopify-Shop-Domain
header), verify the HMAC signature, then persist the order's identifiers as
a queued job and return 200. All order creation happens later in
``shopify.order.import.job``, driven by cron, so Shopify never waits on
Odoo business logic and a transient failure cannot cause a webhook to be
lost -- a non-2xx response makes Shopify retry the delivery on its own
schedule.

Unlike the Wix connector (which has no pre-verification identifier and must
try every active connection's key), Shopify's X-Shopify-Shop-Domain header
lets the connection be resolved *before* verification, so only that one
connection's client secret is ever tried.
"""

import json
import logging

from odoo import http
from odoo.http import request

from ..models.shopify_api import sanitize_for_log, verify_shopify_hmac

_logger = logging.getLogger(__name__)

# Only orders/create is subscribed/handled this phase. Anything else is
# acknowledged but not queued, so a webhook subscription added later in the
# Shopify admin cannot silently start creating sale orders from a topic
# this module was never designed for.
SUPPORTED_TOPIC = 'orders/create'


class ShopifyWebhookController(http.Controller):

    @http.route(
        '/shopify/webhook/orders_create',
        type='http',
        auth='public',
        methods=['POST'],
        csrf=False,
        save_session=False,
    )
    def shopify_orders_create_webhook(self, **kwargs):
        """Accept one Shopify orders/create webhook delivery."""
        raw_body = request.httprequest.get_data()  # bytes; never re-serialized
        headers = request.httprequest.headers

        shop_domain = (headers.get('X-Shopify-Shop-Domain') or '').strip()
        hmac_header = headers.get('X-Shopify-Hmac-Sha256') or ''
        topic = (headers.get('X-Shopify-Topic') or '').strip()
        webhook_id = (headers.get('X-Shopify-Webhook-Id') or '').strip()

        instance = self._resolve_instance(shop_domain)
        if not instance:
            _logger.warning(
                "Rejected Shopify webhook: no active connection matches shop domain %r.",
                shop_domain,
            )
            return self._respond(401, 'unauthorized')

        if not verify_shopify_hmac(raw_body, hmac_header, instance.client_secret):
            _logger.warning(
                "Rejected Shopify webhook for %s: HMAC signature did not verify.",
                instance.name,
            )
            return self._respond(401, 'invalid_signature')

        log = request.env['shopify.sync.log'].sudo().log_start(
            instance, 'order_webhook_received',
            request_data=self._safe_body(raw_body),
        )

        try:
            if topic and topic != SUPPORTED_TOPIC:
                log.log_success(f"Ignored unsupported topic {topic}.")
                return self._respond(200, 'ignored')

            try:
                payload = json.loads(raw_body or b'{}')
            except (ValueError, TypeError):
                log.log_fail("Webhook body is not valid JSON.", error_category='payload')
                return self._respond(400, 'invalid_payload')
            if not isinstance(payload, dict):
                log.log_fail("Webhook body is not a JSON object.", error_category='payload')
                return self._respond(400, 'invalid_payload')

            order_id = str(payload.get('id') or '')
            order_gid = payload.get('admin_graphql_api_id') or ''
            if not order_id:
                log.log_fail("Webhook contained no order id.", error_category='payload')
                return self._respond(200, 'ignored_no_order_id')

            Job = request.env['shopify.order.import.job'].sudo()
            queued = Job._queue_job(instance, order_id, order_gid, webhook_id, payload)
            log.log_success(
                f"Queued import job {queued.id} for Shopify order {order_id}."
                if queued
                else f"Shopify order {order_id} (webhook {webhook_id}) was already queued."
            )
            return self._respond(200, 'queued')
        except Exception:  # noqa: BLE001 - never leak internals to the caller
            _logger.exception("Failed to queue a verified Shopify webhook.")
            log.log_fail("Failed to queue the verified webhook.", error_category='unexpected')
            # 500 asks Shopify to retry delivery; the payload was verified but not stored.
            return self._respond(500, 'queue_failed')

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_instance(self, shop_domain):
        if not shop_domain:
            return None
        return request.env['shopify.instance'].sudo().search([
            ('active', '=', True), ('shop_domain', '=ilike', shop_domain),
        ], limit=1)

    def _safe_body(self, raw_body):
        try:
            return sanitize_for_log(json.loads(raw_body or b'{}'))
        except (ValueError, TypeError):
            return None

    def _respond(self, status, result):
        return request.make_json_response({'result': result}, status=status)
