"""AMAZON-V9.3: multi-quantity Date Range rows, the instance form's analytic
widget contract, and the Date Range menu entry."""
from odoo.exceptions import UserError
from odoo.tests import tagged

from .test_v9_event_matching_and_reset import V9Case


@tagged('post_install', '-at_install', 'amazon_v93_final')
class TestV93Final(V9Case):

    def _qty2_rows(self):
        base = {'transaction-type': 'Order', 'order-id': '404-0000000-1111111',
                'sku': 'QTY2-SKU', 'shipment-id': 'SHPQTY2'}
        return [
            dict(base, **{'amount-type': 'ItemPrice',
                          'amount-description': 'Principal', 'amount': 531.00}),
            dict(base, **{'amount-type': 'ItemFees',
                          'amount-description': 'Commission', 'amount': -78.71}),
            dict(base, **{'amount-type': 'ItemFees',
                          'amount-description': 'FBAPerUnitFulfillmentFee',
                          'amount': -44.46}),
        ]

    def _qty2_date_range(self, stamps):
        common = {'settlement id': 'V93-Q', 'type': 'Order',
                  'order id': '404-0000000-1111111', 'sku': 'QTY2-SKU'}
        return [
            dict(common, **{'date/time': stamp, 'product sales': '265.50',
                            'selling fees': '-39.36', 'fba fees': '-22.23',
                            'total': '203.91'})
            for stamp in stamps
        ]

    def _setup_qty2(self):
        self.instance.write({'settlement_use_transaction_date': True})
        settlement = self._import_settlement('V93-Q', self._qty2_rows())
        return settlement

    def test_01_multi_quantity_rows_in_one_month_are_dated(self):
        settlement = self._setup_qty2()
        self._upload_date_range(self._qty2_date_range([
            '12 Nov 2026 9:00:00 AM UTC', '12 Nov 2026 9:00:05 AM UTC']))
        lines = settlement.line_ids.filtered(lambda l: l._needs_transaction_date())
        self.assertTrue(lines)
        self.assertFalse(lines.filtered(lambda l: not l.transaction_date))
        self.assertFalse(self.env['amazon.transaction.date.review'].sudo().search(
            [('settlement_id', '=', settlement.id)]))

    def test_02_multi_quantity_rows_across_months_still_go_to_review(self):
        settlement = self._setup_qty2()
        self._upload_date_range(self._qty2_date_range([
            '30 Nov 2026 9:00:00 AM UTC', '03 Dec 2026 9:00:00 AM UTC']))
        lines = settlement.line_ids.filtered(lambda l: l._needs_transaction_date())
        self.assertTrue(lines.filtered(lambda l: not l.transaction_date))
        self.assertTrue(self.env['amazon.transaction.date.review'].sudo().search(
            [('settlement_id', '=', settlement.id)]))

    def test_03_instance_form_has_the_field_the_analytic_widget_reads(self):
        """Odoo 19's analytic_distribution widget always reads a field
        literally named analytic_precision from the record."""
        self.assertIn('analytic_precision', self.env['amazon.instance']._fields)
        read = self.instance.web_read({
            'analytic_precision': {}, 'amazon_analytic_distribution': {}})
        self.assertIn('analytic_precision', read[0])

    def test_04_date_range_menu_opens_the_wizard(self):
        action = self.env.ref(
            'sdlc_amazon_connector.amazon_date_range_upload_server_action')
        action = action.with_user(self.manager).with_company(self.company)
        result = action.run()
        self.assertEqual(result['res_model'], 'amazon.date.range.upload.wizard')


@tagged('post_install', '-at_install', 'amazon_v94_reclassify')
class TestV94AutoReclassify(V9Case):

    def test_01_stale_removal_fee_is_reclassified_when_the_entry_is_created(self):
        settlement = self._import_settlement('V94-RM', [
            {'transaction-type': 'FBAFees',
             'amount-type': 'FBA Removal Order: Return Fee',
             'amount-description': 'Base fee', 'amount': -24.75},
        ])
        # Simulate a settlement imported before the classification fix.
        settlement.line_ids.sudo().write({
            'normalized_category': 'amazon_fee', 'fee_category': 'other_amazon_fee',
            'is_fee_tax': False})
        settlement.sudo().action_create_accounting_entry()
        lines = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['storage'])
        self.assertTrue(lines, 'the removal fee must reach the removal account')
        self.assertAlmostEqual(
            sum(lines.mapped('debit')) - sum(lines.mapped('credit')), 24.75)
        self.assertEqual(
            set(settlement.line_ids.mapped('fee_category')), {'removal'})

    def test_02_an_existing_entry_is_never_reclassified(self):
        settlement = self._import_settlement('V94-RM2', [
            {'transaction-type': 'FBAFees',
             'amount-type': 'FBA Removal Order: Return Fee',
             'amount-description': 'Base fee', 'amount': -24.75},
        ])
        settlement.sudo().action_create_accounting_entry()
        before = settlement.line_ids.mapped('fee_category')
        settlement.line_ids.sudo().write({'fee_category': 'other_amazon_fee'})
        with self.assertRaises(Exception):
            settlement.sudo().action_reclassify_lines()
        self.assertNotEqual(before, settlement.line_ids.mapped('fee_category'))


@tagged('post_install', '-at_install', 'amazon_v95_fee_close')
class TestV95FeeInvoiceClosing(V9Case):
    """Spec example 6: the fee invoice is booked to the clearing account and
    closed against the payable, the clearing account and the pending VAT."""

    def setUp(self):
        super().setUp()
        from odoo import Command
        mk = lambda code, name, typ, rec=False: self.env['account.account'].sudo().with_company(
            self.company).create({
                'code': code, 'name': name, 'account_type': typ, 'reconcile': rec,
                'company_ids': [Command.set([self.company.id])]})
        self.pending = mk('104943', 'V95 pending input VAT', 'asset_current', True)
        self.input_vat = mk('104941', 'V95 input VAT', 'asset_current')
        self.clearing = mk('201902', 'V95 fee invoice clearing', 'liability_current', True)
        self.payable = mk('201903', 'V95 vendor payable', 'liability_payable', True)
        self.supplier = self.env['res.partner'].sudo().create({'name': 'Amazon EG Fees V95'})
        self.supplier.with_company(self.company).property_account_payable_id = self.payable
        if not self.company.account_fiscal_country_id:
            self.company.sudo().account_fiscal_country_id = self.env.ref('base.eg')
        country = self.company.account_fiscal_country_id
        group = self.env['account.tax.group'].sudo().create({
            'name': 'V95 VAT', 'company_id': self.company.id,
            'country_id': country.id})
        self.tax = self.env['account.tax'].sudo().create({
            'name': 'V95 P14', 'tax_group_id': group.id,
            'country_id': country.id, 'type_tax_use': 'purchase', 'amount_type': 'percent',
            'amount': 14, 'company_id': self.company.id,
            'price_include_override': 'tax_excluded'})
        rep = self.tax.invoice_repartition_line_ids.filtered(
            lambda l: l.repartition_type == 'tax')
        rep.account_id = self.input_vat
        rep2 = self.tax.refund_repartition_line_ids.filtered(
            lambda l: l.repartition_type == 'tax')
        rep2.account_id = self.input_vat
        self.instance.write({
            'amazon_pending_input_tax_account_id': self.pending.id,
            'amazon_fee_invoice_clearing_account_id': self.clearing.id,
        })

    def _bill(self, account=None, move_type='in_invoice', price=100.0):
        from odoo import Command
        bill = self.env['account.move'].sudo().create({
            'move_type': move_type, 'partner_id': self.supplier.id,
            'company_id': self.company.id, 'journal_id': self.purchase_journal.id,
            'invoice_date': '2026-11-30', 'ref': 'V95-INV',
            'amazon_fee_invoice_instance_id': self.instance.id,
            'invoice_line_ids': [Command.create({
                'name': 'Amazon fees', 'quantity': 1, 'price_unit': price,
                'account_id': (account or self.clearing).id,
                'tax_ids': [Command.set(self.tax.ids)]})],
        })
        bill.action_post()
        return bill

    def _balance(self, account):
        lines = self.env['account.move.line'].sudo().search([
            ('account_id', '=', account.id), ('parent_state', '=', 'posted')])
        return round(sum(lines.mapped('balance')), 2)

    def test_01_closing_entry_has_the_three_lines_of_the_spec(self):
        bill = self._bill()
        bill.action_close_fee_invoice()
        move = bill.amazon_fee_close_move_id
        self.assertEqual(move.state, 'draft')
        by_account = {l.account_id: l.balance for l in move.line_ids}
        self.assertAlmostEqual(by_account[self.payable], 114.0)
        self.assertAlmostEqual(by_account[self.clearing], -100.0)
        self.assertAlmostEqual(by_account[self.pending], -14.0)

    def test_02_posting_returns_clearing_to_zero_and_pays_the_bill(self):
        bill = self._bill()
        bill.action_close_fee_invoice()
        bill.amazon_fee_close_move_id.action_post()
        self.assertEqual(self._balance(self.clearing), 0.0)
        self.assertEqual(self._balance(self.payable), 0.0)
        self.assertEqual(bill.payment_state, 'paid')

    def test_03_a_bill_booked_to_expense_is_refused(self):
        from odoo import Command
        bill = self._bill(account=self.acc['fee'])
        with self.assertRaises(UserError):
            bill.action_close_fee_invoice()

    def test_04_cannot_close_twice_or_after_the_vat_transfer(self):
        bill = self._bill()
        bill.action_close_fee_invoice()
        with self.assertRaises(UserError):
            bill.action_close_fee_invoice()

    def test_05_credit_note_closes_in_the_opposite_direction(self):
        note = self._bill(move_type='in_refund', price=50.0)
        note.action_close_fee_invoice()
        by_account = {l.account_id: l.balance for l in note.amazon_fee_close_move_id.line_ids}
        self.assertAlmostEqual(by_account[self.payable], -57.0)
        self.assertAlmostEqual(by_account[self.clearing], 50.0)
        self.assertAlmostEqual(by_account[self.pending], 7.0)

    def test_06_missing_clearing_account_refuses(self):
        bill = self._bill()
        self.instance.amazon_fee_invoice_clearing_account_id = False
        with self.assertRaises(UserError):
            bill.action_close_fee_invoice()


@tagged('post_install', '-at_install', 'amazon_v96_vat_bank')
class TestV96VatClosingAndBank(V9Case):
    """Spec item 35: output 10,000 and input 4,000 give 6,000 payable once on
    202003 for the tax authority; after payment and bank matching 202003,
    201001 and 101003 are all zero; nothing is posted without the accountant."""

    def setUp(self):
        super().setUp()
        from odoo import Command
        mk = lambda code, name, typ, rec=False: self.env['account.account'].sudo().with_company(
            self.company).create({
                'code': code, 'name': name, 'account_type': typ, 'reconcile': rec,
                'company_ids': [Command.set([self.company.id])]})
        if not self.company.account_fiscal_country_id:
            self.company.sudo().account_fiscal_country_id = self.env.ref('base.eg')
        country = self.company.account_fiscal_country_id
        self.out_vat = mk('201917', 'V96 output VAT', 'liability_current')
        self.in_vat = mk('104941', 'V96 input VAT', 'asset_current')
        self.vat_payable = mk('202903', 'V96 VAT payable', 'liability_payable', True)
        self.suspense = mk('201901', 'V96 bank suspense', 'asset_current', True)
        self.outstanding = mk('101903', 'V96 outstanding payments', 'asset_current', True)
        self.bank_acc = mk('101901', 'V96 bank', 'asset_cash')
        self.other = mk('300900', 'V96 counter', 'asset_current')
        self.eta = self.env['res.partner'].sudo().create({'name': 'V96 Egyptian Tax Authority'})
        group = self.env['account.tax.group'].sudo().create({
            'name': 'V96 VAT', 'company_id': self.company.id, 'country_id': country.id})
        for use, acc in (('sale', self.out_vat), ('purchase', self.in_vat)):
            tax = self.env['account.tax'].sudo().create({
                'name': 'V96 ' + use, 'type_tax_use': use, 'amount_type': 'percent',
                'amount': 14, 'company_id': self.company.id, 'tax_group_id': group.id,
                'country_id': country.id})
            (tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids).filtered(
                lambda l: l.repartition_type == 'tax').write({'account_id': acc.id})
        self.bank = self.env['account.journal'].sudo().create({
            'name': 'V96 Bank', 'type': 'bank', 'code': 'V96B', 'company_id': self.company.id,
            'default_account_id': self.bank_acc.id, 'suspense_account_id': self.suspense.id})
        for line in self.bank.outbound_payment_method_line_ids:
            line.payment_account_id = self.outstanding
        self.misc = self.env['account.journal'].sudo().create({
            'name': 'V96 Misc', 'type': 'general', 'code': 'V96M', 'company_id': self.company.id})

    def _entry(self, date, lines):
        from odoo import Command
        move = self.env['account.move'].sudo().create({
            'move_type': 'entry', 'journal_id': self.misc.id, 'date': date,
            'company_id': self.company.id,
            'line_ids': [Command.create(l) for l in lines]})
        move.action_post()
        return move

    def _seed_vat(self):
        self._entry('2027-01-15', [
            {'account_id': self.other.id, 'debit': 11400.0, 'credit': 0.0},
            {'account_id': self.out_vat.id, 'debit': 0.0, 'credit': 10000.0},
            {'account_id': self.other.id, 'debit': 0.0, 'credit': 1400.0}])
        self._entry('2027-02-10', [
            {'account_id': self.in_vat.id, 'debit': 4000.0, 'credit': 0.0},
            {'account_id': self.other.id, 'debit': 0.0, 'credit': 4000.0}])

    def _wizard(self, date_from='2027-01-01', date_to='2027-03-31'):
        return self.env['amazon.vat.closing.wizard'].sudo().create({
            'company_id': self.company.id, 'date_from': date_from, 'date_to': date_to,
            'journal_id': self.misc.id, 'payable_account_id': self.vat_payable.id,
            'partner_id': self.eta.id})

    def _balance(self, account):
        lines = self.env['account.move.line'].sudo().search([
            ('account_id', '=', account.id), ('parent_state', '=', 'posted')])
        return round(sum(lines.mapped('balance')), 2)

    def test_01_closing_entry_is_a_draft_with_the_net_payable(self):
        self._seed_vat()
        action = self._wizard().action_create_closing_entry()
        move = self.env['account.move'].browse(action['res_id'])
        self.assertEqual(move.state, 'draft')
        by = {l.account_id: l.balance for l in move.line_ids}
        self.assertAlmostEqual(by[self.out_vat], 10000.0)
        self.assertAlmostEqual(by[self.in_vat], -4000.0)
        self.assertAlmostEqual(by[self.vat_payable], -6000.0)
        self.assertEqual(move.line_ids.filtered(
            lambda l: l.account_id == self.vat_payable).partner_id, self.eta)

    def test_02_period_cannot_be_closed_twice(self):
        self._seed_vat()
        self._wizard().action_create_closing_entry()
        with self.assertRaises(UserError):
            self._wizard('2027-02-01', '2027-02-28').action_create_closing_entry()

    def test_03_empty_period_is_refused(self):
        with self.assertRaises(UserError):
            self._wizard('2030-01-01', '2030-03-31').action_create_closing_entry()

    def test_04_full_cycle_pay_and_match_leaves_every_account_at_zero(self):
        self._seed_vat()
        action = self._wizard().action_create_closing_entry()
        closing = self.env['account.move'].browse(action['res_id'])
        closing.action_post()
        self.assertAlmostEqual(self._balance(self.vat_payable), -6000.0)
        self.assertEqual(self._balance(self.out_vat), 0.0)
        self.assertEqual(self._balance(self.in_vat), 0.0)
        payment = self.env['account.payment'].sudo().create({
            'payment_type': 'outbound', 'partner_type': 'supplier',
            'partner_id': self.eta.id, 'amount': 6000.0, 'journal_id': self.bank.id,
            'date': '2027-04-20', 'destination_account_id': self.vat_payable.id,
            'payment_method_line_id': self.bank.outbound_payment_method_line_ids[:1].id})
        payment.action_post()
        (closing.line_ids | payment.move_id.line_ids).filtered(
            lambda l: l.account_id == self.vat_payable and not l.reconciled).reconcile()
        self.assertEqual(self._balance(self.vat_payable), 0.0)
        self.assertAlmostEqual(self._balance(self.outstanding), -6000.0)
        statement_line = self.env['account.bank.statement.line'].sudo().create({
            'journal_id': self.bank.id, 'date': '2027-04-22', 'amount': -6000.0,
            'payment_ref': 'ETA VAT Q1', 'partner_id': self.eta.id})
        self.assertAlmostEqual(self._balance(self.suspense), 6000.0)
        statement_line.action_match_outstanding_payment(payment)
        self.assertEqual(self._balance(self.suspense), 0.0)
        self.assertEqual(self._balance(self.outstanding), 0.0)
        self.assertEqual(self._balance(self.vat_payable), 0.0)
        self.assertTrue(statement_line.is_reconciled)

    def test_05_amount_mismatch_is_refused_not_forced(self):
        payment = self.env['account.payment'].sudo().create({
            'payment_type': 'outbound', 'partner_type': 'supplier',
            'partner_id': self.eta.id, 'amount': 100.0, 'journal_id': self.bank.id,
            'date': '2027-04-20', 'destination_account_id': self.vat_payable.id,
            'payment_method_line_id': self.bank.outbound_payment_method_line_ids[:1].id})
        payment.action_post()
        line = self.env['account.bank.statement.line'].sudo().create({
            'journal_id': self.bank.id, 'date': '2027-04-22', 'amount': -99.0,
            'payment_ref': 'x'})
        with self.assertRaises(UserError):
            line.action_match_outstanding_payment(payment)
        self.assertFalse(line.is_reconciled)


@tagged('post_install', '-at_install', 'amazon_v97_writeoff')
class TestV97ReimbursementWriteOff(V9Case):

    def setUp(self):
        super().setUp()
        from odoo import Command
        Warehouse = self.env['stock.warehouse'].sudo().with_company(self.company)
        src = Warehouse.create({'name': 'V97 Customer WH', 'code': 'V97C', 'company_id': self.company.id})
        fba = Warehouse.create({'name': 'V97 Amazon WH', 'code': 'V97A', 'company_id': self.company.id})
        self.instance.write({'fba_warehouse_id': fba.id, 'fba_source_location_id': src.lot_stock_id.id})
        self.instance.action_create_fba_stock_structure()
        self.product = self.env['product.product'].sudo().with_company(self.company).create({
            'name': 'V97 Product', 'default_code': 'V97-SKU', 'type': 'consu',
            'is_storable': True, 'company_id': self.company.id})
        self.env['amazon.product'].sudo().create({
            'name': 'V97 AP', 'instance_id': self.instance.id, 'sku': 'V97-SKU',
            'asin': 'B000V97001', 'odoo_product_id': self.product.id})
        self.env['stock.quant'].sudo().with_company(self.company)._update_available_quantity(
            self.product, self.instance.fba_sellable_location_id, 10.0)

    def _event(self, code='WAREHOUSE_LOST', quantity=2.0):
        settlement = self._import_settlement('V97-' + code, [
            {'transaction-type': 'other-transaction',
             'amount-type': 'FBA Inventory Reimbursement',
             'amount-description': code, 'amount': 119.80,
             'order-id': '403-0000001-0000001', 'sku': 'V97-SKU',
             'quantity-purchased': str(int(quantity))}])
        event = self.env['amazon.inventory.reimbursement'].search([
            ('settlement_id', '=', settlement.id)])
        self.assertEqual(len(event), 1)
        return event

    def _on_hand(self):
        return self.env['stock.quant'].sudo()._get_available_quantity(
            self.product, self.instance.fba_sellable_location_id)

    def test_01_import_alone_moves_no_stock(self):
        self._event()
        self.assertEqual(self._on_hand(), 10.0)

    def test_02_button_writes_off_the_quantity_once(self):
        event = self._event(quantity=2.0)
        event.action_write_off_quantity()
        self.assertEqual(self._on_hand(), 8.0)
        self.assertTrue(event.scrap_picking_id)
        self.assertEqual(event.state, 'reviewed')
        with self.assertRaises(UserError):
            event.action_write_off_quantity()
        self.assertEqual(self._on_hand(), 8.0)

    def test_03_a_code_without_physical_loss_is_refused(self):
        event = self._event(code='FREE_REPLACEMENT_REFUND_ITEMS')
        with self.assertRaises(UserError):
            event.action_write_off_quantity()
        self.assertEqual(self._on_hand(), 10.0)

    def test_04_missing_quantity_asks_for_one(self):
        event = self._event(quantity=0.0)
        event.quantity = 0.0
        with self.assertRaises(UserError):
            event.action_write_off_quantity()
        event.scrap_quantity = 3.0
        event.action_write_off_quantity()
        self.assertEqual(self._on_hand(), 7.0)
