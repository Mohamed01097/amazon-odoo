"""HTTP-level tests for the public Shopify orders/create webhook endpoint.

Mirrors the Wix connector's webhook controller test structure. Only the
intake path is exercised here (verify -> queue -> 200); the endpoint must
never do business work inline, so no GraphQL order fetch is mocked or
expected in this file.
"""

import base64
import hashlib
import hmac
import json

from odoo.tests.common import HttpCase, tagged


def _sign(body_bytes, secret):
    digest = hmac.new(secret.encode(), body_bytes, hashlib.sha256).digest()
    return base64.b64encode(digest).decode('ascii')


def _order_webhook_body(order_id=1001, gid=None):
    return json.dumps({
        'id': order_id,
        'admin_graphql_api_id': gid or f'gid://shopify/Order/{order_id}',
        'name': f'#{order_id}',
    }).encode('utf-8')


@tagged('post_install', '-at_install')
class TestShopifyWebhookController(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.secret = 'test-client-secret'
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'Webhook Test Store',
            'shop_domain': 'webhook-test.myshopify.com',
            'client_id': 'cid',
            'client_secret': cls.secret,
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
        })

    def _post(self, body, shop_domain=None, secret=None, topic='orders/create', webhook_id='wh-1'):
        headers = {'Content-Type': 'application/json'}
        if shop_domain is not None:
            headers['X-Shopify-Shop-Domain'] = shop_domain
        if topic is not None:
            headers['X-Shopify-Topic'] = topic
        if webhook_id is not None:
            headers['X-Shopify-Webhook-Id'] = webhook_id
        sign_secret = secret if secret is not None else self.secret
        headers['X-Shopify-Hmac-Sha256'] = _sign(body, sign_secret)
        return self.url_open(
            '/shopify/webhook/orders_create', method='POST', data=body, headers=headers,
        )

    def test_valid_signature_queues_job(self):
        body = _order_webhook_body(order_id=2001)
        response = self._post(body, shop_domain='webhook-test.myshopify.com', webhook_id='wh-2001')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['result'], 'queued')

        job = self.env['shopify.order.import.job'].search([('shopify_order_id', '=', '2001')])
        self.assertEqual(len(job), 1)
        self.assertEqual(job.instance_id, self.instance)
        self.assertEqual(job.state, 'draft')
        self.assertEqual(job.shopify_webhook_id, 'wh-2001')
        # The endpoint must not do business work inline.
        self.assertFalse(job.sale_order_id)

    def test_wrong_secret_is_rejected(self):
        body = _order_webhook_body(order_id=2002)
        response = self._post(body, shop_domain='webhook-test.myshopify.com', secret='wrong-secret')

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['result'], 'invalid_signature')
        self.assertFalse(
            self.env['shopify.order.import.job'].search([('shopify_order_id', '=', '2002')])
        )

    def test_unknown_shop_domain_is_rejected(self):
        body = _order_webhook_body(order_id=2003)
        response = self._post(body, shop_domain='someone-elses-store.myshopify.com')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['result'], 'unauthorized')

    def test_missing_shop_domain_header_is_rejected(self):
        body = _order_webhook_body(order_id=2004)
        response = self._post(body, shop_domain=None)
        self.assertEqual(response.status_code, 401)

    def test_duplicate_webhook_delivery_is_a_no_op(self):
        body = _order_webhook_body(order_id=2005)
        first = self._post(body, shop_domain='webhook-test.myshopify.com', webhook_id='wh-2005')
        second = self._post(body, shop_domain='webhook-test.myshopify.com', webhook_id='wh-2005')

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            self.env['shopify.order.import.job'].search_count([('shopify_order_id', '=', '2005')]),
            1,
        )

    def test_non_orders_create_topic_is_ignored(self):
        body = _order_webhook_body(order_id=2006)
        response = self._post(body, shop_domain='webhook-test.myshopify.com', topic='orders/updated')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['result'], 'ignored')
        self.assertFalse(
            self.env['shopify.order.import.job'].search([('shopify_order_id', '=', '2006')])
        )

    def test_missing_order_id_is_ignored(self):
        body = json.dumps({'name': '#no-id'}).encode('utf-8')
        response = self._post(body, shop_domain='webhook-test.myshopify.com')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['result'], 'ignored_no_order_id')

    def test_garbage_body_is_rejected(self):
        body = b'this is not json at all'
        response = self._post(body, shop_domain='webhook-test.myshopify.com')
        # Signature verification succeeds (any bytes can be HMACed), but the
        # JSON parse must fail cleanly, not crash the request.
        self.assertEqual(response.status_code, 400)

    def test_inactive_connection_is_not_matched(self):
        self.instance.write({'active': False})
        body = _order_webhook_body(order_id=2007)
        response = self._post(body, shop_domain='webhook-test.myshopify.com')
        self.assertEqual(response.status_code, 401)
        self.instance.write({'active': True})

    def test_get_method_not_allowed(self):
        response = self.url_open('/shopify/webhook/orders_create', method='GET')
        self.assertNotEqual(response.status_code, 200)
