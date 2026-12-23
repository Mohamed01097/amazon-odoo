"""PROD-012: FBA Opening Balance -- security, snapshot integrity, cutover
consistency, inventory-adjustment safety, one-time-application protection,
and preview completeness.

Reuses TestAmazonInventoryReconciliationPhase6's fixture helpers (instance/
product/stock creation, audit-run simulation) -- the audit engine itself is
tested there; this file is scoped to the opening-balance feature built on
top of it.
"""
from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from . import test_inventory_reconciliation_phase6 as p6

Base = p6.TestAmazonInventoryReconciliationPhase6


@tagged('post_install', '-at_install', 'amazon_opening_balance')
class TestOpeningBalance(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create(
            {'name': 'Amazon Opening Balance Test Company'})
        Warehouse = self.env['stock.warehouse'].sudo().with_company(self.company)
        source = Warehouse.create({'name': 'OB Source', 'code': 'OBSRC', 'company_id': self.company.id})
        fba = Warehouse.create({'name': 'OB FBA', 'code': 'OBFBA', 'company_id': self.company.id})
        self.instance = self._create_instance(
            self.company, source, fba, suffix='OB', marketplace='A1F83G8C2ARO7P')
        self.env['ir.config_parameter'].sudo().set_param(
            'amazon_connector.inventory_reconciliation_mode', 'manual')

        self.manager_user = self.env['res.users'].sudo().create({
            'name': 'OB Manager', 'login': 'ob_manager',
            'company_id': self.company.id, 'company_ids': [Command.set([self.company.id])],
            'group_ids': [Command.set([
                self.env.ref('sdlc_amazon_connector.group_amazon_manager').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        self.tech_admin_user = self.env['res.users'].sudo().create({
            'name': 'OB Tech Admin', 'login': 'ob_tech_admin',
            'company_id': self.company.id, 'company_ids': [Command.set([self.company.id])],
            'group_ids': [Command.set([
                self.env.ref('sdlc_amazon_connector.group_amazon_technical_admin').id,
                self.env.ref('sdlc_amazon_connector.group_amazon_manager').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        self.plain_user = self.env['res.users'].sudo().create({
            'name': 'OB Plain User', 'login': 'ob_plain_user',
            'company_id': self.company.id, 'company_ids': [Command.set([self.company.id])],
            'group_ids': [Command.set([self.env.ref('base.group_user').id])],
        })

    _create_instance = Base._create_instance
    _create_product = Base._create_product
    _summary = staticmethod(Base._summary)
    _response = staticmethod(Base._response)
    _run = Base._run
    _quantity_at = staticmethod(Base._quantity_at)
    _put_stock = Base._put_stock

    def _qty(self, product, location):
        return self._quantity_at(product, location, self.instance.company_id)

    def _snapshot(self):
        product, _amazon_product = self._create_product('OB-1')
        run = self._run(
            self._summary('OB-1', sellable=50, reserved=10, unsellable=2, customer_orders=4),
        )
        return product, run

    # ------------------------------------------------------------------
    # Core behavior (preserved from the original patch)
    # ------------------------------------------------------------------

    def test_01_loads_stock_and_cutover(self):
        product, run = self._snapshot()
        instance = self.instance.with_user(self.manager_user)
        result = instance.action_apply_opening_balance(run)
        self.assertEqual(self._qty(product, instance.fba_sellable_location_id), 50)
        self.assertEqual(self._qty(product, instance.fba_reserved_location_id), 6)
        self.assertEqual(self._qty(product, instance.fba_unsellable_location_id), 2)
        self.assertEqual(instance.fba_sale_stock_cutover_at, run.completed_at)
        self.assertTrue(instance.opening_balance_applied_at)
        self.assertEqual(result['unmapped_skus'], [])
        self.assertIn(product.display_name, result['zero_cost_products'])
        # Durable history was recorded, not just the latest pointer.
        log = self.env['amazon.opening.balance.log'].sudo().search(
            [('instance_id', '=', instance.id)])
        self.assertEqual(len(log), 1)
        self.assertEqual(log.run_id, run)
        self.assertEqual(log.applied_by, self.manager_user)

    def test_02_customer_order_units_optional(self):
        product, run = self._snapshot()
        instance = self.instance.with_user(self.manager_user)
        instance.action_apply_opening_balance(run, include_customer_orders=True)
        self.assertEqual(self._qty(product, instance.fba_sellable_location_id), 54)

    # ------------------------------------------------------------------
    # Section 2: security
    # ------------------------------------------------------------------

    def test_03_plain_user_cannot_apply_via_the_model_method_directly(self):
        """The model method itself enforces authorization -- not just the
        wizard's own button -- so a direct RPC call bypassing the wizard
        gets the same rejection."""
        _product, run = self._snapshot()
        instance = self.instance.with_user(self.plain_user)
        with self.assertRaises(AccessError):
            instance.action_apply_opening_balance(run)

    def test_03b_plain_user_cannot_read_the_preview_either(self):
        _product, run = self._snapshot()
        instance = self.instance.with_user(self.plain_user)
        with self.assertRaises(AccessError):
            instance._opening_balance_plan(run)

    def test_03c_wizard_action_apply_also_rejects_a_plain_user(self):
        _product, run = self._snapshot()
        wizard = self.env['amazon.opening.balance.wizard'].with_user(self.plain_user).create({
            'instance_id': self.instance.id, 'run_id': run.id,
        })
        with self.assertRaises(AccessError):
            wizard.action_apply()

    def test_04_run_from_another_instance_is_rejected(self):
        _product, run = self._snapshot()
        other_company = self.env['res.company'].sudo().create({'name': 'OB Other Co'})
        Warehouse = self.env['stock.warehouse'].sudo().with_company(other_company)
        other_source = Warehouse.create({'name': 'Other Source', 'code': 'OOSRC', 'company_id': other_company.id})
        other_fba = Warehouse.create({'name': 'Other FBA', 'code': 'OOFBA', 'company_id': other_company.id})
        other_instance = self._create_instance(
            other_company, other_source, other_fba, suffix='OTHER', marketplace='A1PA6795UKMFR9')
        with self.assertRaises(UserError):
            other_instance.with_user(self.manager_user)._opening_balance_plan(run)

    def test_05_readonly_audit_fields_cannot_be_written_directly(self):
        """Odoo's field-level readonly=True is a UI hint only -- it does not
        stop a direct write() call. A real server-side guard is required.
        This is exactly what a plain RPC client's write() call looks like:
        not sudo'd, whatever context it chooses to send."""
        with self.assertRaises(AccessError):
            self.instance.with_user(self.manager_user).write(
                {'opening_balance_applied_at': fields.Datetime.now()})
        with self.assertRaises(AccessError):
            self.instance.with_user(self.manager_user).write({'opening_balance_run_id': False})

    def test_05b_forged_context_flag_does_not_bypass_the_guard(self):
        """PROD-013: the PROD-012 guard originally keyed off a context flag
        (_allow_opening_balance_write) -- but context is entirely client-
        controllable over RPC, so any caller could forge that exact key
        themselves. The real guard is self.env.su, which only becomes True
        via a server-side .sudo() call that no RPC parameter can trigger.
        Prove the forged flag alone, without real sudo, still fails."""
        with self.assertRaises(AccessError):
            self.instance.with_user(self.manager_user).with_context(
                _allow_opening_balance_write=True,
            ).write({'opening_balance_applied_at': fields.Datetime.now()})

    def test_05c_sudo_is_required_and_sufficient_for_the_sanctioned_path(self):
        """The ONLY way these fields legitimately change is through
        action_apply_opening_balance()'s own internal self.sudo().write() --
        confirm that real sudo (never reachable via any RPC parameter) is
        both necessary and sufficient, so the sanctioned path keeps working."""
        self.instance.sudo().write({'opening_balance_applied_at': fields.Datetime.now()})
        self.assertTrue(self.instance.opening_balance_applied_at)

    def test_05d_forged_metadata_at_create_time_is_rejected(self):
        with self.assertRaises(AccessError):
            self.env['amazon.instance'].with_user(self.manager_user).create({
                'name': 'Forged at Create', 'company_id': self.company.id,
                'seller_id': 'FORGE-SELLER', 'marketplace_id': 'A1F83G8C2ARO7P',
                'opening_balance_applied_at': fields.Datetime.now(),
            })

    def test_05e_opening_balance_log_is_read_only_for_everyone_but_internal_code(self):
        """A manager -- who CAN apply an opening balance -- still cannot
        create, edit or delete the resulting log entry directly; only the
        sanctioned action's own sudo'd create() may write it, and no access
        level (not even Technical Administrator) can unlink it at all."""
        Log = self.env['amazon.opening.balance.log']
        with self.assertRaises(AccessError):
            Log.with_user(self.manager_user).create({
                'instance_id': self.instance.id, 'run_id': 1,
                'snapshot_at': fields.Datetime.now(),
            })
        real_log = Log.sudo().create({
            'instance_id': self.instance.id, 'company_id': self.company.id,
            'run_id': self.env[
                'amazon.inventory.reconciliation.run'].sudo().create(
                {'instance_id': self.instance.id, 'trigger': 'manual'}).id,
            'snapshot_at': fields.Datetime.now(),
        })
        with self.assertRaises(AccessError):
            real_log.with_user(self.manager_user).write({'reason': 'tampering'})
        with self.assertRaises(AccessError):
            real_log.with_user(self.tech_admin_user).unlink()
        with self.assertRaises(AccessError):
            real_log.with_user(self.plain_user).read(['reason'])

    def test_05f_technical_admin_cannot_create_write_or_unlink_log_rows_directly(self):
        """PROD-014: the one real gap PROD-013 left open -- ir.model.access
        previously granted group_amazon_technical_admin direct write/create
        (1,1,1,0) on this model, meaning the HIGHEST privilege tier could
        forge or tamper with the audit trail directly, bypassing the
        action_apply_opening_balance workflow entirely. Now blocked for
        every user, with no exception for Technical Administrators: only a
        genuine server-side .sudo() call (self.env.su) may create a row, and
        NOTHING may write or unlink one, ever, by anyone."""
        Log = self.env['amazon.opening.balance.log']
        run = self.env['amazon.inventory.reconciliation.run'].sudo().create(
            {'instance_id': self.instance.id, 'trigger': 'manual'})
        with self.assertRaises(AccessError):
            Log.with_user(self.tech_admin_user).create({
                'instance_id': self.instance.id, 'run_id': run.id,
                'snapshot_at': fields.Datetime.now(),
            })
        real_log = Log.sudo().create({
            'instance_id': self.instance.id, 'company_id': self.company.id,
            'run_id': run.id, 'snapshot_at': fields.Datetime.now(),
        })
        with self.assertRaises(AccessError):
            real_log.with_user(self.tech_admin_user).write({'reason': 'forged by tech admin'})
        # Even a genuine .sudo() call cannot write or unlink -- true
        # immutability has no privileged-user exception at all.
        with self.assertRaises(AccessError):
            real_log.sudo().write({'reason': 'forged via sudo'})
        with self.assertRaises(AccessError):
            real_log.sudo().unlink()

    def test_05g_opening_balance_log_is_isolated_per_company(self):
        """Multi-company isolation must hold for the audit log itself, not
        just for the stock/instance data it describes."""
        other_company = self.env['res.company'].sudo().create({'name': 'OB Log Other Co'})
        other_user = self.env['res.users'].sudo().create({
            'name': 'Other Co User', 'login': 'ob_log_other_co_user',
            'company_id': other_company.id, 'company_ids': [(6, 0, [other_company.id])],
            'group_ids': [(6, 0, [self.env.ref('sdlc_amazon_connector.group_amazon_manager').id])],
        })
        product, run = self._snapshot()
        self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        visible_to_other = self.env['amazon.opening.balance.log'].with_user(
            other_user).search([('instance_id', '=', self.instance.id)])
        self.assertFalse(visible_to_other)

    def test_06_cross_company_product_is_rejected(self):
        """Defense in depth: the audit engine itself already refuses to
        process a cross-company product mapping (confirmed by _process_run
        failing below) -- this is the realistic, only-real-world path, and
        it is already rejected before this feature's own extra check in
        _opening_balance_plan would even be reached."""
        other_company = self.env['res.company'].sudo().create({'name': 'OB Product Co'})
        foreign_product = self.env['product.product'].sudo().with_company(other_company).create({
            'name': 'Foreign', 'type': 'consu', 'is_storable': True, 'company_id': other_company.id,
        })
        self.env['amazon.product'].sudo().create({
            'name': 'Amazon OB-FOREIGN', 'instance_id': self.instance.id, 'sku': 'OB-FOREIGN',
            'fulfillment_channel': 'AFN', 'odoo_product_id': foreign_product.id,
        })
        run = self.env['amazon.inventory.reconciliation.run'].sudo().create({
            'instance_id': self.instance.id, 'trigger': 'manual',
        })
        from unittest.mock import patch as mock_patch
        from odoo.addons.sdlc_amazon_connector.models.amazon_api import AmazonAPI
        with (
            mock_patch.object(
                type(self.instance), '_get_access_token_or_raise',
                return_value='reconciliation-access-token',
            ),
            mock_patch.object(
                AmazonAPI, 'get_all_inventory_summaries', autospec=True,
                return_value=self._response(self._summary('OB-FOREIGN', sellable=5)),
            ),
        ):
            self.assertFalse(run._process_run())
        self.assertIn('another company', run.last_error)

    # ------------------------------------------------------------------
    # Section 3: snapshot integrity
    # ------------------------------------------------------------------

    def test_06b_unmapped_sku_with_stock_hard_blocks_the_apply(self):
        """Deliberate improvement over the original patch, which only
        reported an unmapped SKU informationally: silently proceeding while
        skipping a real Amazon quantity is exactly the "omit physical
        inventory incorrectly" failure this feature must not allow."""
        product, _amazon_product = self._create_product('OB-MAPPED')
        run = self._run(
            self._summary('OB-MAPPED', sellable=10),
            self._summary('OB-GHOST', sellable=7),
        )
        with self.assertRaises(UserError) as ctx:
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        self.assertIn('OB-GHOST', str(ctx.exception))
        self.assertEqual(self._qty(product, self.instance.fba_sellable_location_id), 0.0)

    def test_07_incomplete_run_is_rejected(self):
        _product, run = self._snapshot()
        run.sudo().write({'snapshot_complete': False})
        with self.assertRaises(UserError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)

    def test_08_duplicate_product_mapping_is_a_blocking_issue(self):
        product, _amazon_product = self._create_product('OB-DUP-A')
        self.env['amazon.product'].sudo().create({
            'name': 'Amazon OB-DUP-B', 'instance_id': self.instance.id, 'sku': 'OB-DUP-B',
            'fulfillment_channel': 'AFN', 'odoo_product_id': product.id,
        })
        run = self._run(
            self._summary('OB-DUP-A', sellable=10),
            self._summary('OB-DUP-B', sellable=20),
        )
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(run)
        self.assertTrue(any('same product' in issue for issue in issues))
        with self.assertRaises(UserError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)

    def test_09_negative_amazon_quantity_is_a_blocking_issue(self):
        product, _amazon_product = self._create_product('OB-NEG')
        run = self._run(self._summary('OB-NEG', sellable=10))
        line = run.reconciliation_ids.filtered(lambda recon_line: recon_line.sku == 'OB-NEG')
        line.sudo().write({'amazon_sellable': -5.0})
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(run)
        self.assertTrue(any('negative' in issue for issue in issues))

    def test_10_product_with_existing_stock_missing_from_the_run_blocks(self):
        """_process_run() creates a reconciliation line for every currently-
        mapped amazon.product, even one absent from Amazon's own response
        (at zero), so a product only ends up truly missing from a run when
        its amazon.product mapping was deleted after it already had FBA
        stock applied. That stale stock would otherwise be silently left
        untouched while everything else resets to a new snapshot."""
        self._create_product('OB-1')
        stale_product, stale_mapping = self._create_product('OB-STALE')
        earlier_run = self._run(
            self._summary('OB-1', sellable=50, reserved=10, unsellable=2, customer_orders=4),
            self._summary('OB-STALE', sellable=9),
        )
        self.instance.with_user(self.manager_user).action_apply_opening_balance(earlier_run)
        self.assertEqual(self._qty(stale_product, self.instance.fba_sellable_location_id), 9)
        stale_mapping.sudo().unlink()  # the SKU is no longer mapped at all

        later_run = self._run(
            self._summary('OB-1', sellable=55, reserved=10, unsellable=2, customer_orders=4),
        )
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(later_run)
        self.assertTrue(any('not present in this audit run' in issue for issue in issues))

    def test_11_stock_moved_after_the_snapshot_blocks_applying_it(self):
        """No prior application involved here on purpose -- reference_at is
        max(snapshot_at, opening_balance_applied_at), so applying first
        would make applied_at (not the snapshot) the reference, which is
        exactly what test_12b/test_22 exercise instead. This test isolates
        the plain, first-time, snapshot-only case."""
        import datetime
        product, _amazon_product = self._create_product('OB-1')
        old_run = self._run(self._summary('OB-1', sellable=50, reserved=10, unsellable=2, customer_orders=4))
        old_run.sudo().write({
            'completed_at': fields.Datetime.now() - datetime.timedelta(hours=2),
        })
        # A real movement happens strictly after that old snapshot's instant.
        self._put_stock(product, self.instance.fba_sellable_location_id, 999)
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(old_run)
        self.assertTrue(any('completed after' in issue for issue in issues))

    # ------------------------------------------------------------------
    # Section 4: cutover consistency
    # ------------------------------------------------------------------

    def test_12_order_import_cutover_gap_is_blocked_unconditionally(self):
        """PROD-014: acknowledging a gap's size does not RECONCILE it -- it
        doesn't prove the orders/stock movements inside that window are
        accounted for exactly once. No deterministic reconciliation
        mechanism exists, so this is now a hard, unconditional block with
        no acknowledgement escape hatch at all; force=True (a different
        authorization dimension entirely) must never substitute for it."""
        import datetime
        _product, run = self._snapshot()
        self.instance.sudo().write({
            'order_import_cutover_at': run.completed_at - datetime.timedelta(minutes=10),
        })
        with self.assertRaises(UserError) as ctx:
            self.instance.with_user(self.manager_user).action_apply_opening_balance(
                run, force=True, reason='attempt override')
        self.assertIn('Order Import Cutover', str(ctx.exception))
        self.assertIn('BLOCKED', str(ctx.exception).upper())

    def test_12b_cutover_after_the_snapshot_is_also_blocked(self):
        """Both directions of the gap are unsafe (overstatement one way,
        double-deduction the other) -- this covers the direction test_12
        doesn't: cutover AFTER the snapshot."""
        import datetime
        _product, run = self._snapshot()
        self.instance.sudo().write({
            'order_import_cutover_at': run.completed_at + datetime.timedelta(minutes=10),
        })
        with self.assertRaises(UserError) as ctx:
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        self.assertIn('Order Import Cutover', str(ctx.exception))

    def test_12c_there_is_no_remaining_bypass_parameter(self):
        """The PROD-013 acknowledgement mechanism (acknowledge_cutover_gap_
        seconds) has been removed entirely, not merely defaulted off -- a
        caller who still tries to pass it (e.g. stale integration code, or
        a deliberate bypass attempt) gets a hard TypeError, not a silent
        no-op or a successful bypass."""
        import datetime
        _product, run = self._snapshot()
        self.instance.sudo().write({
            'order_import_cutover_at': run.completed_at - datetime.timedelta(minutes=10),
        })
        with self.assertRaises(TypeError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(
                run, acknowledge_cutover_gap_seconds=600)

    def test_12d_aligning_the_cutover_to_the_snapshot_exactly_still_works(self):
        """The safe, real way to proceed: actually align the two instants
        (a normal configuration action, not a bypass) -- this must still
        succeed, confirming the block targets the GAP, not the feature."""
        product, run = self._snapshot()
        self.instance.sudo().write({'order_import_cutover_at': run.completed_at})
        result = self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        self.assertEqual(result['adjustments'], 3)
        self.assertEqual(self._qty(product, self.instance.fba_sellable_location_id), 50)

    def test_13_fba_cutover_mismatch_requires_the_reapply_workflow(self):
        _product, run = self._snapshot()
        # Deliberately offset from the run's own snapshot instant -- using
        # "now" for both could collide at Datetime's second-level storage
        # precision and defeat the mismatch this test means to exercise.
        import datetime
        self.instance.sudo().write({
            'fba_sale_stock_cutover_at': run.completed_at + datetime.timedelta(hours=1),
        })
        with self.assertRaises(UserError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)

    # ------------------------------------------------------------------
    # Section 5: inventory-adjustment safety
    # ------------------------------------------------------------------

    def test_14_only_the_three_fba_locations_are_touched(self):
        product, run = self._snapshot()
        source_wh = self.instance.fba_source_location_id.warehouse_id
        before_main = self._quantity_at(
            product, source_wh.lot_stock_id, self.instance.company_id,
        ) if source_wh else 0.0
        self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        after_main = self._quantity_at(
            product, source_wh.lot_stock_id, self.instance.company_id,
        ) if source_wh else 0.0
        self.assertEqual(before_main, after_main)

    def test_15_duplicate_quant_rows_block_rather_than_silently_miscorrect(self):
        """Verified empirically: Odoo's own inventory_quantity_auto_apply
        resolves to a SINGLE matching quant (by product/location/lot/
        package/owner) and sets its quantity directly -- it does not
        consolidate two pre-existing rows that already share that exact
        key (itself a data anomaly real stock moves never produce). Rather
        than silently update one and strand the other, this must block."""
        product, run = self._snapshot()
        location = self.instance.fba_sellable_location_id
        self.env['stock.quant'].sudo().create({
            'product_id': product.id, 'location_id': location.id, 'quantity': 5,
        })
        self.env['stock.quant'].sudo().create({
            'product_id': product.id, 'location_id': location.id, 'quantity': 3,
        })
        with self.assertRaises(UserError) as ctx:
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        self.assertIn('separate stock.quant rows', str(ctx.exception))
        # Nothing was touched -- neither quant's value changed.
        self.assertEqual(self._qty(product, location), 8.0)

    def test_15b_lot_tracked_products_are_explicitly_blocked_not_silently_misapplied(self):
        """PROD-013 Section 4: confirmed empirically (debug shell) that
        inventory_quantity_auto_apply on a lot/serial-tracked product with
        no lot_id does NOT raise -- it silently creates a quant holding the
        full target quantity with no lot/serial at all, a real data-
        integrity problem. The Amazon snapshot has no per-lot breakdown, so
        this must be an explicit block, never a silent pass-through -- even
        when the distinct lots were previously (incorrectly) exempted from
        the narrower duplicate-unqualified-quant check this test used to
        verify."""
        lot_product, _amazon_product = self._create_product('OB-LOT')
        lot_product.sudo().write({'tracking': 'lot'})
        lot_a = self.env['stock.lot'].sudo().create(
            {'name': 'LOT-A', 'product_id': lot_product.id, 'company_id': self.company.id})
        lot_b = self.env['stock.lot'].sudo().create(
            {'name': 'LOT-B', 'product_id': lot_product.id, 'company_id': self.company.id})
        location = self.instance.fba_sellable_location_id
        self.env['stock.quant'].sudo().create({
            'product_id': lot_product.id, 'location_id': location.id, 'quantity': 5, 'lot_id': lot_a.id,
        })
        self.env['stock.quant'].sudo().create({
            'product_id': lot_product.id, 'location_id': location.id, 'quantity': 3, 'lot_id': lot_b.id,
        })
        _product, run = self._snapshot()
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(run)
        self.assertTrue(any('lot/serial tracked' in issue for issue in issues))
        # Neither lot's quantity moved.
        Quant = self.env['stock.quant'].sudo()
        self.assertEqual(Quant.search([
            ('product_id', '=', lot_product.id), ('location_id', '=', location.id), ('lot_id', '=', lot_a.id),
        ]).quantity, 5.0)
        self.assertEqual(Quant.search([
            ('product_id', '=', lot_product.id), ('location_id', '=', location.id), ('lot_id', '=', lot_b.id),
        ]).quantity, 3.0)

    def test_15c_serial_tracked_products_are_explicitly_blocked(self):
        serial_product, _amazon_product = self._create_product('OB-SERIAL')
        serial_product.sudo().write({'tracking': 'serial'})
        _product, run = self._snapshot()
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(run)
        self.assertTrue(any('lot/serial tracked' in issue for issue in issues))

    def test_15d_package_qualified_existing_stock_blocks_rather_than_undercounts(self):
        """Same miscount class as the duplicate-unqualified-quant check, but
        triggered by legitimate package-tracked stock coexisting with a
        plain quant: inventory_quantity_auto_apply only ever touches the
        unqualified quant, so the package's quantity would be silently left
        out of the real total."""
        pkg_product, _amazon_product = self._create_product('OB-PKG')
        location = self.instance.fba_sellable_location_id
        package = self.env['stock.package'].sudo().create({'name': 'OB-PKG-1'})
        self.env['stock.quant'].sudo().create({
            'product_id': pkg_product.id, 'location_id': location.id, 'quantity': 4, 'package_id': package.id,
        })
        _product, run = self._snapshot()
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(run)
        self.assertTrue(any('lot, package, or owner' in issue for issue in issues))

    def test_15e_owner_qualified_existing_stock_blocks_rather_than_undercounts(self):
        owner_product, _amazon_product = self._create_product('OB-OWNER')
        location = self.instance.fba_sellable_location_id
        owner = self.env['res.partner'].sudo().create({'name': 'OB Consignment Owner'})
        self.env['stock.quant'].sudo().create({
            'product_id': owner_product.id, 'location_id': location.id, 'quantity': 6, 'owner_id': owner.id,
        })
        _product, run = self._snapshot()
        _rows, _unmapped, issues = self.instance.with_user(
            self.manager_user)._opening_balance_plan(run)
        self.assertTrue(any('lot, package, or owner' in issue for issue in issues))

    def test_16_no_direct_sql_write_to_stock_quant_quantity(self):
        """The implementation must go through standard inventory-adjustment
        mechanisms (inventory_quantity_auto_apply), never a raw UPDATE."""
        import inspect
        instance_cls = type(self.instance)
        source = (
            inspect.getsource(instance_cls._opening_balance_plan)
            + inspect.getsource(instance_cls.action_apply_opening_balance)
        )
        self.assertNotIn('UPDATE stock_quant', source)
        self.assertIn('inventory_quantity_auto_apply', source)

    def test_17_partial_failure_rolls_back_everything(self):
        """If computing the plan raises partway through (e.g. a duplicate
        mapping found on the second product), zero quants must change --
        the whole call is one transaction."""
        ok_product, _ = self._create_product('OB-ROLLBACK-OK')
        dup_product, _ = self._create_product('OB-ROLLBACK-DUP-A')
        self.env['amazon.product'].sudo().create({
            'name': 'Amazon OB-ROLLBACK-DUP-B', 'instance_id': self.instance.id,
            'sku': 'OB-ROLLBACK-DUP-B', 'fulfillment_channel': 'AFN',
            'odoo_product_id': dup_product.id,
        })
        run = self._run(
            self._summary('OB-ROLLBACK-OK', sellable=10),
            self._summary('OB-ROLLBACK-DUP-A', sellable=20),
            self._summary('OB-ROLLBACK-DUP-B', sellable=30),
        )
        with self.assertRaises(UserError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        self.assertEqual(
            self._qty(ok_product, self.instance.fba_sellable_location_id), 0.0,
        )

    def test_18_fba_location_outside_its_own_warehouse_is_rejected(self):
        """A pre-existing, even earlier guard (_check_fba_stock_configuration)
        already refuses to let fba_sellable_location_id be set outside the
        configured FBA warehouse at all -- this feature's own extra check in
        _opening_balance_locations is a harmless, never-reached second layer
        behind it, confirmed here by the write() itself failing first."""
        other_warehouse = self.env['stock.warehouse'].sudo().with_company(
            self.company).create({'name': 'Unrelated WH', 'code': 'UNRL', 'company_id': self.company.id})
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError) as ctx:
            self.instance.sudo().write({'fba_sellable_location_id': other_warehouse.lot_stock_id.id})
        self.assertIn('FBA warehouse', str(ctx.exception))

    def test_19_shopify_source_locations_never_include_fba_locations(self):
        """Structural proof that applying an FBA opening balance cannot
        publish incorrect Shopify availability: Shopify's own source-location
        set is independently configured and never overlaps the FBA buckets.
        Skips cleanly when sdlc_shopify_connector isn't installed alongside
        this module -- this suite does not depend on it."""
        if 'shopify.instance' not in self.env:
            self.skipTest('sdlc_shopify_connector is not installed in this database')
        shopify_instance = self.env['shopify.instance'].sudo().create({
            'name': 'OB Shopify Test', 'company_id': self.company.id,
            'shop_domain': 'ob-test.myshopify.com',
        })
        fba_ids = {
            self.instance.fba_sellable_location_id.id,
            self.instance.fba_reserved_location_id.id,
            self.instance.fba_unsellable_location_id.id,
        }
        self.assertFalse(fba_ids & set(shopify_instance.inventory_source_location_ids.ids))

    # ------------------------------------------------------------------
    # Section 6: one-time application protection
    # ------------------------------------------------------------------

    def test_20_second_apply_by_a_manager_is_rejected_even_with_force(self):
        product, run = self._snapshot()
        self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        with self.assertRaises(UserError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(
                run, force=True, reason='a manager trying to force it')
        self.assertEqual(self._qty(product, self.instance.fba_sellable_location_id), 50)

    def test_21_reapply_requires_technical_admin_and_a_reason(self):
        product, run = self._snapshot()
        self.instance.with_user(self.manager_user).action_apply_opening_balance(run)
        # An ordinary manager (not a technical admin) is rejected on access,
        # regardless of the reason given.
        with self.assertRaises(AccessError):
            self.instance.with_user(self.manager_user).action_apply_opening_balance(
                run, force=True, reason='a manager trying anyway')
        # A technical admin passes the access check but is still rejected
        # for a blank/whitespace-only reason.
        with self.assertRaises(UserError):
            self.instance.with_user(self.tech_admin_user).action_apply_opening_balance(
                run, force=True, reason='   ')
        result = self.instance.with_user(self.tech_admin_user).action_apply_opening_balance(
            run, force=True, reason='correcting a mapping error')
        self.assertEqual(result['adjustments'], 0)  # idempotent: same snapshot, nothing changes
        self.assertEqual(self._qty(product, self.instance.fba_sellable_location_id), 50)
        logs = self.env['amazon.opening.balance.log'].sudo().search(
            [('instance_id', '=', self.instance.id)], order='id')
        self.assertEqual(len(logs), 2)
        self.assertFalse(logs[0].forced)
        self.assertTrue(logs[1].forced)
        self.assertEqual(logs[1].reason, 'correcting a mapping error')
        # The reapplication APPENDED a new row; it did not modify the first
        # application's own record in any way.
        self.assertFalse(logs[0].reason)
        self.assertNotEqual(logs[0].id, logs[1].id)

    def test_22_concurrent_apply_is_serialized_not_double_applied(self):
        """A second caller attempting to apply while the first transaction
        is still pending the same row lock must see the already-applied
        state once it proceeds -- simulated here by applying twice in direct
        succession and confirming no duplicate adjustment/log occurs, since
        true concurrent transactions cannot be exercised in this test
        harness's single connection."""
        product, run = self._snapshot()
        instance = self.instance.with_user(self.manager_user)
        instance.action_apply_opening_balance(run)
        with self.assertRaises(UserError):
            instance.action_apply_opening_balance(run)
        self.assertEqual(
            self.env['amazon.opening.balance.log'].sudo().search_count(
                [('instance_id', '=', self.instance.id)]), 1,
        )

    def test_22b_the_lock_is_genuine_row_level_postgres_locking(self):
        """Odoo's TransactionCase deliberately forbids committing mid-test
        (every test runs inside an uncommitted savepoint, by design, so it
        can roll back cleanly) -- which also means no genuinely separate
        Postgres connection can ever observe this test's data at all, with
        or without a lock, savepoint or not. True cross-connection
        concurrency therefore cannot be exercised inside this harness
        without breaking the very isolation the harness exists to provide.

        What CAN be verified here: the exact SQL executed is a real
        `SELECT ... FOR UPDATE` against the instance's own primary key --
        standard, textbook Postgres row-level locking, the same mechanism
        (not a different, bespoke one) already trusted elsewhere in this
        codebase for the identical class of problem
        (amazon.settlement.report.action_create_accounting_entry). It is
        not an application-level read-then-write race."""
        import inspect
        source = inspect.getsource(type(self.instance).action_apply_opening_balance)
        self.assertIn('FOR UPDATE', source)
        self.assertIn('SELECT opening_balance_applied_at FROM amazon_instance WHERE id', source)
        _product, run = self._snapshot()
        instance = self.instance.with_user(self.manager_user)
        instance.action_apply_opening_balance(run)

    def test_22d_quant_row_lock_and_its_documented_limit_are_both_present(self):
        """PROD-014: real, genuine cross-process verification (two separate
        `odoo-bin shell` processes against a disposable, committing
        database, outside this harness entirely -- never inside
        TransactionCase, which cannot observe a second connection at all)
        found that Odoo opens every connection at REPEATABLE READ
        (odoo/sql_db.py sets ISOLATION_LEVEL_REPEATABLE_READ explicitly).
        Under that isolation level, a plain re-query within an ongoing
        transaction can NEVER observe a row committed by a different,
        concurrent transaction, no matter how many times it is repeated --
        the single-transaction recheck in test_22c is real protection for
        same-transaction staleness, but it CANNOT by itself protect against
        a genuinely independent concurrent writer.

        What actually closes that gap for the realistic case (a target
        quant that already exists) is the `SELECT ... FOR UPDATE` lock
        taken on the existing quant rows immediately before the recheck:
        Postgres always re-fetches a row's LATEST committed version when
        locking it, even under REPEATABLE READ (EvalPlanQual), so a
        competing writer either blocks until this transaction ends, or
        surfaces a genuine SerializationFailure if it already read a since-
        changed row. This was CONFIRMED with two real, independent
        `odoo-bin shell` processes: process D committed +15 units to a
        pre-existing quant while process C was deliberately slowed mid-
        apply; C's subsequent FOR UPDATE then failed with a genuine
        Postgres SerializationFailure, left zero partial stock adjustments
        and zero audit-log rows, and D's own +15 units were preserved
        untouched (35, not silently overwritten by C's stale target of 90).

        The one HONEST, DOCUMENTED remaining gap, also confirmed the same
        way: a product/location combination with NO pre-existing quant row
        has nothing to lock in advance, so a brand-new concurrent quant
        creation during an in-flight apply is not caught by this fix. Fully
        closing that would require an instance-wide advisory lock that
        every other FBA-stock-writing code path in this module (phase7,
        FBA sale-stock events, inbound receiving, removal orders, ...)
        would also need to acquire -- a broad, invasive change out of scope
        for a smallest-safe fix, and not implemented here. This test only
        confirms the source-level shape of what IS implemented; the actual
        real-connection proof (and its limit) cannot be re-run inside this
        harness for the same structural reason test_22b documents."""
        import inspect
        source = inspect.getsource(type(self.instance).action_apply_opening_balance)
        self.assertIn('FOR UPDATE', source)
        self.assertIn('stock_quant WHERE product_id', source)
        self.assertIn('lot_id IS NULL AND package_id IS NULL', source)

    def test_22c_a_stock_move_landing_between_the_plan_and_the_write_is_still_caught(self):
        """PROD-014: inventory_quantity_auto_apply writes an ABSOLUTE target,
        not a delta -- a stock move that lands in the gap between
        _opening_balance_plan()'s staleness check and the actual write loop
        would otherwise be silently erased with no trace, and nothing would
        ever detect it, because the plan already passed clean before the
        move happened. This is simulated here by patching _opening_balance_
        plan to report a clean (no-issues) plan computed from a moment
        BEFORE a stray move is inserted, proving the standalone re-check
        immediately before the write loop -- not the plan's own check --
        is what actually catches it."""
        from unittest import mock
        product, run = self._snapshot()
        instance = self.instance.with_user(self.manager_user)
        original_plan = type(self.instance)._opening_balance_plan

        import datetime

        def plan_then_race(self_, run_, include_customer_orders=False):
            rows, unmapped, issues = original_plan(self_, run_, include_customer_orders)
            # A completely independent stock event lands right after the
            # plan was computed as clean, but before the write loop runs.
            # The date is nudged forward explicitly to guarantee it reads
            # strictly after the run's snapshot regardless of same-second
            # wall-clock precision (a real, previously-seen collision risk
            # in this environment, not specific to this test).
            picking = test_case._put_stock(product, instance.fba_sellable_location_id, 999)
            new_date = (run_.completed_at or run_.run_date) + datetime.timedelta(seconds=5)
            picking.move_ids.sudo().write({'date': new_date})
            return rows, unmapped, issues

        test_case = self
        # A plain try/except, not self.assertRaises -- Odoo's TransactionCase
        # wraps assertRaises in its own savepoint that rolls back everything
        # written inside the block once it catches the expected exception,
        # which would also silently erase the mock's injected stray move
        # before this test ever gets to check it survived untouched.
        caught = None
        with mock.patch.object(
            type(self.instance), '_opening_balance_plan', plan_then_race,
        ):
            try:
                instance.action_apply_opening_balance(run)
            except UserError as exc:
                caught = exc
        self.assertIsNotNone(caught, 'action_apply_opening_balance should have raised UserError')
        self.assertIn('while this opening balance was being applied', str(caught))
        # Nothing was written by the (blocked) apply: the stray move's own
        # effect is untouched, and no log row or applied_at was recorded.
        self.assertEqual(self._qty(product, self.instance.fba_sellable_location_id), 999)
        self.assertFalse(self.instance.opening_balance_applied_at)
        self.assertEqual(
            self.env['amazon.opening.balance.log'].sudo().search_count(
                [('instance_id', '=', self.instance.id)]), 0,
        )

    def test_23b_preview_never_writes_stock_or_accounting_data(self):
        product, run = self._snapshot()
        before_quants = self.env['stock.quant'].sudo().search_count([])
        before_moves = self.env['stock.move'].sudo().search_count([])
        before_account_moves = self.env['account.move'].sudo().search_count([])
        wizard = self.env['amazon.opening.balance.wizard'].with_user(self.manager_user).create({
            'instance_id': self.instance.id, 'run_id': run.id,
        })
        _preview = wizard.preview  # force the compute
        self.instance.with_user(self.manager_user)._opening_balance_plan(run)
        self.assertEqual(self.env['stock.quant'].sudo().search_count([]), before_quants)
        self.assertEqual(self.env['stock.move'].sudo().search_count([]), before_moves)
        self.assertEqual(self.env['account.move'].sudo().search_count([]), before_account_moves)
        self.assertFalse(self.instance.opening_balance_applied_at)

    # ------------------------------------------------------------------
    # Section 7: preview completeness
    # ------------------------------------------------------------------

    def test_23_wizard_preview_lists_every_adjustment_not_just_the_first_40(self):
        for i in range(50):
            self._create_product('OB-MANY-%03d' % i)
        run = self._run(*[
            self._summary('OB-MANY-%03d' % i, sellable=i + 1)
            for i in range(50)
        ])
        wizard = self.env['amazon.opening.balance.wizard'].with_user(self.manager_user).create({
            'instance_id': self.instance.id, 'run_id': run.id,
        })
        for i in range(50):
            self.assertIn('OB-MANY-%03d' % i, wizard.preview)

    def test_24_preview_shows_cost_and_valuation_estimate_with_a_caveat(self):
        product, run = self._snapshot()
        product.with_company(self.company).standard_price = 12.5
        wizard = self.env['amazon.opening.balance.wizard'].with_user(self.manager_user).create({
            'instance_id': self.instance.id, 'run_id': run.id,
        })
        self.assertIn('cost', wizard.preview)
        self.assertIn('valuation', wizard.preview.lower())
        self.assertIn('ESTIMATE', wizard.preview)

    def test_25_preview_surfaces_blocking_issues_before_apply_is_attempted(self):
        product, _amazon_product = self._create_product('OB-DUP2-A')
        self.env['amazon.product'].sudo().create({
            'name': 'Amazon OB-DUP2-B', 'instance_id': self.instance.id, 'sku': 'OB-DUP2-B',
            'fulfillment_channel': 'AFN', 'odoo_product_id': product.id,
        })
        run = self._run(
            self._summary('OB-DUP2-A', sellable=10), self._summary('OB-DUP2-B', sellable=20),
        )
        wizard = self.env['amazon.opening.balance.wizard'].with_user(self.manager_user).create({
            'instance_id': self.instance.id, 'run_id': run.id,
        })
        self.assertIn('BLOCKING ISSUES', wizard.preview)


@tagged('post_install', '-at_install', 'amazon_opening_balance_valuation')
class TestOpeningBalanceValuation(TransactionCase):
    """PROD-013: verifies the REAL Odoo 19 inventory-valuation behavior
    behind an opening-balance adjustment -- not assumed, checked directly.

    Odoo 19 does not use the older `stock.valuation.layer` model at all
    (confirmed by source inspection: no such model exists in this install).
    The valuation ledger is `stock.move` itself (`value`, `remaining_value`,
    `account_move_id` fields); `product.value` is only a log of manual
    *corrections* to an existing value, not the primary ledger.
    """

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create(
            {'name': 'Opening Balance Valuation Co'})
        Warehouse = self.env['stock.warehouse'].sudo().with_company(self.company)
        source = Warehouse.create({'name': 'VAL Source', 'code': 'VALSRC', 'company_id': self.company.id})
        fba = Warehouse.create({'name': 'VAL FBA', 'code': 'VALFBA', 'company_id': self.company.id})
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Valuation Test Instance', 'company_id': self.company.id,
            'seller_id': 'VALSELLER', 'marketplace_id': 'A1F83G8C2ARO7P', 'region': 'eu',
            'refresh_token': 'val-refresh', 'client_id': 'val-client', 'client_secret': 'val-secret',
            'fba_warehouse_id': fba.id, 'fba_source_location_id': source.lot_stock_id.id,
            'order_import_acknowledge_full_history': True,
        })
        self.instance.action_create_fba_stock_structure()
        self.manager_user = self.env.ref('base.user_admin')

        # Odoo 19 does NOT wire any of this up by default on a fresh company
        # (confirmed by direct inspection: a brand-new res.company has empty
        # account_stock_journal_id/account_stock_valuation_id, and every
        # usage='inventory' virtual location has an empty valuation_account_id).
        # _should_create_account_move() in stock_account/models/stock_move.py
        # gates on location_dest_id.valuation_account_id (or location_id's) --
        # NOT on the product category's valuation settings alone -- so without
        # this explicit setup, NO account.move is ever created for an
        # inventory ADJUSTMENT regardless of cost method/valuation type. This
        # mirrors Odoo core's own test-only helper
        # (stock_account.tests.common._use_inventory_location_accounting),
        # which real production use relies on the Inventory Accounting
        # settings / CoA installation to do instead.
        self.stock_valuation_account = self.env['account.account'].sudo().create({
            'name': 'VAL Stock Valuation', 'code': 'VALSTOCK',
            'account_type': 'asset_current', 'company_ids': [(6, 0, [self.company.id])],
        })
        self.inventory_adjustment_account = self.env['account.account'].sudo().create({
            'name': 'VAL Inventory Adjustment', 'code': 'VALADJ',
            'account_type': 'asset_current', 'company_ids': [(6, 0, [self.company.id])],
        })
        self.stock_journal = self.env['account.journal'].sudo().create({
            'name': 'VAL Stock Journal', 'code': 'VALSJ', 'type': 'general',
            'company_id': self.company.id,
        })
        self.company.sudo().write({
            'account_stock_journal_id': self.stock_journal.id,
            'account_stock_valuation_id': self.stock_valuation_account.id,
        })
        inventory_locations = self.env['stock.location'].sudo().search([
            ('usage', '=', 'inventory'), ('company_id', '=', self.company.id),
        ])
        inventory_locations.sudo().valuation_account_id = self.inventory_adjustment_account.id

    def _product(self, sku, cost_method, valuation, cost=10.0):
        category = self.env['product.category'].sudo().create({'name': 'VAL-%s-%s' % (cost_method, valuation)})
        category.with_company(self.company).write({
            'property_cost_method': cost_method, 'property_valuation': valuation,
            'property_stock_journal': self.stock_journal.id,
            'property_stock_valuation_account_id': self.stock_valuation_account.id,
        })
        product = self.env['product.product'].sudo().with_company(self.company).create({
            'name': 'VAL %s' % sku, 'default_code': sku, 'type': 'consu', 'is_storable': True,
            'company_id': self.company.id, 'categ_id': category.id,
            'standard_price': cost,
        })
        self.env['amazon.product'].sudo().create({
            'name': 'Amazon %s' % sku, 'instance_id': self.instance.id, 'sku': sku,
            'fulfillment_channel': 'AFN', 'odoo_product_id': product.id,
        })
        return product

    def _apply(self, product, target, location=None):
        location = location or self.instance.fba_sellable_location_id
        Quant = self.env['stock.quant'].sudo().with_company(self.company).with_context(inventory_mode=True)
        return Quant.create({
            'product_id': product.id, 'location_id': location.id,
            'inventory_quantity_auto_apply': target,
        })

    def _moves_for(self, product, location):
        return self.env['stock.move'].sudo().search([
            ('product_id', '=', product.id),
            '|', ('location_id', '=', location.id), ('location_dest_id', '=', location.id),
        ], order='id desc')

    def test_01_standard_cost_real_time_creates_a_posted_valuation_entry(self):
        product = self._product('VAL-STD-RT', 'standard', 'real_time', cost=10.0)
        self._apply(product, 25)
        moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertTrue(moves)
        move = moves[0]
        self.assertAlmostEqual(move.value, 250.0, places=2)  # 25 units * standard cost 10
        self.assertTrue(move.account_move_id)
        self.assertEqual(move.account_move_id.state, 'posted')

    def test_02_standard_cost_periodic_creates_no_automatic_accounting_entry(self):
        product = self._product('VAL-STD-PER', 'standard', 'periodic', cost=10.0)
        self._apply(product, 25)
        moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertTrue(moves)
        move = moves[0]
        self.assertAlmostEqual(move.value, 250.0, places=2)
        self.assertFalse(move.account_move_id)  # periodic: valuation report only, no auto entry

    def test_03_avco_real_time_blends_cost_across_two_adjustments(self):
        product = self._product('VAL-AVCO', 'average', 'real_time', cost=10.0)
        self._apply(product, 10)  # first 10 units in at cost 10 -> value 100
        first_moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertAlmostEqual(first_moves[0].value, 100.0, places=2)
        product.sudo().standard_price = 20.0  # the "Amazon snapshot" implies a different unit cost
        self._apply(product, 20)  # raise to 20 total -> 10 more units in at the NEW cost
        second_moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertAlmostEqual(second_moves[0].value, 200.0, places=2)  # 10 new units * 20
        self.assertTrue(all(m.account_move_id and m.account_move_id.state == 'posted' for m in second_moves[:1]))

    def test_04_fifo_real_time_tracks_layers_and_posts_each_adjustment(self):
        product = self._product('VAL-FIFO', 'fifo', 'real_time', cost=10.0)
        self._apply(product, 10)
        product.sudo().standard_price = 15.0
        self._apply(product, 20)
        moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertEqual(len(moves), 2)
        for move in moves:
            self.assertTrue(move.account_move_id)
            self.assertEqual(move.account_move_id.state, 'posted')
        self.assertAlmostEqual(moves[0].value, 150.0, places=2)  # the second 10 units in at cost 15

    def test_05_zero_cost_product_values_at_zero_without_error(self):
        product = self._product('VAL-ZERO', 'standard', 'real_time', cost=0.0)
        self._apply(product, 25)  # must not raise
        moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertTrue(moves)
        self.assertAlmostEqual(moves[0].value, 0.0, places=2)

    def test_06_negative_adjustment_reduces_quantity_and_reverses_value(self):
        """Odoo 19's stock.move.value is always a non-negative MAGNITUDE --
        confirmed by source inspection of _get_account_move_line_vals(),
        which passes `value` unmodified as both the debit and credit amount
        (account.move.line.debit/credit can never be negative in Odoo).
        Direction (increase vs. decrease of the stock asset) is expressed by
        WHICH account is debited vs credited, and by is_in/is_out, never by
        the sign of `.value` itself. A test asserting `value < 0` for a
        reduction move would be asserting something Odoo's own accounting
        model structurally cannot produce."""
        product = self._product('VAL-DOWN', 'standard', 'real_time', cost=10.0)
        self._apply(product, 25)
        self._apply(product, 10)  # reduce from 25 to 10
        location = self.instance.fba_sellable_location_id
        self.assertEqual(
            sum(self.env['stock.quant'].sudo().search(
                [('product_id', '=', product.id), ('location_id', '=', location.id)]
            ).mapped('quantity')), 10,
        )
        moves = self._moves_for(product, location)
        self.assertEqual(len(moves), 2)
        reduction_move = moves[0]
        self.assertTrue(reduction_move.is_out)
        self.assertFalse(reduction_move.is_in)
        self.assertAlmostEqual(reduction_move.value, 150.0, places=2)  # 15 units * cost 10, magnitude only
        self.assertTrue(reduction_move.account_move_id)
        stock_valuation_lines = reduction_move.account_move_id.line_ids.filtered(
            lambda l: l.account_id == self.stock_valuation_account)
        self.assertTrue(stock_valuation_lines)
        # A reduction must CREDIT (decrease) the stock valuation asset account,
        # never debit it -- this is the real, verified direction signal.
        self.assertAlmostEqual(sum(stock_valuation_lines.mapped('credit')), 150.0, places=2)
        self.assertAlmostEqual(sum(stock_valuation_lines.mapped('debit')), 0.0, places=2)

    def test_07_reapplication_builds_on_existing_valuation_history_not_over_it(self):
        """A correction (go from 25 to 30, i.e. a further +5) must create
        its OWN additional move/value, never rewrite the first one."""
        product = self._product('VAL-REAPPLY', 'standard', 'real_time', cost=10.0)
        self._apply(product, 25)
        first_move_ids = self._moves_for(product, self.instance.fba_sellable_location_id).ids
        self._apply(product, 30)
        all_moves = self._moves_for(product, self.instance.fba_sellable_location_id)
        self.assertTrue(set(first_move_ids).issubset(set(all_moves.ids)))
        self.assertEqual(len(all_moves), 2)
        new_move = all_moves.filtered(lambda m: m.id not in first_move_ids)
        self.assertAlmostEqual(new_move.value, 50.0, places=2)  # the extra 5 units at cost 10
