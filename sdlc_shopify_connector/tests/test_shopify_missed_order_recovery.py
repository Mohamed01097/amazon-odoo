"""Tests for the missed-order recovery sweep: checkpoint-based catch-up for
order-creation events that never reached the webhook endpoint. All GraphQL
calls are mocked.
"""

from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'


def orders_page(nodes, has_next=False, end_cursor=None):
    return {'orders': {'pageInfo': {'hasNextPage': has_next, 'endCursor': end_cursor}, 'nodes': nodes}}


def order_node(order_id, created_at):
    return {
        'id': f'gid://shopify/Order/{order_id}', 'legacyResourceId': str(order_id),
        'name': f'#{order_id}', 'createdAt': created_at,
    }


@tagged('post_install', '-at_install')
class TestShopifyMissedOrderRecovery(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'Recovery Test Store',
            'shop_domain': 'recovery.myshopify.com',
            'client_id': 'cid',
            'client_secret': 'csecret',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
        })

    def _run_recovery(self, side_effect):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=side_effect):
            self.env['shopify.order.import.job'].cron_recover_missed_orders()

    def test_recovery_queues_jobs_for_unseen_orders(self):
        nodes = [order_node(4001, '2026-12-08T10:00:00Z'), order_node(4002, '2026-12-08T11:00:00Z')]
        self._run_recovery(side_effect=[orders_page(nodes)])

        Job = self.env['shopify.order.import.job']
        self.assertEqual(Job.search_count([('shopify_order_id', 'in', ['4001', '4002'])]), 2)
        for job in Job.search([('shopify_order_id', 'in', ['4001', '4002'])]):
            self.assertFalse(job.shopify_webhook_id)  # recovery-sourced, no webhook delivery

    def test_recovery_advances_checkpoint_to_newest_order_seen(self):
        nodes = [order_node(4003, '2026-12-08T09:00:00Z'), order_node(4004, '2026-12-08T13:30:00Z')]
        self._run_recovery(side_effect=[orders_page(nodes)])
        self.assertTrue(self.instance.last_recovery_checkpoint_at)
        self.assertEqual(self.instance.last_recovery_checkpoint_at.hour, 13)
        self.assertEqual(self.instance.last_recovery_checkpoint_at.minute, 30)

    def test_recovery_does_not_duplicate_an_order_a_webhook_already_queued(self):
        Job = self.env['shopify.order.import.job']
        Job._queue_job(self.instance, '4005', 'gid://shopify/Order/4005', 'wh-already-here')

        nodes = [order_node(4005, '2026-12-08T10:00:00Z')]
        self._run_recovery(side_effect=[orders_page(nodes)])

        self.assertEqual(Job.search_count([('shopify_order_id', '=', '4005')]), 1)

    def test_recovery_paginates_through_multiple_pages(self):
        page1 = orders_page([order_node(4006, '2026-12-08T10:00:00Z')], has_next=True, end_cursor='cursor-1')
        page2 = orders_page([order_node(4007, '2026-12-08T10:05:00Z')], has_next=False)
        self._run_recovery(side_effect=[page1, page2])

        Job = self.env['shopify.order.import.job']
        self.assertEqual(Job.search_count([('shopify_order_id', 'in', ['4006', '4007'])]), 2)

    def test_recovery_failure_does_not_advance_checkpoint(self):
        from ..models.shopify_api import ShopifyAPIError
        self.instance.sudo().write({'last_recovery_checkpoint_at': '2026-12-01 00:00:00'})
        self._run_recovery(side_effect=ShopifyAPIError("boom"))
        self.assertEqual(str(self.instance.last_recovery_checkpoint_at), '2026-12-01 00:00:00')

    def test_recovery_skips_connections_with_import_disabled(self):
        self.instance.write({'order_import_enabled': False})
        with patch(GRAPHQL_PATCH_TARGET) as mock_graphql:
            self.env['shopify.order.import.job'].cron_recover_missed_orders()
            mock_graphql.assert_not_called()
        self.instance.write({'order_import_enabled': True})
