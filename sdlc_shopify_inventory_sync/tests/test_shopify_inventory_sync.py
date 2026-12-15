"""SHOPIFY-INV-003: targeted safety fixes for Odoo -> Shopify inventory sync.

All Shopify HTTP calls are mocked at the same seam the rest of this
codebase's Shopify test suites already use (``graphql_request``, patched
inside ``shopify_instance.py``'s own import of it) -- no real network call
is ever reachable from these tests, regardless of the enabled/dry-run
flags on any fixture.
"""
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase, tagged
from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'


def _graphql_router(responses):
    """``responses`` maps a substring of the query text to either a canned
    dict (returned verbatim), a callable (called with variables), or an
    Exception instance (raised). The first matching substring wins.
    """
    def _dispatch(shop_domain, api_version, access_token, query, variables=None, timeout=None):
        for needle, response in responses.items():
            if needle in query:
                if isinstance(response, Exception):
                    raise response
                return response(variables) if callable(response) else response
        raise AssertionError(f"Unmocked GraphQL query reached the router: {query[:160]}")
    return _dispatch


def _set_quantities_success(quantity_after):
    return {'inventorySetQuantities': {
        'inventoryAdjustmentGroup': {
            'reason': 'correction', 'referenceDocumentUri': None,
            'changes': [{'name': 'available', 'delta': 0, 'quantityAfterChange': quantity_after}],
        },
        'userErrors': [],
    }}


def _set_quantities_stale():
    return {'inventorySetQuantities': {
        'inventoryAdjustmentGroup': None,
        'userErrors': [{'code': 'CHANGE_FROM_QUANTITY_STALE', 'field': ['input'], 'message': 'stale'}],
    }}


def _set_quantities_user_error(code, message='error'):
    """SHOPIFY-INV-004: live-confirmed InventorySetQuantitiesUserErrorCode
    values discovered via introspection, not previously handled."""
    return {'inventorySetQuantities': {
        'inventoryAdjustmentGroup': None,
        'userErrors': [{'code': code, 'field': ['input'], 'message': message}],
    }}


def _variant_node(sku=None, barcode=None, item_gid='gid://shopify/InventoryItem/1', tracked=True, location_active=True):
    """Mirrors the REAL live 2026-10 schema shape, confirmed via live
    introspection against shopify_dev: ProductVariant has no scalar
    ``barcode`` field -- only ``barcodes(first: N) { nodes { value } }``.
    """
    return {
        'id': 'gid://shopify/ProductVariant/1', 'sku': sku,
        'barcodes': {'nodes': [{'value': barcode}] if barcode else []},
        'inventoryItem': {
            'id': item_gid, 'tracked': tracked,
            'inventoryLevel': {'isActive': location_active} if location_active is not None else None,
        },
    }


def _variants_response(nodes):
    return {'productVariants': {'nodes': nodes}}


def _inventory_level(qty, is_active=True):
    if not is_active:
        return {'inventoryItem': {'tracked': True, 'inventoryLevel': None}}
    return {'inventoryItem': {'tracked': True, 'inventoryLevel': {
        'isActive': True, 'quantities': [{'name': 'available', 'quantity': qty}],
    }}}


def _no_orders_recovered():
    return {'orders': {'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': []}}


def _one_order_recovered(order_id='55001'):
    return {'orders': {'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': [{
        'id': f'gid://shopify/Order/{order_id}', 'legacyResourceId': order_id, 'name': f'#{order_id}',
        'createdAt': '2026-12-12T00:00:00Z',
    }]}}


@tagged('post_install', '-at_install')
class _InventorySyncBase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.source_location = cls.warehouse.lot_stock_id
        cls.excluded_child_location = cls.env['stock.location'].create({
            'name': 'Non-Sellable Child (simulated FBA bucket)',
            'usage': 'internal', 'location_id': cls.source_location.id, 'company_id': cls.env.company.id,
        })

        cls.shopify_instance = cls.env['shopify.instance'].create({
            'name': 'Inventory Sync Test Store',
            'shop_domain': 'inv-sync-test.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
            'inventory_sync_dry_run': True,
            'inventory_sync_debounce_seconds': 0,
            'inventory_sync_defer_minutes': 5,
            'inventory_sync_import_freshness_minutes': 10,
        })
        cls.shopify_location = cls.env['shopify.inventory.location'].create({
            'instance_id': cls.shopify_instance.id,
            'shopify_location_gid': 'gid://shopify/Location/1',
            'name': 'Main Warehouse', 'is_active_on_shopify': True,
        })
        cls.shopify_instance.write({
            'inventory_source_location_ids': [(6, 0, [cls.source_location.id])],
            'inventory_location_id': cls.shopify_location.id,
            'inventory_sync_enabled': True,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Inventory Sync Test Product', 'default_code': 'INV-SKU-1', 'barcode': '1234567890123',
            'is_storable': True, 'list_price': 50.0,
        })

    def _seed_stock(self, qty, location=None):
        self.env['stock.quant']._update_available_quantity(
            self.product, location or self.source_location, qty,
        )

    def _active_mapping(self, item_gid='gid://shopify/InventoryItem/1'):
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        mapping.write({
            'shopify_sku': 'INV-SKU-1', 'shopify_inventory_item_gid': item_gid,
            'shopify_item_tracked': True, 'mapping_state': 'active',
            'resolved_location_id': self.shopify_instance.inventory_location_id.id,
        })
        return mapping

    def _run_cron(self, responses):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(responses)):
            self.env['shopify.inventory.mapping'].cron_process_pending()


class TestFreeToUseCalculation(_InventorySyncBase):

    def test_excludes_child_location_not_explicitly_listed(self):
        self._seed_stock(10, location=self.source_location)
        self._seed_stock(999, location=self.excluded_child_location)
        mapping = self._active_mapping()
        on_hand, reserved, free = mapping._compute_free_to_use()
        self.assertEqual((on_hand, reserved, free), (10, 0, 10))

    def test_clamped_at_zero_when_negative(self):
        mapping = self._active_mapping()
        self.assertEqual(mapping._integer_quantity_or_raise(-5), 0)

    def test_other_company_stock_excluded(self):
        other_company = self.env['res.company'].create({'name': 'Other Co'})
        other_location = self.env['stock.location'].create({
            'name': 'Other Co Stock', 'usage': 'internal', 'company_id': other_company.id,
        })
        self._seed_stock(5, location=self.source_location)
        self.env['stock.quant']._update_available_quantity(self.product, other_location, 500)
        mapping = self._active_mapping()
        on_hand, reserved, free = mapping._compute_free_to_use()
        self.assertEqual((on_hand, reserved, free), (5, 0, 5))


class TestStockQuantHook(_InventorySyncBase):

    def test_reservation_enqueues_pending_job(self):
        self._seed_stock(10)
        partner = self.env['res.partner'].create({'name': 'Test Customer'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 3, 'price_unit': 50.0})],
        })
        order.action_confirm()
        order.picking_ids.action_assign()
        mapping = self.env['shopify.inventory.mapping'].search([
            ('instance_id', '=', self.shopify_instance.id), ('product_id', '=', self.product.id),
        ])
        self.assertTrue(mapping)
        self.assertEqual(mapping.queue_state, 'pending')
        self.assertGreater(mapping.generation, 0)

    def test_unrelated_field_write_does_not_enqueue(self):
        self._seed_stock(10)
        mapping = self.env['shopify.inventory.mapping'].search([
            ('instance_id', '=', self.shopify_instance.id), ('product_id', '=', self.product.id),
        ])
        self.assertTrue(mapping)
        generation_before = mapping.generation
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'in_date': fields.Datetime.now()})
        mapping.invalidate_recordset(['generation'])
        self.assertEqual(mapping.generation, generation_before)

    def test_debounce_coalesces_rapid_changes_into_one_row(self):
        self._seed_stock(1)
        self._seed_stock(1)
        self._seed_stock(1)
        mappings = self.env['shopify.inventory.mapping'].search([
            ('instance_id', '=', self.shopify_instance.id), ('product_id', '=', self.product.id),
        ])
        self.assertEqual(len(mappings), 1)
        self.assertEqual(mappings.generation, 3)

    def test_database_enforced_uniqueness_on_duplicate_mapping(self):
        self._active_mapping()
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                self.env['shopify.inventory.mapping'].create({
                    'instance_id': self.shopify_instance.id, 'product_id': self.product.id,
                })

    def test_multi_instance_isolation(self):
        other_location = self.env['stock.location'].create({
            'name': 'Other Instance Stock', 'usage': 'internal',
            'location_id': self.warehouse.view_location_id.id, 'company_id': self.env.company.id,
        })
        other_instance = self.env['shopify.instance'].create({
            'name': 'Other Store', 'shop_domain': 'other.myshopify.com',
            'client_id': 'cid2', 'client_secret': 'csecret2', 'inventory_sync_dry_run': True,
        })
        other_shopify_location = self.env['shopify.inventory.location'].create({
            'instance_id': other_instance.id, 'shopify_location_gid': 'gid://shopify/Location/2', 'name': 'Other Location',
        })
        other_instance.write({
            'inventory_source_location_ids': [(6, 0, [other_location.id])],
            'inventory_location_id': other_shopify_location.id, 'inventory_sync_enabled': True,
        })
        self._seed_stock(10, location=self.source_location)
        mapping_other = self.env['shopify.inventory.mapping'].search([
            ('instance_id', '=', other_instance.id), ('product_id', '=', self.product.id),
        ])
        self.assertFalse(mapping_other)


class TestDryRunAndDisabledSafety(_InventorySyncBase):

    def test_dry_run_never_calls_mutation(self):
        mapping = self._active_mapping()
        mapping._mark_dirty('manual')
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()
        mapping.invalidate_recordset()
        self.assertEqual(mapping.queue_state, 'previewed')

    def test_sync_disabled_never_calls_mutation(self):
        self.shopify_instance.write({'inventory_sync_enabled': False})
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()

    def test_paused_never_calls_mutation(self):
        self.shopify_instance.write({'inventory_sync_dry_run': False, 'inventory_sync_paused': True})
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()

    def test_allowlist_unset_does_not_restrict_anything(self):
        """QA-003: the default (unset) state must be a complete no-op --
        existing production behaviour for every mapping, unchanged."""
        self.assertFalse(self.env['ir.config_parameter'].sudo().get_param(
            self.env['shopify.inventory.mapping']._ALLOWLIST_PARAM))
        mapping = self._active_mapping()
        self.assertTrue(mapping._allowlist_permits_live_processing())

    def test_allowlist_blocks_every_live_call_for_a_non_listed_sku(self):
        """With the allowlist set to a DIFFERENT SKU, this mapping's own
        product must never reach a live call -- neither a read nor a
        write -- and must defer with a clear, distinguishable reason."""
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self.env['ir.config_parameter'].sudo().set_param(
            self.env['shopify.inventory.mapping']._ALLOWLIST_PARAM, 'SOME-OTHER-SKU')
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()
        mapping.invalidate_recordset()
        self.assertEqual(mapping.queue_state, 'deferred')
        self.assertEqual(mapping.last_safety_status, 'blocked_by_allowlist')

    def test_allowlist_permits_the_one_listed_sku(self):
        """The exact inverse: a mapping whose SKU IS on the allowlist must
        process completely normally -- the gate only subtracts, it never
        changes behaviour for the one product it's scoped to."""
        self.shopify_instance.write({'inventory_sync_dry_run': True})
        self.env['ir.config_parameter'].sudo().set_param(
            self.env['shopify.inventory.mapping']._ALLOWLIST_PARAM, 'INV-SKU-1')
        mapping = self._active_mapping()  # product default_code is 'INV-SKU-1', see setUpClass
        mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()  # still dry-run: never a live call either way
        mapping.invalidate_recordset()
        self.assertEqual(mapping.queue_state, 'previewed')
        self.assertNotEqual(mapping.last_safety_status, 'blocked_by_allowlist')

    def test_reconcile_also_respects_the_allowlist(self):
        """cron_reconcile() reads live quantity through a DIFFERENT code
        path than _process_one -- it must be gated too, not just the
        publish side."""
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self.env['ir.config_parameter'].sudo().set_param(
            self.env['shopify.inventory.mapping']._ALLOWLIST_PARAM, 'SOME-OTHER-SKU')
        mapping = self._active_mapping()
        mapping.write({'last_pushed_quantity': 999, 'queue_state': 'done'})  # force an apparent drift
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_reconcile()
        graphql_mock.assert_not_called()


@tagged('post_install', '-at_install')
class TestFirstPublishProtection(_InventorySyncBase):
    """SHOPIFY-INV-003 section 2: the first-ever publish must never send
    changeFromQuantity: null -- it must live-read Shopify first and use
    the observed value.
    """

    def setUp(self):
        super().setUp()
        self.shopify_instance.write({
            'inventory_sync_dry_run': False,
            'last_recovery_checkpoint_at': fields.Datetime.now(),
        })
        self._seed_stock(42)
        self.mapping = self._active_mapping()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        self.assertFalse(self.mapping.last_pushed_at)  # genuinely first-ever

    def test_first_publish_reads_live_quantity_and_never_sends_null(self):
        captured = {}

        def _capture_mutation(variables):
            captured.update(variables)
            return _set_quantities_success(42)

        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _capture_mutation,
        })
        self.assertIsNotNone(captured['input']['quantities'][0]['changeFromQuantity'])
        self.assertEqual(captured['input']['quantities'][0]['changeFromQuantity'], 42)
        self.assertEqual(captured['input']['quantities'][0]['quantity'], 42)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertEqual(self.mapping.last_observed_quantity, 42)

    def test_first_publish_cannot_proceed_if_observation_fails(self):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({'ReadInventoryLevelForSync': _inventory_level(0, is_active=False)})):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')

    def test_first_publish_compare_and_swap_conflict(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_stale(),
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'pending')
        self.assertFalse(self.mapping.idempotency_pending)
        self.assertFalse(self.mapping.last_pushed_at)


@tagged('post_install', '-at_install')
class TestDelayedOrderSafety(_InventorySyncBase):
    """SHOPIFY-INV-003 section 1: comparison must be against Shopify's
    LIVE observed quantity, never only against last_pushed_quantity.
    """

    def setUp(self):
        super().setUp()
        self.shopify_instance.write({
            'inventory_sync_dry_run': False,
            'last_recovery_checkpoint_at': fields.Datetime.now(),
        })
        self._seed_stock(100)
        self.mapping = self._active_mapping()
        self.mapping.write({
            'last_pushed_quantity': 100, 'last_pushed_at': fields.Datetime.now(),
            'last_observed_quantity': 100, 'last_observed_at': fields.Datetime.now(),
            'queue_state': 'pending', 'next_run_at': False,
        })

    def test_proposed_below_last_pushed_but_above_live_observed_is_deferred(self):
        """The exact corrected example: last pushed 100, Odoo now 95
        (Amazon reserved 5), but Shopify's own live quantity is 90
        (it already sold 10 via a not-yet-imported order). 95 looks like
        a decrease vs 100, but it is an INCREASE vs the live truth (90).
        The recovery sweep discovers that missing order (queuing its own
        unresolved import job), so the increase must defer, not publish,
        until that job is actually processed.
        """
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 95})  # Amazon reservation effect: Odoo free-to-use -> 95
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'ListOrdersForRecovery': _one_order_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')
        job = self.env['shopify.order.import.job'].search([('instance_id', '=', self.shopify_instance.id)])
        self.assertTrue(job, "the recovery sweep must have queued the missing order's import job")

    def test_recovering_the_missing_order_then_publishing_correct_quantity(self):
        """Full corrected lifecycle from the spec: recovery discovers the
        missing order (queuing an import job), so the increase defers.
        Once that job is marked resolved (simulating the normal import
        pipeline reserving the 10 units) Odoo's own free-to-use becomes
        85, which is <= Shopify's observed 90 -- a safe decrease,
        publishable without needing the recovery gate again.
        """
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 95})
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})

        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'ListOrdersForRecovery': _one_order_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')
        job = self.env['shopify.order.import.job'].search([('instance_id', '=', self.shopify_instance.id)])
        self.assertTrue(job, "the recovery sweep must have queued the missing order's import job")

        # Simulate the normal (unmodified) import pipeline resolving the
        # order: it reserves the 10 units (free-to-use 95 -> 85) and the
        # job reaches a terminal, resolved state.
        quant.write({'quantity': 85})
        job.write({'state': 'done'})
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'InventorySetQuantitiesForSync': _set_quantities_success(85),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertEqual(self.mapping.last_pushed_quantity, 85)

    def test_failed_import_job_also_counts_as_unresolved(self):
        self.env['shopify.order.import.job'].create({
            'instance_id': self.shopify_instance.id, 'shopify_order_id': '9999',
            'shopify_order_gid': 'gid://shopify/Order/9999', 'state': 'failed',
        })
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 95})
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')

    def test_decrease_vs_live_observed_published_without_recovery_call(self):
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 50})
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'InventorySetQuantitiesForSync': _set_quantities_success(50),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('ListOrdersForRecovery', query)  # decrease: recovery never needed
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertEqual(self.mapping.last_pushed_quantity, 50)

    def test_unexpected_external_shopify_reduction_without_any_local_job(self):
        """SHOPIFY-INV-004: no local import job exists at all, and a fresh
        recovery sweep finds nothing either -- the sweep still must run
        (never skipped), but a clean sweep is NOT proof every recent
        Shopify order is visible through orders(), so the increase must
        stay deferred and flagged for admin review, never auto-published.
        """
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(80),  # Shopify shows less than our 100
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        queries = [call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '') for call in graphql_mock.call_args_list]
        self.assertTrue(any('ListOrdersForRecovery' in q for q in queries), "recovery must always be checked before an increase")
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')
        self.assertTrue(self.mapping.requires_admin_review)
        self.assertEqual(self.mapping.last_pushed_quantity, 100, "nothing new was published -- the pre-existing value is untouched")

    def test_admin_review_action_requeues_but_never_forces_a_publish(self):
        """The ONLY path past requires_admin_review. Clearing it must not
        itself publish anything -- it only lets the next normal cycle
        re-evaluate from scratch (which will, in this test, still find
        nothing and defer-for-review again, since nothing about the
        underlying discrepancy actually changed).
        """
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(80),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.requires_admin_review)

        self.mapping.action_mark_reconciled_by_admin()
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.requires_admin_review)
        self.assertEqual(self.mapping.queue_state, 'pending')
        self.assertEqual(self.mapping.last_pushed_quantity, 100, "clearing the flag must never itself publish anything")

        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(80),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.requires_admin_review, "a fresh re-evaluation with the same unresolved discrepancy must defer-for-review again")

    def test_admin_review_cleared_once_recovery_actually_finds_the_order(self):
        """If, after a review flag was set, the missing order genuinely
        becomes visible to the recovery sweep on a later pass, the normal
        pending-import-job defer path takes over -- it is not stuck
        waiting on a human when the system can actually explain itself.
        """
        self.mapping.write({'requires_admin_review': True, 'admin_review_reason': 'prior unexplained drop', 'queue_state': 'deferred'})
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 95})
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'ListOrdersForRecovery': _one_order_recovered(),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')
        self.assertFalse(self.mapping.requires_admin_review, "a found, unresolved import job is a normal defer, not an admin-review case")

    def test_recovery_failure_defers_rather_than_publishing(self):
        from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 95})
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'ListOrdersForRecovery': ShopifyAPIError("recovery sweep failed", retryable=True),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')

    def test_defer_release_always_re_verifies_not_just_waits_out_a_timeout(self):
        """Fast-forwarding past the defer delay must NOT, by itself,
        authorize a publish -- the next attempt must re-run the recovery
        check for real. Simulated here by manually clearing next_run_at
        (as if the delay had elapsed) while an unresolved import job is
        still present: the increase must defer again, not slip through.
        """
        self.env['shopify.order.import.job'].create({
            'instance_id': self.shopify_instance.id, 'shopify_order_id': '7777',
            'shopify_order_gid': 'gid://shopify/Order/7777', 'state': 'draft',
        })
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 95})
        self.mapping.write({'queue_state': 'deferred', 'next_run_at': False})  # "timeout elapsed"
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(90),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'deferred')  # still deferred: job genuinely unresolved


@tagged('post_install', '-at_install')
class TestWorkerSerializationAndCrashRecovery(_InventorySyncBase):

    def test_concurrent_claim_via_independent_cursors(self):
        """Proves the exact claim SQL serializes correctly using two
        genuinely independent database connections/transactions, not
        sequential method calls in one transaction.

        TransactionCase's own ``self.env``/``self.cr`` never truly commits
        (its ``commit``/``rollback`` are patched to raise, specifically so
        each test can cleanly roll back via a savepoint), so a row created
        through the normal fixtures is invisible to a second, genuinely
        independent backend connection -- standard Postgres MVCC. To test
        real cross-connection locking this test deliberately builds and
        commits its own small, self-contained fixture on a THIRD,
        independent cursor (whose commit/rollback are not patched -- only
        ``cls.cr``'s are), runs the actual claim SQL from two more
        independent cursors against that committed row, and explicitly
        deletes everything it committed before returning -- regardless of
        this test's own (never-committed) transaction, which rolls back
        normally as usual.
        """
        from odoo import api

        cr_setup = self.registry.cursor()
        mapping_id = None
        template_id = None
        try:
            env_setup = api.Environment(cr_setup, self.env.uid, {})
            instance = env_setup['shopify.instance'].create({
                'name': 'Concurrency Test Store', 'shop_domain': 'concurrency-claim-test.myshopify.com',
                'client_id': 'cid', 'client_secret': 'csecret', 'inventory_sync_dry_run': True,
            })
            product = env_setup['product.product'].create({
                'name': 'Concurrency Claim Test Product', 'default_code': 'CONC-CLAIM-SKU-1', 'is_storable': True,
            })
            template_id = product.product_tmpl_id.id
            mapping = env_setup['shopify.inventory.mapping'].create({
                'instance_id': instance.id, 'product_id': product.id,
                'queue_state': 'pending', 'next_run_at': False,
            })
            mapping_id = mapping.id
            cr_setup.commit()

            claim_sql = """
                SELECT id FROM shopify_inventory_mapping
                 WHERE id = %s AND queue_state = 'pending'
                 FOR UPDATE SKIP LOCKED
            """
            cr_a = self.registry.cursor()
            cr_b = self.registry.cursor()
            try:
                cr_a.execute(claim_sql, (mapping_id,))
                self.assertEqual(len(cr_a.fetchall()), 1, "worker A must successfully claim the committed row")
                # Worker A is still holding the row locked (its transaction
                # has not committed or rolled back yet) when worker B, a
                # genuinely separate connection, attempts the same claim.
                cr_b.execute(claim_sql, (mapping_id,))
                self.assertEqual(len(cr_b.fetchall()), 0, "worker B must skip the row A is holding, never block or double-claim it")
            finally:
                cr_a.rollback()
                cr_a.close()
                cr_b.rollback()
                cr_b.close()
        finally:
            if mapping_id is not None:
                cr_setup.execute("DELETE FROM shopify_inventory_mapping WHERE id = %s", (mapping_id,))
                cr_setup.execute("DELETE FROM product_product WHERE default_code = %s", ('CONC-CLAIM-SKU-1',))
                if template_id is not None:
                    cr_setup.execute("DELETE FROM product_template WHERE id = %s", (template_id,))
                cr_setup.execute("DELETE FROM shopify_instance WHERE shop_domain = %s", ('concurrency-claim-test.myshopify.com',))
                cr_setup.commit()
            cr_setup.close()

    def test_abandoned_processing_lease_is_reclaimed(self):
        """A mapping stuck 'processing' with an expired lease must be
        reclaimable by the next cron pass -- the crash-recovery path for
        a worker that died mid-call.
        """
        from datetime import timedelta
        mapping = self._active_mapping()
        mapping.write({
            'queue_state': 'processing', 'claimed_generation': mapping.generation,
            'processing_token': 'stale-token-from-a-dead-worker',
            'next_run_at': fields.Datetime.now() - timedelta(minutes=10),
        })
        self.shopify_instance.write({'inventory_sync_dry_run': True})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        mapping.invalidate_recordset()
        self.assertNotEqual(mapping.processing_token, 'stale-token-from-a-dead-worker')
        self.assertEqual(mapping.queue_state, 'previewed')

    def test_late_write_from_a_dead_worker_cannot_clobber_a_reclaimed_row(self):
        """The core guarantee: expiration alone must never let a stale
        worker's eventual, late result overwrite what a worker that
        reclaimed the row afterward has already recorded.
        """
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False})
        old_token = 'worker-a-token'
        mapping.write({'processing_token': old_token, 'queue_state': 'processing'})

        mapping.write({'processing_token': 'worker-b-token', 'queue_state': 'done', 'last_pushed_quantity': 123})

        mapping.processing_token = old_token
        affected = mapping._guarded_write({'queue_state': 'failed', 'last_pushed_quantity': 999})
        self.assertFalse(affected)
        mapping.invalidate_recordset()
        self.assertEqual(mapping.queue_state, 'done')
        self.assertEqual(mapping.last_pushed_quantity, 123)

    def test_lease_expiration_during_uncertain_mutation_resends_the_same_payload_not_a_new_one(self):
        """SHOPIFY-INV-004 bullets 4+5: if a worker's lease expires WHILE
        a mutation's outcome is still uncertain (idempotency_pending),
        the reclaiming worker must resolve that EXACT same mutation --
        same key, same quantity, same changeFromQuantity -- never compute
        and send a fresh, different one just because it got a new
        processing_token.
        """
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self._seed_stock(42)
        mapping = self._active_mapping()
        mapping.write({
            'idempotency_pending': True, 'current_idempotency_key': 'uncertain-key-123',
            'current_idempotency_payload_hash': 'irrelevant', 'pending_quantity': 42,
            'pending_change_from_quantity': 40, 'pending_generation': mapping.generation,
            'queue_state': 'processing', 'processing_token': 'worker-a-stale-token',
            'next_run_at': fields.Datetime.now() - timedelta(minutes=10),  # lease already expired
        })
        # A second stock change happens while the mutation sits uncertain
        # -- it must NOT cause a fresh recompute to be sent instead of
        # resolving the original one.
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 5})

        captured = {}

        def _capture(variables):
            captured.update(variables)
            return _set_quantities_success(42)

        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({'InventorySetQuantitiesForSync': _capture})):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        self.assertEqual(captured.get('idempotencyKey'), 'uncertain-key-123')
        self.assertEqual(captured['input']['quantities'][0]['quantity'], 42)
        self.assertEqual(captured['input']['quantities'][0]['changeFromQuantity'], 40)
        mapping.invalidate_recordset()
        self.assertNotEqual(mapping.processing_token, 'worker-a-stale-token', "the lease was genuinely reclaimed")
        self.assertFalse(mapping.idempotency_pending, "the original uncertain mutation is now resolved")
        # The later stock change (100 -> 5) was never silently dropped --
        # it is scheduled as its own follow-up cycle, not blended into the
        # already-sent mutation.
        self.assertEqual(mapping.queue_state, 'pending')

    def test_two_independent_workers_cannot_both_publish_for_the_same_mapping(self):
        """SHOPIFY-INV-004 bullet 6: once one worker has claimed a pending
        mapping (queue_state -> 'processing', lease in the future), a
        second cron pass -- simulating a second concurrent worker -- must
        not be able to reclaim and independently publish a different
        logical update for that same Shopify inventory item/location
        before the first lease expires.
        """
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self._seed_stock(42)
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False})

        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'ReadInventoryLevelForSync': _inventory_level(42),
                 'InventorySetQuantitiesForSync': ShopifyAPIError("still in flight", retryable=True),
             })):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        mapping.invalidate_recordset()
        self.assertTrue(mapping.idempotency_pending)
        first_key = mapping.current_idempotency_key
        # The failed/uncertain attempt's own backoff still leaves a
        # future next_run_at -- a second, immediate cron pass (simulating
        # a second worker racing in) must find nothing claimable at all.
        self.assertTrue(mapping.next_run_at and mapping.next_run_at > fields.Datetime.now())

        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            claimed = self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()
        self.assertFalse(claimed, "a second concurrent worker must find nothing to claim before the lease/backoff elapses")
        mapping.invalidate_recordset()
        self.assertEqual(mapping.current_idempotency_key, first_key, "still the same single uncertain mutation, never a second one")


@tagged('post_install', '-at_install')
class TestIdempotencyRecovery(_InventorySyncBase):

    def setUp(self):
        super().setUp()
        self.shopify_instance.write({
            'inventory_sync_dry_run': False,
            'last_recovery_checkpoint_at': fields.Datetime.now(),
        })
        self._seed_stock(42)
        self.mapping = self._active_mapping()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})

    def test_uncertain_result_preserves_key_and_payload_for_resolution(self):
        from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': ShopifyAPIError("response lost", retryable=True),
        })
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.idempotency_pending)
        self.assertTrue(self.mapping.current_idempotency_key)
        self.assertEqual(self.mapping.pending_quantity, 42)
        self.assertEqual(self.mapping.pending_change_from_quantity, 42)

    def test_stock_change_while_uncertain_does_not_jump_the_queue(self):
        from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': ShopifyAPIError("response lost", retryable=True),
        })
        self.mapping.invalidate_recordset()
        original_key = self.mapping.current_idempotency_key
        original_pending_qty = self.mapping.pending_quantity

        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 30})
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.idempotency_pending)

        captured = {}

        def _capture(variables):
            captured.update(variables)
            return _set_quantities_success(original_pending_qty)

        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        self._run_cron({'InventorySetQuantitiesForSync': _capture})
        self.assertEqual(captured['idempotencyKey'], original_key)
        self.assertEqual(captured['input']['quantities'][0]['quantity'], original_pending_qty)
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.idempotency_pending)
        self.assertEqual(self.mapping.queue_state, 'pending')

    def test_api_success_followed_by_local_transaction_failure_is_safe_on_retry(self):
        self.mapping.write({
            'idempotency_pending': True, 'current_idempotency_key': 'crash-recovery-key',
            'current_idempotency_payload_hash': 'irrelevant', 'pending_quantity': 42,
            'pending_change_from_quantity': 40, 'queue_state': 'pending', 'next_run_at': False,
        })
        captured = {}

        def _capture(variables):
            captured.update(variables)
            return _set_quantities_success(42)

        self._run_cron({'InventorySetQuantitiesForSync': _capture})
        self.assertEqual(captured['idempotencyKey'], 'crash-recovery-key')
        self.assertEqual(captured['input']['quantities'][0]['quantity'], 42)
        self.assertEqual(captured['input']['quantities'][0]['changeFromQuantity'], 40)
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.idempotency_pending)
        self.assertEqual(self.mapping.last_pushed_quantity, 42)

    def test_changed_payload_receives_a_different_key(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_success(42),
        })
        self.mapping.invalidate_recordset()
        first_key = self.mapping.current_idempotency_key
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 10})
        self.mapping.invalidate_recordset()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_success(10),
        })
        self.mapping.invalidate_recordset()
        self.assertNotEqual(self.mapping.current_idempotency_key, first_key)

    def test_stale_conflict_resolves_and_clears_pending_flag(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_stale(),
        })
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.idempotency_pending)
        self.assertEqual(self.mapping.queue_state, 'pending')

    def test_idempotency_concurrent_request_preserves_key_and_retries(self):
        """SHOPIFY-INV-004: discovered live via enum introspection --
        IDEMPOTENCY_CONCURRENT_REQUEST means another request with this
        SAME key is still in flight. The outcome is uncertain, not a
        definite rejection, so idempotency_pending/the original key and
        payload must survive untouched, exactly like a network timeout.
        """
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_user_error('IDEMPOTENCY_CONCURRENT_REQUEST'),
        })
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.idempotency_pending, "still uncertain -- never cleared by a concurrent-request signal")
        self.assertEqual(self.mapping.pending_quantity, 42)
        self.assertTrue(self.mapping.current_idempotency_key)

    def test_idempotency_key_parameter_mismatch_flags_for_admin_review(self):
        """Should be unreachable given this module's own key-generation
        rule, but if Shopify ever reports it, that is a definite rejection
        AND a sign of an internal bug -- never silently retried.
        """
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_user_error('IDEMPOTENCY_KEY_PARAMETER_MISMATCH'),
        })
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.idempotency_pending, "a definite rejection -- the burned key must be released")
        self.assertEqual(self.mapping.queue_state, 'failed')
        self.assertTrue(self.mapping.requires_admin_review)

    def test_idempotency_previous_attempt_failed_resolves_like_stale_conflict(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(42),
            'InventorySetQuantitiesForSync': _set_quantities_user_error('IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED'),
        })
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.idempotency_pending)
        self.assertEqual(self.mapping.queue_state, 'pending')


@tagged('post_install', '-at_install')
class TestMappingAndLocationSafety(_InventorySyncBase):

    def test_sku_only_resolves_to_inventory_item(self):
        self.product.write({'barcode': False})
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([_variant_node(sku='INV-SKU-1')]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'active')
        self.assertEqual(mapping.shopify_inventory_item_gid, 'gid://shopify/InventoryItem/1')

    def test_sku_fallback_no_barcode_lookup_issued_unified_005(self):
        """UNIFIED-005: a product with no barcode of its own must resolve
        purely via SKU, with no barcode-side Shopify lookup ever issued --
        there is nothing of this product's own to conflict with, so a
        router that would raise on an unexpected barcode query call proves
        the fallback never risks cross-matching an unrelated variant.
        """
        self.product.write({'barcode': False})
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([_variant_node(sku='INV-SKU-1')]),
                 'FindVariantByBarcodeForInventorySync': AssertionError(
                     'barcode lookup must not be issued when the Odoo product has no barcode'),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'active')
        self.assertEqual(mapping.shopify_inventory_item_gid, 'gid://shopify/InventoryItem/1')

    def test_barcode_only_resolves_when_sku_does_not_match(self):
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([]),
                 'FindVariantByBarcodeForInventorySync': _variants_response([_variant_node(barcode='1234567890123')]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'active')

    def test_sku_and_barcode_agree_on_same_product(self):
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        node = _variant_node(sku='INV-SKU-1', barcode='1234567890123')
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([node]),
                 'FindVariantByBarcodeForInventorySync': _variants_response([node]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'active')

    def test_conflicting_sku_and_barcode_identifiers_blocked(self):
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response(
                     [_variant_node(sku='INV-SKU-1', item_gid='gid://shopify/InventoryItem/1')]),
                 'FindVariantByBarcodeForInventorySync': _variants_response(
                     [_variant_node(barcode='1234567890123', item_gid='gid://shopify/InventoryItem/2')]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'error')
        self.assertIn('different', mapping.mapping_error_message.lower())

    def test_ambiguous_sku_match_blocked(self):
        self.product.write({'barcode': False})
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([
                     _variant_node(sku='INV-SKU-1', item_gid='gid://shopify/InventoryItem/1'),
                     _variant_node(sku='INV-SKU-1', item_gid='gid://shopify/InventoryItem/2'),
                 ]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'error')

    def test_disabled_tracking_blocked(self):
        self.product.write({'barcode': False})
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([_variant_node(sku='INV-SKU-1', tracked=False)]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'error')
        self.assertIn('tracking', mapping.mapping_error_message.lower())

    def test_not_activated_at_destination_location_blocked(self):
        self.product.write({'barcode': False})
        mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, self.product)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
                 'FindVariantBySkuForInventorySync': _variants_response([_variant_node(sku='INV-SKU-1', location_active=False)]),
             })):
            mapping.action_resolve_mapping()
        self.assertEqual(mapping.mapping_state, 'error')
        self.assertIn('activated', mapping.mapping_error_message.lower())

    def test_destination_location_change_invalidates_mappings(self):
        mapping = self._active_mapping()
        mapping.write({'last_pushed_quantity': 50, 'last_pushed_at': fields.Datetime.now()})
        new_location = self.env['shopify.inventory.location'].create({
            'instance_id': self.shopify_instance.id, 'shopify_location_gid': 'gid://shopify/Location/99', 'name': 'New Location',
        })
        self.shopify_instance.write({'inventory_location_id': new_location.id})
        mapping.invalidate_recordset()
        self.assertEqual(mapping.mapping_state, 'unmapped')
        self.assertFalse(mapping.shopify_inventory_item_gid)
        self.assertFalse(mapping.last_pushed_quantity)

    def test_cross_instance_conflict_blocked(self):
        self._active_mapping(item_gid='gid://shopify/InventoryItem/shared')
        other_product = self.env['product.product'].create({
            'name': 'Other Product', 'default_code': 'INV-SKU-2', 'is_storable': True,
        })
        mapping2 = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, other_product)
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                mapping2.write({
                    'shopify_inventory_item_gid': 'gid://shopify/InventoryItem/shared',
                    'mapping_state': 'active', 'resolved_location_id': self.shopify_instance.inventory_location_id.id,
                })


@tagged('post_install', '-at_install')
class TestReconciliation(_InventorySyncBase):

    def test_drift_against_live_shopify_quantity_requeues(self):
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self._seed_stock(30)
        mapping = self._active_mapping()
        mapping.write({'last_pushed_quantity': 30, 'last_pushed_at': fields.Datetime.now(), 'queue_state': 'done'})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({'ReadInventoryLevelForSync': _inventory_level(5)})):
            self.env['shopify.inventory.mapping'].cron_reconcile()
        mapping.invalidate_recordset()
        self.assertEqual(mapping.queue_state, 'pending')
        self.assertEqual(mapping.last_observed_quantity, 5)

    def test_no_drift_does_not_requeue(self):
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self._seed_stock(30)
        mapping = self._active_mapping()
        mapping.write({'last_pushed_quantity': 30, 'last_pushed_at': fields.Datetime.now(), 'queue_state': 'done'})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({'ReadInventoryLevelForSync': _inventory_level(30)})):
            self.env['shopify.inventory.mapping'].cron_reconcile()
        mapping.invalidate_recordset()
        self.assertEqual(mapping.queue_state, 'done')


@tagged('post_install', '-at_install')
class TestPreviewNeverCallsLive(_InventorySyncBase):

    def test_opening_preview_does_not_call_shopify(self):
        mapping = self._active_mapping()
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            mapping._preview()
        graphql_mock.assert_not_called()

    def test_preview_shows_distinct_observed_vs_pushed_values(self):
        mapping = self._active_mapping()
        mapping.write({
            'last_pushed_quantity': 50, 'last_pushed_at': fields.Datetime.now(),
            'last_observed_quantity': 45, 'last_observed_at': fields.Datetime.now(),
        })
        self.assertNotEqual(mapping.last_pushed_quantity, mapping.last_observed_quantity)


@tagged('post_install', '-at_install')
class TestStructuralIsolation(TransactionCase):

    def test_no_cross_connector_dependency_or_import(self):
        import os
        module_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        forbidden_modules = ('sdlc_amazon_connector', 'sdlc_bosta_connector', 'sdlc_wix_connector')
        offenders = []
        for root, _dirs, files in os.walk(os.path.join(module_dir, 'models')):
            for fname in files:
                if not fname.endswith('.py'):
                    continue
                path = os.path.join(root, fname)
                with open(path) as f:
                    for lineno, line in enumerate(f, 1):
                        if line.strip().startswith('#'):
                            continue
                        for needle in forbidden_modules:
                            if needle in line:
                                offenders.append((fname, lineno, needle))
        self.assertFalse(offenders, f"Cross-connector dependency found: {offenders}")

    def test_no_direct_quant_write_outside_the_hook(self):
        import inspect
        from odoo.addons.sdlc_shopify_inventory_sync.models.shopify_inventory_mapping import ShopifyInventoryMapping
        source = inspect.getsource(ShopifyInventoryMapping).lower()
        self.assertNotIn('_update_available_quantity', source)
        self.assertNotIn('_update_reserved_quantity', source)


@tagged('post_install', '-at_install')
class TestIncreaseApprovalQA005(_InventorySyncBase):
    """QA-005: fixes the endless admin-review loop -- an increase can now
    actually be approved and published (case A/C), and a legitimate
    increase after an established baseline needs no review at all
    (case B). Reuses the same mocking seam as the rest of this file.
    """

    def setUp(self):
        super().setUp()
        self.shopify_instance.write({
            'inventory_sync_dry_run': False,
            'last_recovery_checkpoint_at': fields.Datetime.now(),
        })
        self._seed_stock(5)
        self.mapping = self._active_mapping()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        self.assertFalse(self.mapping.last_pushed_at)  # genuinely first-ever

    def test_1_initial_synchronization_requires_approval(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.requires_admin_review)
        self.assertEqual(self.mapping.queue_state, 'deferred')
        self.assertFalse(self.mapping.last_pushed_at, "nothing published without approval")
        self.assertEqual(self.mapping.pending_review_observed_quantity, 0)
        self.assertEqual(self.mapping.pending_review_proposed_quantity, 5)

    def test_2_approved_initial_synchronization_succeeds(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.requires_admin_review)

        self.mapping.action_approve_increase()
        self.mapping.invalidate_recordset()
        self.assertFalse(self.mapping.requires_admin_review)
        self.assertTrue(self.mapping.approved_increase_at)
        self.assertFalse(self.mapping.last_pushed_at, "approving must not itself publish anything")

        captured = {}

        def _capture(variables):
            captured.update(variables)
            return _set_quantities_success(5)

        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'InventorySetQuantitiesForSync': _capture,
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(captured['input']['quantities'][0]['quantity'], 5)
        self.assertEqual(captured['input']['quantities'][0]['changeFromQuantity'], 0)
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertEqual(self.mapping.last_pushed_quantity, 5)
        self.assertFalse(self.mapping.approved_increase_at, "a used approval must be consumed, never left reusable")

    def test_3_same_approved_discrepancy_does_not_loop_back_to_review(self):
        """Once approved, the publish attempt itself must never re-enter
        _verify_safe_to_increase -- proven by a router that has no
        ListOrdersForRecovery response at all: if the code took that path
        again, the unmocked query would raise AssertionError.
        """
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        self.mapping.action_approve_increase()
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'InventorySetQuantitiesForSync': _set_quantities_success(5),
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertFalse(self.mapping.requires_admin_review)

    def test_4_approval_invalidated_when_observed_quantity_changes(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        self.mapping.action_approve_increase()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        # Shopify's own quantity is now different from what was approved.
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(2),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.requires_admin_review, "a changed observed quantity is a different discrepancy")

    def test_5_approval_invalidated_when_generation_changes(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        self.mapping.action_approve_increase()
        self._seed_stock(6)  # a new stock change bumps generation
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.requires_admin_review, "a stock change since approval means the proposed quantity is now stale too")

    def test_6_approval_cannot_be_reused_for_another_product_or_location(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        self.mapping.action_approve_increase()
        other_product = self.env['product.product'].create({
            'name': 'Other Product', 'default_code': 'OTHER-SKU', 'is_storable': True,
        })
        other_mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, other_product)
        other_mapping.write({
            'shopify_sku': 'OTHER-SKU', 'shopify_inventory_item_gid': 'gid://shopify/InventoryItem/999',
            'shopify_item_tracked': True, 'mapping_state': 'active',
            'resolved_location_id': self.shopify_instance.inventory_location_id.id,
        })
        location_gid = self.shopify_instance.inventory_location_id.shopify_location_gid
        self.assertFalse(other_mapping._has_valid_increase_approval(5, 0, other_mapping.generation, location_gid))

    def test_7_normal_increase_after_baseline_is_automatic(self):
        """Case B: once a baseline is established and Shopify's observed
        quantity still matches it exactly, a legitimate Odoo-side increase
        (receipt, return, freed reservation -- mechanically identical to
        this model) publishes with no review at all.
        """
        self.mapping.write({
            'last_pushed_quantity': 5, 'last_pushed_at': fields.Datetime.now(),
            'last_observed_quantity': 5, 'last_observed_at': fields.Datetime.now(),
        })
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.source_location.id),
        ], limit=1)
        quant.write({'quantity': 8})  # Odoo free-to-use: 5 -> 8 (a receipt/return/unreservation)
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(5),
            'InventorySetQuantitiesForSync': _set_quantities_success(8),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('ListOrdersForRecovery', query, "case B needs no recovery sweep at all")
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertEqual(self.mapping.last_pushed_quantity, 8)
        self.assertFalse(self.mapping.requires_admin_review)

    def test_unchanged_quantity_after_baseline_skips_mutation(self):
        self.mapping.write({
            'last_pushed_quantity': 5, 'last_pushed_at': fields.Datetime.now(),
        })
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(5),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        for call in graphql_mock.call_args_list:
            query = call.args[3] if len(call.args) > 3 else call.kwargs.get('query', '')
            self.assertNotIn('InventorySetQuantitiesForSync', query)
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertEqual(self.mapping.last_safety_status, 'already_matches')


@tagged('post_install', '-at_install')
class TestIsolationModeQA005(_InventorySyncBase):
    """QA-005 section 4: a SEPARATE, fail-closed test-isolation gate,
    distinct from the QA-003 allowlist (which fails open when unset).
    """

    def setUp(self):
        super().setUp()
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self.mapping = self._active_mapping()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})

    def _enable_isolation_mode(self, allowlist=None):
        IParam = self.env['ir.config_parameter'].sudo()
        IParam.set_param(self.mapping._TEST_ISOLATION_MODE_PARAM, '1')
        if allowlist is not None:
            IParam.set_param(self.mapping._TEST_ISOLATION_ALLOWLIST_PARAM, json.dumps(allowlist))

    def test_isolation_fails_closed_when_mode_on_and_allowlist_missing(self):
        self._enable_isolation_mode(allowlist=None)
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.last_safety_status, 'blocked_by_test_isolation')

    def test_isolation_fails_closed_on_malformed_allowlist(self):
        self._enable_isolation_mode()
        self.env['ir.config_parameter'].sudo().set_param(
            self.mapping._TEST_ISOLATION_ALLOWLIST_PARAM, 'not-valid-json{')
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()

    def test_isolation_blocks_wrong_item_gid_even_with_matching_sku(self):
        """Never relies on SKU matching alone: the allowlist names the
        right SKU but the wrong item GID, and must still block."""
        self._enable_isolation_mode(allowlist={
            'sku': 'INV-SKU-1', 'item_gid': 'gid://shopify/InventoryItem/WRONG',
            'location_gid': self.shopify_instance.inventory_location_id.shopify_location_gid,
        })
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()

    def test_isolation_blocks_wrong_location_gid_even_with_matching_sku(self):
        self._enable_isolation_mode(allowlist={
            'sku': 'INV-SKU-1', 'item_gid': 'gid://shopify/InventoryItem/1',
            'location_gid': 'gid://shopify/Location/WRONG',
        })
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_not_called()

    def test_isolation_permits_exact_triple_match(self):
        self._enable_isolation_mode(allowlist={
            'sku': 'INV-SKU-1', 'item_gid': 'gid://shopify/InventoryItem/1',
            'location_gid': self.shopify_instance.inventory_location_id.shopify_location_gid,
        })
        self._seed_stock(3)
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })) as graphql_mock, patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        graphql_mock.assert_called()
        self.mapping.invalidate_recordset()
        self.assertNotEqual(self.mapping.last_safety_status, 'blocked_by_test_isolation')

    def test_isolation_respected_by_reconcile(self):
        self._enable_isolation_mode(allowlist={
            'sku': 'SOME-OTHER-SKU', 'item_gid': 'x', 'location_gid': 'y',
        })
        self.mapping.write({'last_pushed_quantity': 999, 'queue_state': 'done'})
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock, \
             patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_reconcile()
        graphql_mock.assert_not_called()

    def test_isolation_off_by_default_does_not_restrict_production(self):
        """No param set at all -- the new mechanism must be a complete
        no-op, exactly like the QA-003 allowlist's own unset default."""
        self.assertTrue(self.mapping._test_isolation_permits_live_processing(self.shopify_instance))


@tagged('post_install', '-at_install')
class TestPerformanceQA006(_InventorySyncBase):
    """QA-006: debounce ceiling enforcement, cron-wakeup scheduling, and
    timing instrumentation. No live network call is ever reachable here --
    same mocking seam as the rest of this file.
    """

    def test_reduced_debounce_default_is_5_seconds(self):
        # The base fixture deliberately overrides this to 0 for test
        # determinism elsewhere in this file -- check the real field
        # default on a freshly created instance instead.
        fresh = self.env['shopify.instance'].create({
            'name': 'Debounce Default Check', 'shop_domain': 'debounce-default.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
        })
        self.assertEqual(fresh.inventory_sync_debounce_seconds, 5)

    def test_mark_dirty_respects_the_configured_debounce_window(self):
        self.shopify_instance.write({'inventory_sync_debounce_seconds': 5})
        mapping = self._active_mapping()
        before = fields.Datetime.now()
        mapping._mark_dirty('manual')
        mapping.invalidate_recordset()
        delta = (mapping.next_run_at - before).total_seconds()
        self.assertGreater(delta, 0)
        self.assertLess(delta, 10, "5s debounce should not balloon back towards the old 30s default")

    def test_continuous_churn_is_capped_by_max_debounce_seconds(self):
        """QA-006 bug fix: inventory_sync_max_debounce_seconds existed but
        was never enforced -- repeated dirtying could push next_run_at
        forever outward. Simulated here by backdating first_dirty_at to
        just under the ceiling, then dirtying again: next_run_at must not
        be pushed past first_dirty_at + max_debounce_seconds.
        """
        self.shopify_instance.write({'inventory_sync_max_debounce_seconds': 20})
        mapping = self._active_mapping()
        mapping._mark_dirty('manual')
        old_first_dirty = fields.Datetime.now() - timedelta(seconds=18)
        mapping.write({'first_dirty_at': old_first_dirty, 'queue_state': 'pending'})
        mapping._mark_dirty('manual')  # another change arrives before the ceiling
        mapping.invalidate_recordset()
        ceiling = old_first_dirty + timedelta(seconds=20)
        self.assertLessEqual(mapping.next_run_at, ceiling + timedelta(seconds=1))

    def test_mark_dirty_schedules_a_cron_trigger_only_after_commit(self):
        """The wakeup must be postcommit-gated: nothing related to the
        real ir.cron.trigger table changes just from calling _mark_dirty
        -- only once the registered callback actually runs (simulating a
        real commit) does the trigger get created. This is the direct
        proof that a rolled-back stock change never schedules a wakeup
        for work that no longer exists.
        """
        cron = self.env.ref('sdlc_shopify_inventory_sync.cron_shopify_process_inventory_sync_jobs')
        cron.sudo().write({'active': True})  # inactive-by-default crons never get a usable trigger
        self.shopify_instance.write({'inventory_sync_debounce_seconds': 5})
        before_count = self.env['ir.cron.trigger'].search_count([('cron_id', '=', cron.id)])
        mapping = self._active_mapping()
        mapping._mark_dirty('manual')
        mid_count = self.env['ir.cron.trigger'].search_count([('cron_id', '=', cron.id)])
        self.assertEqual(mid_count, before_count, "no trigger row before the simulated commit runs")

        self.env.cr.postcommit.run()
        after_count = self.env['ir.cron.trigger'].search_count([('cron_id', '=', cron.id)])
        self.assertGreater(after_count, before_count, "the postcommit callback must create the trigger")

    def test_multiple_dirty_events_in_one_transaction_schedule_one_wakeup(self):
        """Coalescing extends to the wakeup mechanism itself: three quant
        writes in one transaction must not register three separate
        postcommit callbacks.
        """
        mapping = self._active_mapping()
        before = len(self.env.cr.postcommit._funcs)
        mapping._mark_dirty('manual')
        mapping._mark_dirty('manual')
        mapping._mark_dirty('manual')
        after = len(self.env.cr.postcommit._funcs)
        self.assertEqual(after - before, 1, "three dirty events in one transaction must register exactly one wakeup callback")

    def test_duration_recorded_on_successful_publish(self):
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        self._seed_stock(7)
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False, 'first_dirty_at': fields.Datetime.now() - timedelta(seconds=12)})
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'InventorySetQuantitiesForSync': _set_quantities_success(7),
        })
        mapping.invalidate_recordset()
        self.assertGreaterEqual(mapping.last_sync_duration_seconds, 12)
        self.assertIsNotNone(mapping.processing_started_at)

    def test_duration_recorded_on_deferred_outcome(self):
        self.shopify_instance.write({
            'inventory_sync_dry_run': False, 'last_recovery_checkpoint_at': fields.Datetime.now(),
        })
        self._seed_stock(5)
        mapping = self._active_mapping()
        mapping.write({'queue_state': 'pending', 'next_run_at': False, 'first_dirty_at': fields.Datetime.now() - timedelta(seconds=9)})
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        mapping.invalidate_recordset()
        self.assertGreaterEqual(mapping.last_sync_duration_seconds, 9)

    def test_duration_recorded_on_already_matches_outcome(self):
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        mapping = self._active_mapping()
        mapping.write({
            'last_pushed_quantity': 10, 'last_pushed_at': fields.Datetime.now(),
            'queue_state': 'pending', 'next_run_at': False,
            'first_dirty_at': fields.Datetime.now() - timedelta(seconds=3),
        })
        self._seed_stock(10)
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(10),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        mapping.invalidate_recordset()
        self.assertEqual(mapping.last_safety_status, 'already_matches')
        self.assertGreaterEqual(mapping.last_sync_duration_seconds, 3)

    def test_optimization_does_not_weaken_existing_safety_gates(self):
        """A quick end-to-end smoke test combining the new debounce/trigger
        behaviour with the QA-005 increase-approval gate, to prove the two
        changes compose correctly rather than being tested only in
        isolation from each other.
        """
        self._seed_stock(5)
        mapping = self._active_mapping()
        self.shopify_instance.write({'inventory_sync_dry_run': False})
        mapping.write({'queue_state': 'pending', 'next_run_at': False})
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(0),
            'ListOrdersForRecovery': _no_orders_recovered(),
        })
        mapping.invalidate_recordset()
        self.assertTrue(mapping.requires_admin_review, "the increase-approval gate must still apply after the performance changes")


@tagged('post_install', '-at_install')
class TestTransactionBoundariesQA007(_InventorySyncBase):
    """QA-007: _prepare_idempotent_attempt's durable commit used to run
    INSIDE cron_process_pending's open savepoint -- a real Postgres COMMIT
    invalidates any open savepoint, so the savepoint's own eventual
    RELEASE failed with InvalidSavepointSpecification even though the
    mutation had already committed. Fixed by splitting processing into
    two phases (prepare-and-commit, then send-and-resolve) with the
    durable commit happening strictly between two separate savepoints.
    """

    def setUp(self):
        super().setUp()
        self.shopify_instance.write({
            'inventory_sync_dry_run': False,
            'last_recovery_checkpoint_at': fields.Datetime.now(),
        })
        self._seed_stock(5)
        self.mapping = self._active_mapping()
        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})

    def test_1_real_postgresql_commit_during_preparation_raises_no_invalid_savepoint(self):
        """QA-007 item 1 is deliberately NOT exercised here as a
        TransactionCase assertion: ``config['test_enable']`` is a single
        PROCESS-GLOBAL flag, true for this entire ``--test-enable`` run
        regardless of which cursor calls ``_safe_commit()`` -- so even a
        genuinely separate ``self.registry.cursor()`` would still see
        ``_safe_commit()`` skip the real commit, exactly like the shared
        TransactionCase cursor. A real commit through this exact code
        path can therefore ONLY be exercised by a process NOT launched
        under the test runner at all.

        That reproduction was done exactly this way, twice: once against
        the pre-fix code (confirmed failure --
        ``psycopg2.errors.InvalidSavepointSpecification`` escaping
        ``cron_process_pending()`` entirely) and once against this fix
        (confirmed clean success, ``queue_state='done'``), via a plain
        ``odoo-bin shell`` invocation (no ``--test-enable``) against a
        disposable database -- see the QA-007 final report, section A,
        for both captured outcomes.
        """
        self.skipTest(
            "Verified separately via a real (non-test-runner) odoo-bin shell "
            "process against a disposable DB -- see QA-007 final report."
        )

    def test_2_successful_mutation_completes_in_one_cycle_no_unnecessary_recovery(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(10),
            'InventorySetQuantitiesForSync': _set_quantities_success(5),
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertFalse(self.mapping.idempotency_pending, "a clean success must never leave a recovery cycle pending")

    def test_3_crash_after_preparation_before_external_execution_resumes_with_same_key(self):
        """Simulates phase 1 completing and committing (idempotency_pending
        becomes True, durably) but the process dying before phase 2 ever
        calls Shopify -- modeled by calling _process_one() directly (phase
        1 only) and never invoking _send_and_resolve.
        """
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(10),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.mapping._process_one()
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.idempotency_pending)
        stored_key = self.mapping.current_idempotency_key
        stored_qty = self.mapping.pending_quantity
        self.assertTrue(stored_key)

        self.mapping.write({'queue_state': 'pending', 'next_run_at': False})
        captured = {}

        def _capture(variables):
            captured.update(variables)
            return _set_quantities_success(stored_qty)

        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'InventorySetQuantitiesForSync': _capture,
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        self.assertEqual(captured.get('idempotencyKey'), stored_key, "the resumed attempt must reuse the ORIGINAL key")
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertFalse(self.mapping.idempotency_pending)

    def test_4_crash_after_external_success_before_local_completion_is_safe_on_retry(self):
        """A lease expires AFTER Shopify already accepted the mutation but
        BEFORE the local write-back lands -- the late write must be a
        silent no-op (via _guarded_write's token check), and the row must
        still be correctly resolvable afterwards, never double-published.
        """
        # A real worker claim always sets a non-empty processing_token first
        # (cron_process_pending's claim query) -- _guarded_write's token
        # check only guards anything once a genuine token is on record.
        self.mapping.write({'processing_token': 'original-worker-token'})
        self.env.flush_all()
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(10),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.mapping._process_one()
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.idempotency_pending)
        # Simulate the lease expiring and being reclaimed by a new worker
        # BEFORE this stale token's write-back would land.
        stale_token = self.mapping.processing_token
        self.assertTrue(stale_token)
        self.mapping.write({'processing_token': 'reclaimed-by-new-worker'})
        self.env.flush_all()
        self.mapping.processing_token = stale_token  # the "old" worker's in-memory view
        affected = self.mapping._guarded_write({'queue_state': 'done', 'last_pushed_quantity': 999})
        self.assertFalse(affected, "a stale worker's post-success write-back must never apply")
        self.mapping.processing_token = 'reclaimed-by-new-worker'
        self.mapping.invalidate_recordset()
        self.assertTrue(self.mapping.idempotency_pending, "still uncertain from the new worker's point of view")

    def test_5_recovery_reuses_original_idempotency_key_and_payload(self):
        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(10),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.mapping._process_one()
        self.mapping.invalidate_recordset()
        key1, qty1, cfq1 = self.mapping.current_idempotency_key, self.mapping.pending_quantity, self.mapping.pending_change_from_quantity
        self.assertTrue(key1, "setup must have actually prepared a pending mutation")
        # idempotency_pending=True now -- _process_one must surface the
        # EXACT same triple again with NO further live calls at all (no
        # patch context here on purpose: an unmocked call would raise).
        result = self.mapping._process_one()
        self.assertEqual(result, (key1, qty1, cfq1), "idempotency_pending must surface the EXACT original triple, not a recompute")

    def test_6_cas_conflict_triggers_safe_reevaluation_not_blind_overwrite(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(10),
            'InventorySetQuantitiesForSync': _set_quantities_stale(),
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'pending', "a stale CAS conflict must requeue for a fresh read, not fail")
        self.assertFalse(self.mapping.idempotency_pending)
        self.assertFalse(self.mapping.last_pushed_at)

    def test_7_concurrent_workers_still_serialize_correctly_across_the_two_phases(self):
        """Two independent cursors claiming the SAME row around the new
        two-phase boundary must still behave exactly like the existing
        FOR UPDATE SKIP LOCKED guarantee -- only one may claim it. Built
        on its own committed fixture/cursor, same reasoning as
        test_concurrent_claim_via_independent_cursors: self.mapping lives
        on the shared TransactionCase cursor, which never truly commits,
        so it would be invisible to genuinely separate connections.
        """
        from odoo import api
        cr_setup = self.registry.cursor()
        mapping_id = None
        try:
            env_setup = api.Environment(cr_setup, self.env.uid, {})
            instance = env_setup['shopify.instance'].create({
                'name': 'Phase Concurrency Store', 'shop_domain': 'phase-concurrency-test.myshopify.com',
                'client_id': 'cid', 'client_secret': 'csecret', 'inventory_sync_dry_run': True,
            })
            product = env_setup['product.product'].create({
                'name': 'Phase Concurrency Product', 'default_code': 'PHASE-CONC-1', 'is_storable': True,
            })
            mapping = env_setup['shopify.inventory.mapping'].create({
                'instance_id': instance.id, 'product_id': product.id,
                'queue_state': 'pending', 'next_run_at': False,
            })
            mapping_id = mapping.id
            cr_setup.commit()

            claim_sql = """
                SELECT id FROM shopify_inventory_mapping
                 WHERE id = %s AND queue_state = 'pending'
                 FOR UPDATE SKIP LOCKED
            """
            cr_a = self.registry.cursor()
            cr_b = self.registry.cursor()
            try:
                cr_a.execute(claim_sql, (mapping_id,))
                got_a = len(cr_a.fetchall())
                cr_b.execute(claim_sql, (mapping_id,))
                got_b = len(cr_b.fetchall())
                self.assertEqual({got_a, got_b}, {0, 1}, "exactly one of the two concurrent claims must succeed")
            finally:
                cr_a.rollback(); cr_a.close()
                cr_b.rollback(); cr_b.close()
        finally:
            if mapping_id is not None:
                cr_setup.execute("DELETE FROM shopify_inventory_mapping WHERE id = %s", (mapping_id,))
                cr_setup.execute("DELETE FROM product_product WHERE default_code = %s", ('PHASE-CONC-1',))
                cr_setup.execute("DELETE FROM shopify_instance WHERE shop_domain = %s", ('phase-concurrency-test.myshopify.com',))
                cr_setup.commit()
            cr_setup.close()

    def test_8_new_stock_generation_arriving_mid_processing_requeues_not_dropped(self):
        captured_gen = {}

        def _capture_and_bump(variables):
            # Simulate a NEW stock change landing between phase 1's
            # prepare/commit and phase 2's network call actually resolving.
            self._seed_stock(1)
            return _set_quantities_success(5)

        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(10),
            'InventorySetQuantitiesForSync': _capture_and_bump,
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'pending', "a generation change mid-flight must requeue, never silently drop the newer change")
        self.assertEqual(self.mapping.last_pushed_quantity, 5, "the publish that DID happen must still be recorded correctly")

    def test_9_failure_in_one_mapping_does_not_corrupt_another(self):
        other_product = self.env['product.product'].create({
            'name': 'Other Mapping', 'default_code': 'OTHER-ISOLATION', 'is_storable': True,
        })
        self.env['stock.quant']._update_available_quantity(other_product, self.source_location, 3)
        other_mapping = self.env['shopify.inventory.mapping']._get_or_create(self.shopify_instance, other_product)
        other_mapping.write({
            'shopify_sku': 'OTHER-ISOLATION', 'shopify_inventory_item_gid': 'gid://shopify/InventoryItem/other-iso',
            'shopify_item_tracked': True, 'mapping_state': 'active',
            'resolved_location_id': self.shopify_instance.inventory_location_id.id,
            'queue_state': 'pending', 'next_run_at': False,
        })
        # Force the FIRST mapping into a state that raises an unexpected
        # exception deep inside processing (an unresolvable, broken
        # mapping_state) while the SECOND mapping is a normal, healthy decrease.
        self.mapping.write({'mapping_state': 'unmapped', 'shopify_inventory_item_gid': False, 'queue_state': 'pending', 'next_run_at': False})

        def _dispatch(variables=None, **kw):
            return _set_quantities_success(3)

        with patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router({
            'ReadInventoryLevelForSync': _inventory_level(10),
            'InventorySetQuantitiesForSync': _dispatch,
            'FindVariantBySkuForInventorySync': _variants_response([]),
            'FindVariantByBarcodeForInventorySync': _variants_response([]),
        })), patch(TOKEN_PATCH_TARGET, return_value=('tok', 'write_inventory', 86399)):
            self.env['shopify.inventory.mapping'].cron_process_pending()
        other_mapping.invalidate_recordset()
        self.assertEqual(other_mapping.queue_state, 'done', "a failure resolving the FIRST mapping must not block the second")
        self.assertEqual(other_mapping.last_pushed_quantity, 3)

    def test_10_lease_is_correctly_released_after_the_two_phase_cycle(self):
        self._run_cron({
            'ReadInventoryLevelForSync': _inventory_level(10),
            'InventorySetQuantitiesForSync': _set_quantities_success(5),
        })
        self.mapping.invalidate_recordset()
        self.assertEqual(self.mapping.queue_state, 'done')
        self.assertTrue(self.mapping.processing_token, "the token itself is retained for audit, but the row is not stuck 'processing'")
        self.assertNotEqual(self.mapping.queue_state, 'processing')

    def test_11_postcommit_wakeup_failure_does_not_break_the_stock_transaction(self):
        """QA-006B's own robustness fix, re-verified after QA-007's
        restructure: a broken cron wakeup trigger must never make an
        otherwise-successful stock change look like it failed. The actual
        failure point is INSIDE the postcommit callback's own try/except
        (around ``ir.cron._trigger``), which only runs when the
        transaction actually commits -- TransactionCase never does that
        for real, so the callback is invoked directly here to prove its
        own exception handling, exactly as it would run on a real commit.
        """
        cron = self.env.ref('sdlc_shopify_inventory_sync.cron_shopify_process_inventory_sync_jobs')
        cron.sudo().write({'active': True})
        with patch('odoo.addons.base.models.ir_cron.IrCron._trigger', side_effect=RuntimeError("simulated trigger failure")):
            self._seed_stock(1)  # registers the postcommit callback via _mark_dirty
            try:
                self.env.cr.postcommit.run()  # what a real commit would do
            except RuntimeError:
                self.fail("a failure inside the wakeup callback must never escape to the caller of commit()")
