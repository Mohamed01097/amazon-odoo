"""Tests for shopify.instance: defaults, constraints, token caching/renewal,
Test Connection, and ACL enforcement. All token/GraphQL calls are mocked at
the module-function boundary -- nothing here reaches a real Shopify endpoint.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests.common import TransactionCase, tagged

from ..models.shopify_api import ShopifyAPIError


def _patch_token(**kwargs):
    defaults = dict(return_value=('tok-1', 'read_orders,read_customers', 86399))
    defaults.update(kwargs)
    return patch('odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token', **defaults)


def _patch_graphql(**kwargs):
    defaults = dict(return_value={'shop': {'name': 'Test Shop', 'myshopifyDomain': 'shop.myshopify.com'}})
    defaults.update(kwargs)
    return patch('odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request', **defaults)


@tagged('post_install', '-at_install')
class TestShopifyInstance(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )

    def _create_instance(self, **overrides):
        vals = {
            'name': 'Test Shopify Store',
            'shop_domain': 'shop.myshopify.com',
            'client_id': 'cid',
            'client_secret': 'csecret',
        }
        vals.update(overrides)
        return self.env['shopify.instance'].create(vals)

    def test_defaults(self):
        instance = self._create_instance()
        self.assertFalse(instance.order_import_enabled)
        self.assertEqual(instance.api_version, '2026-10')
        self.assertFalse(instance.access_token)

    def test_order_import_requires_warehouse(self):
        instance = self._create_instance()
        with self.assertRaises(ValidationError):
            instance.write({'order_import_enabled': True})
        instance.write({'default_warehouse_id': self.warehouse.id})
        instance.write({'order_import_enabled': True})  # must not raise now

    def test_default_warehouse_must_belong_to_company(self):
        other_company = self.env['res.company'].create({'name': 'Other Co'})
        other_warehouse = self.env['stock.warehouse'].create({
            'name': 'Other WH', 'code': 'OWH', 'company_id': other_company.id,
        })
        instance = self._create_instance()
        with self.assertRaises(ValidationError):
            instance.write({'default_warehouse_id': other_warehouse.id})

    def test_token_fetch_and_caching_within_margin(self):
        instance = self._create_instance()
        with _patch_token() as mock_token:
            token = instance._get_access_token()
            self.assertEqual(token, 'tok-1')
            self.assertEqual(mock_token.call_count, 1)
            self.assertEqual(instance.granted_scope, 'read_orders,read_customers')

            # A second call well inside the token's lifetime must reuse the
            # cached token, not make a redundant request.
            token_again = instance._get_access_token()
            self.assertEqual(token_again, 'tok-1')
            self.assertEqual(mock_token.call_count, 1)

    def test_token_refreshes_proactively_near_expiry(self):
        instance = self._create_instance()
        with _patch_token(return_value=('tok-1', 'read_orders', 200)):
            instance._get_access_token()
        # 200s lifetime < the 300s renewal margin -> already due for refresh.
        with _patch_token(return_value=('tok-2', 'read_orders', 86399)) as mock_token:
            token = instance._get_access_token()
            self.assertEqual(token, 'tok-2')
            self.assertEqual(mock_token.call_count, 1)

    def test_token_refreshes_after_real_expiry(self):
        instance = self._create_instance()
        with _patch_token(return_value=('tok-1', 'read_orders', 86399)):
            instance._get_access_token()
        instance.sudo().write({
            'token_expires_at': instance.token_expires_at - timedelta(days=2),
        })
        with _patch_token(return_value=('tok-2', 'read_orders', 86399)) as mock_token:
            token = instance._get_access_token()
            self.assertEqual(token, 'tok-2')
            mock_token.assert_called_once()

    def test_graphql_retries_once_on_401_with_forced_refresh(self):
        instance = self._create_instance()
        with _patch_token():
            instance._get_access_token()

        call_count = {'n': 0}

        def side_effect(*args, **kwargs):
            call_count['n'] += 1
            if call_count['n'] == 1:
                raise ShopifyAPIError("Unauthorized", status_code=401, retryable=False)
            return {'shop': {'name': 'ok'}}

        with _patch_graphql(side_effect=side_effect), _patch_token(return_value=('tok-2', 'read_orders', 86399)):
            data = instance._graphql('query {}')
            self.assertEqual(data, {'shop': {'name': 'ok'}})
            self.assertEqual(call_count['n'], 2)

    def test_action_test_connection_success(self):
        instance = self._create_instance()
        with _patch_token(), _patch_graphql():
            result = instance.action_test_connection()
        self.assertEqual(result['params']['type'], 'success')
        self.assertIn('Test Shop', result['params']['message'])
        self.assertEqual(instance.granted_scope, 'read_orders,read_customers')

    def test_action_test_connection_failure_raises_user_error(self):
        from odoo.exceptions import UserError
        instance = self._create_instance()
        with _patch_token(side_effect=ShopifyAPIError("bad credentials")):
            with self.assertRaises(UserError):
                instance.action_test_connection()

    def test_user_group_cannot_write_instance(self):
        instance = self._create_instance(default_warehouse_id=self.warehouse.id)
        user = self.env['res.users'].create({
            'name': 'Shopify Viewer', 'login': 'shopify_viewer_test',
            'group_ids': [(6, 0, [self.env.ref('sdlc_shopify_connector.group_shopify_user').id])],
        })
        with self.assertRaises(AccessError):
            instance.with_user(user).write({'name': 'Hacked'})
