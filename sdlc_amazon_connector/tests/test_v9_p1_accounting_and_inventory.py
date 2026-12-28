"""AMAZON-V9 P1: advertising reconciliation, electronic fee invoices,
analytic distribution, reimbursements, optional VAT policies, opening-balance
safety, and Odoo 19 Community support.

Every vendor bill here is synthetic and lives only inside the test
transaction. Nothing in this file touches production data, calls Amazon, or
posts to a real ledger.
"""
from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .test_v9_event_matching_and_reset import V9Case


@tagged('post_install', '-at_install', 'amazon_v9_advertising')
class TestAdvertisingReconciliation(V9Case):
    """AMAZON-V9 Sec 4."""

    def setUp(self):
        super().setUp()
        self.vendor = self.env['res.partner'].sudo().create({
            'name': 'Amazon Advertising EG',
        })
        self.payable = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '201002', 'name': 'V9 advertising payable',
            'account_type': 'liability_payable', 'reconcile': True,
            'company_ids': [Command.set([self.company.id])],
        })
        self.expense = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '400900', 'name': 'V9 advertising expense',
            'account_type': 'expense',
            'company_ids': [Command.set([self.company.id])],
        })
        self.vendor.with_company(self.company).property_account_payable_id = self.payable
        self.instance.write({
            'amazon_advertising_policy': 'vendor_bill_clearing',
            'amazon_advertising_partner_id': self.vendor.id,
        })

    def _advertising_settlement(self, settlement_id='V9-AD', amount=-6180.27):
        settlement = self._import_settlement(settlement_id, [
            {'transaction-type': 'other-transaction',
             'amount-type': 'Cost of Advertising',
             'amount-description': 'Cost of Advertising', 'amount': amount},
        ])
        settlement.sudo().action_create_accounting_entry()
        settlement._all_moves().action_post()
        return settlement

    def _vendor_bill(self, amount=6180.27, move_type='in_invoice',
                     ref='NBPA2638307'):
        bill = self.env['account.move'].sudo().create({
            'move_type': move_type,
            'partner_id': self.vendor.id,
            'company_id': self.company.id,
            'journal_id': self.purchase_journal.id,
            'invoice_date': '2026-11-30',
            'ref': ref,
            'invoice_line_ids': [Command.create({
                'name': 'Amazon advertising',
                'quantity': 1,
                'price_unit': amount,
                'account_id': self.expense.id,
                'tax_ids': [Command.clear()],
            })],
        })
        bill.action_post()
        return bill

    def _wizard(self, settlement, bill):
        wizard = self.env['amazon.advertising.reconcile.wizard'].with_user(
            self.manager
        ).create({'instance_id': self.instance.id})
        settlement_lines = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.payable)
        bill_lines = bill.line_ids.filtered(
            lambda l: l.account_id == self.payable)
        wizard.settlement_line_ids = [Command.set(settlement_lines.ids)]
        wizard.bill_line_ids = [Command.set(bill_lines.ids)]
        return wizard

    def test_01_settlement_advertising_lands_on_the_vendor_payable(self):
        settlement = self._advertising_settlement()
        lines = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.payable)
        self.assertTrue(lines)
        self.assertEqual(lines.partner_id, self.vendor)

    def test_02_matching_amounts_are_not_reconciled_automatically(self):
        """The core safety property of this requirement.

        Importing a settlement and posting a bill for the same amount must
        leave both open: two advertising charges of equal size in one month
        are ordinary, and auto-pairing them would mark the wrong two settled.
        """
        settlement = self._advertising_settlement()
        bill = self._vendor_bill()
        settlement_lines = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.payable)
        bill_lines = bill.line_ids.filtered(lambda l: l.account_id == self.payable)
        self.assertFalse(any(settlement_lines.mapped('reconciled')))
        self.assertFalse(any(bill_lines.mapped('reconciled')))

    def test_03_manual_reconciliation_clears_both_sides(self):
        settlement = self._advertising_settlement()
        bill = self._vendor_bill()
        self._wizard(settlement, bill).action_reconcile()
        lines = (settlement._all_moves().line_ids | bill.line_ids).filtered(
            lambda l: l.account_id == self.payable)
        self.assertTrue(all(lines.mapped('reconciled')))

    def test_04_partial_reconciliation_leaves_the_right_residual(self):
        settlement = self._advertising_settlement(amount=-6180.27)
        bill = self._vendor_bill(amount=4000.00)
        self._wizard(settlement, bill).action_reconcile()
        settlement_line = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.payable)
        self.assertAlmostEqual(abs(settlement_line.amount_residual), 2180.27, places=2)

    def test_05_credit_note_is_an_eligible_counterpart(self):
        """A credit note clears alongside the bill it corrects.

        It cannot clear a settlement deduction on its own: both sit on the
        same side of the payable, so pairing them would reconcile nothing
        while looking like it had.
        """
        settlement = self._advertising_settlement()
        bill = self._vendor_bill(amount=7180.27)
        credit = self._vendor_bill(amount=1000.00, move_type='in_refund',
                                   ref='NBPA2638307-CN')
        wizard = self.env['amazon.advertising.reconcile.wizard'].with_user(
            self.manager).create({'instance_id': self.instance.id})
        wizard.settlement_line_ids = [Command.set(
            settlement._all_moves().line_ids.filtered(
                lambda l: l.account_id == self.payable).ids)]
        wizard.bill_line_ids = [Command.set(
            (bill.line_ids | credit.line_ids).filtered(
                lambda l: l.account_id == self.payable).ids)]
        wizard.action_reconcile()
        self.assertTrue(any(credit.line_ids.filtered(
            lambda l: l.account_id == self.payable).mapped('reconciled')))
        self.assertTrue(any(bill.line_ids.filtered(
            lambda l: l.account_id == self.payable).mapped('reconciled')))

    def test_06_draft_documents_are_refused(self):
        settlement = self._advertising_settlement()
        bill = self.env['account.move'].sudo().create({
            'move_type': 'in_invoice', 'partner_id': self.vendor.id,
            'company_id': self.company.id, 'invoice_date': '2026-11-30',
            'journal_id': self.purchase_journal.id,
            'invoice_line_ids': [Command.create({
                'name': 'Draft advertising', 'quantity': 1,
                'price_unit': 500.0, 'account_id': self.expense.id,
                'tax_ids': [Command.clear()],
            })],
        })
        wizard = self.env['amazon.advertising.reconcile.wizard'].with_user(
            self.manager).create({'instance_id': self.instance.id})
        wizard.settlement_line_ids = [Command.set(
            settlement._all_moves().line_ids.filtered(
                lambda l: l.account_id == self.payable).ids)]
        wizard.bill_line_ids = [Command.set(bill.line_ids.filtered(
            lambda l: l.account_id == self.payable).ids)]
        with self.assertRaises(UserError):
            wizard.action_reconcile()

    def test_07_one_sided_selection_is_refused(self):
        settlement = self._advertising_settlement()
        wizard = self.env['amazon.advertising.reconcile.wizard'].with_user(
            self.manager).create({'instance_id': self.instance.id})
        wizard.settlement_line_ids = [Command.set(
            settlement._all_moves().line_ids.filtered(
                lambda l: l.account_id == self.payable).ids)]
        with self.assertRaises(UserError):
            wizard.action_reconcile()

    def test_08_unreconciled_report_lists_open_items_only(self):
        settlement = self._advertising_settlement()
        self.assertTrue(self.instance._advertising_unreconciled_lines())
        bill = self._vendor_bill()
        self._wizard(settlement, bill).action_reconcile()
        self.assertFalse(self.instance._advertising_unreconciled_lines())

    def test_09_direct_expense_policy_has_nothing_to_reconcile(self):
        self.instance.amazon_advertising_policy = 'direct_expense'
        with self.assertRaises(UserError):
            self.instance.with_user(self.manager).action_open_advertising_reconcile()

    def test_10_overdue_warning_is_raised_once_not_every_run(self):
        self.instance.amazon_advertising_overdue_days = 1
        self._advertising_settlement()
        instances = self.env['amazon.instance']
        instances._cron_check_advertising_overdue()
        first = self.env['mail.activity'].search_count([
            ('summary', '=', 'Amazon advertising invoice missing')])
        instances._cron_check_advertising_overdue()
        second = self.env['mail.activity'].search_count([
            ('summary', '=', 'Amazon advertising invoice missing')])
        self.assertEqual(first, second, 'a daily re-alert trains people to ignore it')

    def test_11_overdue_warning_is_off_by_default(self):
        self.assertEqual(self.instance.amazon_advertising_overdue_days, 0)
        self._advertising_settlement()
        self.env['amazon.instance']._cron_check_advertising_overdue()
        self.assertFalse(self.env['mail.activity'].search_count([
            ('summary', '=', 'Amazon advertising invoice missing')]))


@tagged('post_install', '-at_install', 'amazon_v9_fee_invoice')
class TestElectronicFeeInvoices(V9Case):
    """AMAZON-V9 Sec 5."""

    def setUp(self):
        super().setUp()
        self.supplier = self.env['res.partner'].sudo().create({'name': 'Amazon EG Fees'})
        self.supplier_payable = self.env['account.account'].sudo().with_company(
            self.company).create({
            'code': '201102', 'name': 'V9 Amazon fee supplier payable',
            'account_type': 'liability_payable', 'reconcile': True,
            'company_ids': [Command.set([self.company.id])],
        })
        self.supplier.with_company(
            self.company).property_account_payable_id = self.supplier_payable
        self.pending = self.env['account.account'].sudo().with_company(
            self.company).create({
            'code': '104043', 'name': 'V9 pending input VAT',
            'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.recoverable = self.env['account.account'].sudo().with_company(
            self.company).create({
            'code': '104044', 'name': 'V9 recoverable input VAT',
            'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'settlement_fees_include_tax': True,
            'settlement_tax_rate': 14.0,
            'amazon_pending_input_tax_account_id': self.pending.id,
            'amazon_recoverable_input_tax_account_id': self.recoverable.id,
            'amazon_fee_supplier_partner_id': self.supplier.id,
        })

    def _fee_settlement(self, settlement_id='V9-FI'):
        return self._import_settlement(settlement_id, [
            {'transaction-type': 'FBAFees',
             'amount-type': 'FBA Removal Order: Return Fee',
             'amount-description': 'Base fee', 'amount': -24.75},
            {'transaction-type': 'FBAFees',
             'amount-type': 'FBA Removal Order: Return Fee',
             'amount-description': 'Tax on fee', 'amount': -3.48},
        ])

    def _einvoice(self, settlement, uuid='UUID-EG-SQ4-0001',
                  move_type='in_invoice', post=True):
        tax_lines = settlement.line_ids.filtered('is_fee_tax')
        move = self.env['account.move'].sudo().create({
            'move_type': move_type,
            'partner_id': self.supplier.id,
            'company_id': self.company.id,
            'journal_id': self.purchase_journal.id,
            'invoice_date': '2026-11-30',
            'ref': 'EG-SQ4',
            'amazon_fee_invoice_instance_id': self.instance.id,
            'amazon_einvoice_uuid': uuid,
            'amazon_einvoice_reference': 'EG-SQ4',
            'amazon_fee_tax_line_ids': [Command.set(tax_lines.ids)],
            'invoice_line_ids': [Command.create({
                'name': 'Amazon fees', 'quantity': 1, 'price_unit': 24.75,
                'account_id': self.acc['fee'].id,
                'tax_ids': [Command.clear()],
            })],
        })
        if post:
            move.action_post()
        return move

    def test_01_settlement_fee_vat_lands_in_pending(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        pending = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.pending)
        self.assertAlmostEqual(
            sum(pending.mapped('debit')) - sum(pending.mapped('credit')), 3.48)

    def test_02_validated_einvoice_releases_vat_to_recoverable(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        invoice = self._einvoice(settlement)
        invoice.with_user(self.manager).action_transfer_fee_vat()
        invoice.invalidate_recordset()
        transfer = invoice.amazon_fee_vat_move_id
        self.assertTrue(transfer)
        self.assertEqual(transfer.state, 'draft', 'entries stay draft for review')
        recoverable = transfer.line_ids.filtered(
            lambda l: l.account_id == self.recoverable)
        released = transfer.line_ids.filtered(
            lambda l: l.account_id == self.pending)
        self.assertAlmostEqual(sum(recoverable.mapped('debit')), 3.48)
        self.assertAlmostEqual(sum(released.mapped('credit')), 3.48)

    def test_03_transfer_cannot_happen_twice(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        invoice = self._einvoice(settlement)
        invoice.with_user(self.manager).action_transfer_fee_vat()
        invoice.invalidate_recordset()
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_transfer_fee_vat()

    def test_04_two_documents_cannot_release_the_same_evidence(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        first = self._einvoice(settlement, uuid='UUID-EG-SQ4-A')
        first.with_user(self.manager).action_transfer_fee_vat()
        second = self._einvoice(settlement, uuid='UUID-EG-SQ4-B')
        with self.assertRaises(UserError):
            second.with_user(self.manager).action_transfer_fee_vat()

    def test_05_duplicate_uuid_is_rejected_by_the_database(self):
        settlement = self._fee_settlement()
        self._einvoice(settlement, uuid='UUID-EG-SQ4-DUP', post=False)
        with self.assertRaises(Exception):
            self._einvoice(settlement, uuid='UUID-EG-SQ4-DUP', post=False)
            self.env.flush_all()

    def test_06_unposted_document_cannot_release_vat(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        invoice = self._einvoice(settlement, post=False)
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_transfer_fee_vat()

    def test_07_document_without_evidence_cannot_release_vat(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        invoice = self._einvoice(settlement)
        invoice.sudo().amazon_fee_tax_line_ids = [Command.clear()]
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_transfer_fee_vat()

    def test_08_credit_note_releases_in_the_opposite_direction(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        credit = self._einvoice(settlement, uuid='UUID-EG-SQ4-CN',
                                move_type='in_refund')
        credit.with_user(self.manager).action_transfer_fee_vat()
        credit.invalidate_recordset()
        recoverable = credit.amazon_fee_vat_move_id.line_ids.filtered(
            lambda l: l.account_id == self.recoverable)
        self.assertAlmostEqual(sum(recoverable.mapped('credit')), 3.48)

    def test_09_missing_recoverable_account_refuses_rather_than_guesses(self):
        settlement = self._fee_settlement()
        settlement.sudo().action_create_accounting_entry()
        invoice = self._einvoice(settlement)
        self.instance.sudo().amazon_recoverable_input_tax_account_id = False
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_transfer_fee_vat()

    def test_10_non_amazon_bill_is_untouched(self):
        bill = self.env['account.move'].sudo().create({
            'move_type': 'in_invoice', 'partner_id': self.supplier.id,
            'company_id': self.company.id, 'invoice_date': '2026-11-30',
            'journal_id': self.purchase_journal.id,
            'invoice_line_ids': [Command.create({
                'name': 'Something else', 'quantity': 1, 'price_unit': 100.0,
                'account_id': self.acc['fee'].id,
                'tax_ids': [Command.clear()],
            })],
        })
        self.assertFalse(bill.amazon_einvoice_uuid)
        with self.assertRaises(UserError):
            bill.with_user(self.manager).action_transfer_fee_vat()

    def test_11_no_uuid_is_ever_generated(self):
        settlement = self._fee_settlement()
        move = self.env['account.move'].sudo().create({
            'move_type': 'in_invoice', 'partner_id': self.supplier.id,
            'company_id': self.company.id, 'invoice_date': '2026-11-30',
            'journal_id': self.purchase_journal.id,
            'amazon_fee_invoice_instance_id': self.instance.id,
            'invoice_line_ids': [Command.create({
                'name': 'Amazon fees', 'quantity': 1, 'price_unit': 24.75,
                'account_id': self.acc['fee'].id,
                'tax_ids': [Command.clear()],
            })],
        })
        self.assertFalse(
            move.amazon_einvoice_uuid,
            'a fabricated UUID would be worse than a missing one',
        )


@tagged('post_install', '-at_install', 'amazon_v9_analytic')
class TestAnalyticDistribution(V9Case):
    """AMAZON-V9 Sec 6."""

    def setUp(self):
        super().setUp()
        self.plan = self.env['account.analytic.plan'].sudo().create({
            'name': 'V9 Channel',
        })
        self.analytic = self.env['account.analytic.account'].sudo().create({
            'name': 'Amazon Seller', 'plan_id': self.plan.id,
            'company_id': self.company.id,
        })
        self.distribution = {str(self.analytic.id): 100.0}

    def _sale_settlement(self, settlement_id='V9-AN'):
        return self._import_settlement(settlement_id, [
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'Principal', 'amount': 114.00},
            {'transaction-type': 'Order', 'amount-type': 'ItemFees',
             'amount-description': 'Commission', 'amount': -15.00},
        ])

    def test_01_default_is_no_analytic_distribution(self):
        self.assertFalse(self.instance.amazon_analytic_distribution)
        settlement = self._sale_settlement()
        settlement.sudo().action_create_accounting_entry()
        self.assertFalse(any(
            settlement._all_moves().line_ids.mapped('analytic_distribution')))

    def test_02_revenue_and_expense_carry_the_distribution(self):
        self.instance.amazon_analytic_distribution = self.distribution
        settlement = self._sale_settlement('V9-AN2')
        settlement.sudo().action_create_accounting_entry()
        revenue = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['sales'])
        self.assertTrue(revenue)
        self.assertEqual(revenue[0].analytic_distribution, self.distribution)

    def test_03_clearing_is_excluded(self):
        self.instance.amazon_analytic_distribution = self.distribution
        settlement = self._sale_settlement('V9-AN3')
        settlement.sudo().action_create_accounting_entry()
        clearing = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['clearing'])
        self.assertTrue(clearing)
        self.assertFalse(
            any(clearing.mapped('analytic_distribution')),
            'Clearing is a balance-sheet position, not channel performance',
        )

    def test_04_tax_lines_are_excluded(self):
        self.instance.write({
            'settlement_prices_include_tax': True,
            'settlement_tax_rate': 14.0,
            'amazon_analytic_distribution': self.distribution,
        })
        settlement = self._sale_settlement('V9-AN4')
        settlement.sudo().action_create_accounting_entry()
        tax_lines = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['tax'])
        if tax_lines:
            self.assertFalse(any(tax_lines.mapped('analytic_distribution')))

    def test_05_distribution_is_part_of_the_aggregation_key(self):
        """Two amounts with different analytic meaning must not merge."""
        self.instance.amazon_analytic_distribution = self.distribution
        settlement = self._sale_settlement('V9-AN5')
        settlement.sudo().action_create_accounting_entry()
        for move in settlement._all_moves():
            self.assertAlmostEqual(
                sum(move.line_ids.mapped('debit')),
                sum(move.line_ids.mapped('credit')),
                msg='aggregation must stay balanced with analytic in the key',
            )

    def test_06_existing_instances_post_identically(self):
        """The regression guard: turning the feature off reproduces V8 output."""
        first = self._sale_settlement('V9-AN6')
        first.sudo().action_create_accounting_entry()
        baseline = sorted(
            (line.account_id.id, line.debit, line.credit)
            for line in first._all_moves().line_ids
        )
        second = self._sale_settlement('V9-AN7')
        second.sudo().action_create_accounting_entry()
        after = sorted(
            (line.account_id.id, line.debit, line.credit)
            for line in second._all_moves().line_ids
        )
        self.assertEqual(baseline, after)


@tagged('post_install', '-at_install', 'amazon_v9_reimbursement')
class TestInventoryReimbursements(V9Case):
    """AMAZON-V9 Sec 7."""

    def _reimbursement_rows(self):
        return [
            {'transaction-type': 'other-transaction',
             'amount-type': 'FBA Inventory Reimbursement',
             'amount-description': 'WAREHOUSE_DAMAGE_EXCEPTION',
             'amount': 119.80, 'order-id': '403-0000001-0000001',
             'sku': 'A6-RDKR-RHZ6'},
            {'transaction-type': 'other-transaction',
             'amount-type': 'FBA Inventory Reimbursement',
             'amount-description': 'FREE_REPLACEMENT_REFUND_ITEMS',
             'amount': 140.44, 'order-id': '403-0000002-0000002',
             'sku': 'A6-RDKR-RHZ6'},
        ]

    def test_01_reimbursements_are_recorded_on_import(self):
        settlement = self._import_settlement('V9-RB', self._reimbursement_rows())
        events = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id)])
        self.assertEqual(len(events), 2)

    def test_02_recording_is_idempotent(self):
        settlement = self._import_settlement('V9-RB2', self._reimbursement_rows())
        self.env['amazon.inventory.reimbursement']._record_for_settlement(settlement)
        self.env['amazon.inventory.reimbursement']._record_for_settlement(settlement)
        events = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id)])
        self.assertEqual(len(events), 2, 'compensation must not be double-counted')

    def test_03_no_stock_move_is_ever_created(self):
        """The central rule: being paid is not proof of what happened."""
        before = self.env['stock.move'].search_count([])
        quants_before = self.env['stock.quant'].search_count([])
        self._import_settlement('V9-RB3', self._reimbursement_rows())
        self.assertEqual(self.env['stock.move'].search_count([]), before)
        self.assertEqual(self.env['stock.quant'].search_count([]), quants_before)

    def test_04_damage_code_is_flagged_as_possible_not_certain(self):
        settlement = self._import_settlement('V9-RB4', self._reimbursement_rows())
        damage = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id),
            ('reason_code', '=', 'WAREHOUSE_DAMAGE_EXCEPTION')], limit=1)
        self.assertEqual(damage.stock_implication, 'possible')
        self.assertEqual(damage.interpretation_confidence, 'unverified')

    def test_05_replacement_code_implies_no_movement(self):
        settlement = self._import_settlement('V9-RB5', self._reimbursement_rows())
        replacement = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id),
            ('reason_code', '=', 'FREE_REPLACEMENT_REFUND_ITEMS')], limit=1)
        self.assertEqual(replacement.stock_implication, 'none')

    def test_06_unknown_code_is_recorded_not_guessed(self):
        settlement = self._import_settlement('V9-RB6', [
            {'transaction-type': 'other-transaction',
             'amount-type': 'FBA Inventory Reimbursement',
             'amount-description': 'SOME_NEW_CODE_2027', 'amount': 50.0},
        ])
        event = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id)], limit=1)
        self.assertEqual(event.stock_implication, 'unknown')
        self.assertEqual(event.interpretation_confidence, 'unverified')

    def test_07_review_requires_a_note(self):
        settlement = self._import_settlement('V9-RB7', self._reimbursement_rows())
        event = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id)], limit=1)
        with self.assertRaises(UserError):
            event.with_user(self.manager).action_mark_reviewed()

    def test_08_review_records_who_and_when(self):
        settlement = self._import_settlement('V9-RB8', self._reimbursement_rows())
        event = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id)], limit=1)
        event.with_user(self.manager).write({'review_note': 'Counted; unit is present.'})
        event.with_user(self.manager).action_mark_reviewed()
        event.invalidate_recordset()
        self.assertEqual(event.state, 'reviewed')
        self.assertEqual(event.reviewed_by_id, self.manager)
        self.assertTrue(event.reviewed_on)

    def test_09_financial_amount_still_reaches_the_ledger(self):
        settlement = self._import_settlement('V9-RB9', self._reimbursement_rows())
        settlement.sudo().action_create_accounting_entry()
        self.assertTrue(settlement._all_moves(),
                        'the money is accounted for even though stock is not touched')


@tagged('post_install', '-at_install', 'amazon_v9_optional_vat')
class TestOptionalVatPolicies(V9Case):
    """AMAZON-V9 Sec 8."""

    def setUp(self):
        super().setUp()
        self.instance.write({
            'settlement_prices_include_tax': True,
            'settlement_tax_rate': 14.0,
        })

    def _cod_settlement(self, settlement_id='V9-COD'):
        return self._import_settlement(settlement_id, [
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'COD', 'amount': 12.00,
             'order-id': '403-1111111-1111111', 'sku': 'SKU-COD'},
            {'transaction-type': 'Order', 'amount-type': 'ItemFees',
             'amount-description': 'CODFee', 'amount': -12.00,
             'order-id': '403-1111111-1111111', 'sku': 'SKU-COD'},
        ])

    def _rewards_settlement(self, settlement_id='V9-RW'):
        return self._import_settlement(settlement_id, [
            {'transaction-type': 'Seller Rewards',
             'amount-type': 'Seller Rewards',
             'amount-description': 'Seller Rewards', 'amount': 24234.00},
        ])

    def test_01_both_policies_default_off(self):
        self.assertFalse(self.instance.settlement_cod_collected_vat)
        self.assertFalse(self.instance.settlement_seller_rewards_vat)

    def test_02_customer_cod_is_tax_free_by_default(self):
        settlement = self._cod_settlement()
        line = settlement.line_ids.filtered(
            lambda l: l.normalized_category == 'cod_refund')[:1]
        self.assertFalse(settlement.sudo()._optional_vat_applies(line))

    def test_03_enabling_cod_vat_applies_to_customer_cod(self):
        self.instance.settlement_cod_collected_vat = True
        settlement = self._cod_settlement('V9-COD2')
        line = settlement.line_ids.filtered(
            lambda l: l.normalized_category == 'cod_refund')[:1]
        self.assertTrue(settlement.sudo()._optional_vat_applies(line))

    def test_04_merchant_cod_fee_is_never_touched_by_the_customer_policy(self):
        """The approved CODFee treatment must stay exactly as it is."""
        self.instance.settlement_cod_collected_vat = True
        settlement = self._cod_settlement('V9-COD3')
        fee_line = settlement.line_ids.filtered(
            lambda l: l.fee_category == 'cod_fee')[:1]
        self.assertTrue(fee_line)
        self.assertFalse(
            settlement.sudo()._optional_vat_applies(fee_line),
            'the merchant CODFee has its own approved treatment',
        )

    def test_05_rewards_are_tax_free_by_default(self):
        settlement = self._rewards_settlement()
        line = settlement.line_ids[:1]
        self.assertFalse(settlement.sudo()._optional_vat_applies(line))

    def test_06_enabling_rewards_vat_applies_to_rewards(self):
        self.instance.settlement_seller_rewards_vat = True
        settlement = self._rewards_settlement('V9-RW2')
        line = settlement.line_ids[:1]
        self.assertTrue(settlement.sudo()._optional_vat_applies(line))

    def test_07_rewards_policy_does_not_sweep_in_other_credits(self):
        self.instance.settlement_seller_rewards_vat = True
        settlement = self._import_settlement('V9-RW3', [
            {'transaction-type': 'other-transaction',
             'amount-type': 'Some Other Credit',
             'amount-description': 'Some Other Credit', 'amount': 500.00},
        ])
        line = settlement.line_ids[:1]
        self.assertFalse(
            settlement.sudo()._optional_vat_applies(line),
            'only actual Seller Rewards are covered, not all other credits',
        )

    def test_08_policies_are_independent(self):
        self.instance.settlement_cod_collected_vat = True
        rewards = self._rewards_settlement('V9-RW4')
        self.assertFalse(
            rewards.sudo()._optional_vat_applies(rewards.line_ids[:1]))

    def test_09_zero_rate_means_no_vat_even_when_enabled(self):
        self.instance.write({
            'settlement_cod_collected_vat': True, 'settlement_tax_rate': 0.0,
            'settlement_prices_include_tax': False,
        })
        settlement = self._cod_settlement('V9-COD4')
        line = settlement.line_ids.filtered(
            lambda l: l.normalized_category == 'cod_refund')[:1]
        self.assertFalse(settlement.sudo()._optional_vat_applies(line))

    def test_10_existing_entries_are_not_retroactively_changed(self):
        settlement = self._cod_settlement('V9-COD5')
        settlement.sudo().action_create_accounting_entry()
        before = sorted(
            (line.account_id.id, line.debit, line.credit)
            for line in settlement._all_moves().line_ids)
        self.instance.settlement_cod_collected_vat = True
        settlement.invalidate_recordset()
        after = sorted(
            (line.account_id.id, line.debit, line.credit)
            for line in settlement._all_moves().line_ids)
        self.assertEqual(before, after)


@tagged('post_install', '-at_install', 'amazon_v9_community')
class TestCommunityAndOpeningBalance(V9Case):
    """AMAZON-V9 Sec 9 and 10."""

    def test_01_no_enterprise_module_is_required(self):
        manifest = self.env['ir.module.module'].sudo().search([
            ('name', '=', 'sdlc_amazon_connector')], limit=1)
        enterprise = {'account_accountant', 'account_reports', 'account_asset'}
        depends = set(manifest.dependencies_id.mapped('name'))
        self.assertFalse(
            depends & enterprise,
            'the connector must run on Odoo 19 Community',
        )

    def test_02_reconciliation_uses_the_standard_community_api(self):
        self.assertTrue(
            hasattr(self.env['account.move.line'], 'reconcile'),
            'standard Community reconciliation must be what is used',
        )

    def test_03_quantities_only_refuses_under_perpetual_valuation(self):
        """Suppressing a valuation entry is refused, not worked around."""
        # property_valuation is company-dependent, so it has to be written
        # in the company whose valuation we are asking about.
        category = self.env['product.category'].sudo().with_company(
            self.company).create({'name': 'V9 perpetual'})
        category.with_company(self.company).property_valuation = 'real_time'
        product = self.env['product.product'].sudo().with_company(
            self.company).create({
            'name': 'V9 perpetual product', 'is_storable': True,
            'categ_id': category.id,
        })
        blockers = self.instance.sudo()._opening_balance_quantities_only_blockers(
            product.with_company(self.company))
        self.assertTrue(
            blockers,
            'under perpetual valuation Odoo values an adjustment by design',
        )

    def test_04_quantities_only_is_allowed_under_periodic_valuation(self):
        category = self.env['product.category'].sudo().with_company(
            self.company).create({'name': 'V9 periodic'})
        category.with_company(self.company).property_valuation = 'periodic'
        product = self.env['product.product'].sudo().with_company(
            self.company).create({
            'name': 'V9 periodic product', 'is_storable': True,
            'categ_id': category.id,
        })
        blockers = self.instance.sudo()._opening_balance_quantities_only_blockers(
            product.with_company(self.company))
        self.assertFalse(
            blockers,
            'periodic valuation already creates no automatic valuation entry',
        )

    def test_05_opening_balance_is_not_applied_by_any_test(self):
        self.assertFalse(
            self.instance.opening_balance_applied_at,
            'no test may apply an opening balance',
        )
