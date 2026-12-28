"""AMAZON-V6: regression coverage for the genuinely new functional scope
integrated from the V6 cumulative patch review -- fee VAT splitting (with
the is_fee_tax double-extraction guard), settlement-line reclassification,
monthly entry splitting with carry-forward, FBA return restocking, and
Inventory Ledger adjustment reason-code classification.

COD refund / CODFee / is_fee_tax classification itself is deliberately NOT
retested here -- that is already covered by test_patch_classification_fees_
reserved.py (AMAZON-DEV-001/AMAZON-DEV-001B, merged from the previously
verified 19.0.11.10.0 release). This file only covers what V6 adds ON TOP
of that, and is written to be consistent with -- not to override -- those
already-reviewed classification decisions (CODFee stays its own fee_category
'cod_fee', never folded into 'fba_fulfillment'; a "Tax on fee" row is never
rerouted to a new account).
"""
from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from .test_patch_classification_fees_reserved import SETTLEMENT_HEADER, TestShippingAndFeeAccounts


def _flat_file(settlement_id, rows):
    """Like test_patch_classification_fees_reserved._flat_file, but each row
    may carry an optional (posted-date, posted-date-time) pair -- needed to
    place transactions in different calendar months for the month-split
    tests."""
    total = round(sum(row[3] for row in rows), 2)
    lines = ['\t'.join(SETTLEMENT_HEADER)]
    head = dict.fromkeys(SETTLEMENT_HEADER, '')
    head.update({
        'settlement-id': settlement_id,
        'settlement-start-date': '2026-12-01T00:00:00+00:00',
        'settlement-end-date': '2027-01-04T23:59:59+00:00',
        'deposit-date': '2027-01-05T00:00:00+00:00',
        'total-amount': '%.2f' % total, 'currency': 'EGP',
    })
    lines.append('\t'.join(head[key] for key in SETTLEMENT_HEADER))
    for transaction, amount_type, description, amount, *when in rows:
        row = dict.fromkeys(SETTLEMENT_HEADER, '')
        row.update({
            'settlement-id': settlement_id, 'transaction-type': transaction,
            'amount-type': amount_type, 'amount-description': description,
            'amount': '%.2f' % amount, 'marketplace-name': 'Amazon.eg',
            'posted-date': '2026-08-02',
        })
        if when:
            row['posted-date'], row['posted-date-time'] = when
        lines.append('\t'.join(row[key] for key in SETTLEMENT_HEADER))
    return '\n'.join(lines) + '\n'


@tagged('post_install', '-at_install', 'amazon_v6_fee_vat')
class TestFeeVatSplit(TestShippingAndFeeAccounts):
    """AMAZON-V6: "Amazon Fees Include VAT" splits a VAT-inclusive fee amount
    into net expense + pending input VAT -- but never for a line whose own
    description already says "Tax on fee" (is_fee_tax), since that figure
    is Amazon's own explicit VAT already and splitting it again would
    double-extract VAT on the same fee (the exact risk AMAZON-DEV-001B's
    review flagged for the sales-side equivalent).
    """

    def setUp(self):
        super().setUp()
        self.acc['pendtax'] = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720040', 'name': 'Patch pending input vat', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'settlement_fees_include_tax': True, 'settlement_tax_rate': 14.0,
            'amazon_pending_input_tax_account_id': self.acc['pendtax'].id,
        })
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00),
            ('Order', 'ItemFees', 'Commission', -22.80),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -10.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]

    def test_01_commission_fee_is_split_net_and_vat(self):
        """Pending VAT now holds the commission's own split (2.80) plus the
        storage row's explicit "Tax on fee" amount (1.40). AMAZON-V6 kept the
        latter on the fee account; AMAZON-V8 §3 routes an explicit tax figure
        to the input-VAT account instead, since it IS input VAT. The split
        arithmetic this test exists to check is unchanged -- the commission
        still nets to 20.00 with 2.80 of VAT extracted."""
        _settlement, move = self._import_and_book('V6-FEEVAT-1')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720004'], -20.00)     # commission net of VAT
        self.assertAlmostEqual(totals['720040'], -(2.80 + 1.40))

    def test_02_explicit_tax_on_fee_row_is_never_split_again(self):
        """The storage base fee (fee_category='storage') is excluded from
        FEE_VAT_INCLUSIVE_CATEGORIES entirely, and the storage row's own
        explicit "Tax on fee" line (is_fee_tax=True) is an additional,
        independent exclusion -- neither is ever SPLIT into net + VAT.

        That no-double-extraction guarantee, which is what this test is for,
        is unchanged. What changed is only where the explicit tax amount
        comes to rest: AMAZON-V6 left it on the fee account beside its base
        fee, and AMAZON-V8 §3 sends it to the input-VAT account, because an
        explicit tax figure is input VAT rather than more fee expense. The
        full 1.40 still moves as one amount -- it is routed, never split."""
        _settlement, move = self._import_and_book('V6-FEEVAT-2')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720005'], -10.00)   # storage base fee, unsplit
        # Pending VAT holds commission's split (2.80) plus the storage
        # Tax-on-fee amount in full (1.40) -- 1.40 arriving whole is the
        # proof it was never split; a double extraction would show 1.40
        # PLUS a further ~0.17 taken out of it.
        self.assertAlmostEqual(totals['720040'], -(2.80 + 1.40))

    def test_03_flag_off_keeps_fees_gross(self):
        self.instance.settlement_fees_include_tax = False
        _settlement, move = self._import_and_book('V6-FEEVAT-3')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720004'], -22.80)
        self.assertNotIn('720040', totals)

    def test_04_pending_input_vat_account_required(self):
        """The instance-level constraint (amazon_instance.py's
        _check_settlement_accounting_company) is the real gate here -- it
        refuses to let the fee-VAT flag stay enabled with no Pending Input
        VAT Account configured, so the UserError inside
        _split_tax_inclusive_values for this same condition can never
        actually be reached through a normal write; this confirms the gate
        that matters fires first."""
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.instance.amazon_pending_input_tax_account_id = False

    def test_05_cod_fee_is_vat_inclusive_and_on_the_fba_fee_account(self):
        """CODFee still classifies as ('amazon_fee', 'cod_fee') (AMAZON-DEV-001,
        preserved from 19.0.11.10.0), but both things AMAZON-V6 deliberately
        left alone about it have since been decided and are now superseded.

        V6 kept it gross and on the generic fee account for one stated
        reason: "no accountant confirmation exists for its VAT treatment
        specifically". AMAZON-V8 §2 supplies exactly that confirmation --
        the merchant-billed COD fee is a VAT-inclusive fulfillment charge --
        so it is now split like any other inclusive fee and routed to the
        FBA fee account. This test is kept, with its assertions corrected,
        as the record of what V6 itself did and did not settle."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00),
            ('Order', 'ItemFees', 'CODFee', -5.70),
        ]
        _settlement, move = self._import_and_book('V6-FEEVAT-5')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720005'], -5.00)  # FBA fee account, net of VAT
        self.assertAlmostEqual(totals['720040'], -0.70)  # 5.70 x 14/114
        self.assertNotIn('720004', totals)               # generic fee account unused


@tagged('post_install', '-at_install', 'amazon_v6_reclassify')
class TestReclassifyLines(TestShippingAndFeeAccounts):

    def test_01_reclassifies_before_any_accounting_entry(self):
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _flat_file('V6-RECLASS-1', self.rows), {'reportId': 'R-V6-RECLASS-1'},
        )
        settlement = result['settlements']
        line = settlement.line_ids.filtered(lambda l: l.amount_description == 'Shipping')
        line.write({'normalized_category': 'sale'})
        changed = settlement.action_reclassify_lines()
        self.assertEqual(changed, 1)
        self.assertEqual(line.normalized_category, 'shipping')

    def test_02_blocked_once_an_accounting_entry_exists(self):
        settlement, _move = self._import_and_book('V6-RECLASS-2')
        with self.assertRaises(UserError):
            settlement.action_reclassify_lines()


@tagged('post_install', '-at_install', 'amazon_v6_month_split')
class TestMonthSplit(TestShippingAndFeeAccounts):

    def setUp(self):
        super().setUp()
        self.acc['carry'] = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720041', 'name': 'Patch carry', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        dec = ('2026-12-30', '2026-12-30T21:30:00+00:00')   # Cairo 30 Dec 23:30
        jan = ('2026-12-31', '2026-12-31T22:30:00+00:00')   # Cairo 1 Jan 00:30
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00, *dec),
            ('Order', 'ItemFees', 'Commission', -15.00, *dec),
            ('Order', 'ItemPrice', 'Principal', 57.00, *jan),
            ('Order', 'ItemFees', 'Commission', -7.50, *jan),
        ]

    def _import_and_book(self, settlement_id):
        # Overridden: this class's rows carry explicit dates, so it must use
        # this module's own _flat_file, not the inherited one.
        result = self.env['amazon.settlement.report'].sudo().with_company(
            self.company
        ).import_flat_file(
            self.instance, _flat_file(settlement_id, self.rows), {'reportId': 'R-' + settlement_id},
        )
        settlement = result['settlements']
        self.assertEqual(len(settlement), 1)
        self.assertEqual(settlement.reconciliation_state, 'matched')
        settlement.sudo().action_create_accounting_entry()
        return settlement, settlement.account_move_id

    def _enable(self):
        self.instance.write({
            'settlement_split_by_month': True,
            'amazon_month_carry_account_id': self.acc['carry'].id,
        })

    def test_01_flag_off_single_entry(self):
        settlement, _move = self._import_and_book('V6-MONTH-OFF')
        self.assertEqual(len(settlement._all_moves()), 1)

    def test_02_two_months_two_entries_balanced_and_carry_nets_zero(self):
        self._enable()
        settlement, primary = self._import_and_book('V6-MONTH-ON')
        moves = settlement._all_moves().sorted('date')
        self.assertEqual(len(moves), 2)
        self.assertEqual(str(moves[0].date), '2026-12-30')
        self.assertEqual(str(moves[1].date), '2027-01-01')
        self.assertEqual(primary, moves[1])
        vat = lambda m: sum(m.line_ids.filtered(
            lambda l: l.account_id == self.acc['tax']).mapped('credit'))
        self.assertAlmostEqual(vat(moves[0]), 14.00)
        self.assertAlmostEqual(vat(moves[1]), 7.00)
        clearing = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['clearing'])
        self.assertEqual(len(clearing), 1)
        self.assertAlmostEqual(clearing.debit - clearing.credit, settlement.reported_net_amount)
        carry = settlement._all_moves().line_ids.filtered(lambda l: l.account_id == self.acc['carry'])
        self.assertAlmostEqual(sum(carry.mapped('debit')) - sum(carry.mapped('credit')), 0.0)
        for move in moves:
            self.assertAlmostEqual(sum(move.line_ids.mapped('debit')), sum(move.line_ids.mapped('credit')))
        self.assertEqual(settlement.accounting_state, 'draft_entry')

    def test_03_needs_every_entry_posted(self):
        self._enable()
        settlement, _primary = self._import_and_book('V6-MONTH-POST')
        moves = settlement._all_moves().sorted('date')
        moves[0].action_post()
        self.assertFalse(settlement._moves_all_posted())
        moves[1].action_post()
        settlement.invalidate_recordset()
        self.assertTrue(settlement._moves_all_posted())
        self.assertEqual(settlement.accounting_state, 'posted')

    def test_04_carry_account_required_when_spanning_months(self):
        self.instance.write({'settlement_split_by_month': True})
        with self.assertRaises(UserError):
            self._import_and_book('V6-MONTH-NOCARRY')

    def test_05_single_month_dated_by_last_transaction(self):
        self._enable()
        self.rows = self.rows[:2]
        settlement, move = self._import_and_book('V6-MONTH-ONE')
        self.assertEqual(len(settlement._all_moves()), 1)
        self.assertEqual(str(move.date), '2026-12-30')

    def test_06_every_move_stamped_with_the_settlement(self):
        self._enable()
        settlement, _primary = self._import_and_book('V6-MONTH-STAMP')
        self.assertTrue(all(
            move.amazon_settlement_id == settlement for move in settlement._all_moves()
        ))


@tagged('post_install', '-at_install', 'amazon_v6_return_restock')
class TestReturnRestock(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create({'name': 'V6 Return Restock Co'})
        wh = self.env['stock.warehouse'].sudo().with_company(self.company)
        self.customer_wh = wh.create({'name': 'RR Customer WH', 'code': 'V6RRC', 'company_id': self.company.id})
        self.fba_wh = wh.create({'name': 'RR FBA WH', 'code': 'V6RRF', 'company_id': self.company.id})
        partner = self.env['res.partner'].sudo().create({'name': 'RR Partner', 'company_id': self.company.id})
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'RR Egypt', 'company_id': self.company.id, 'seller_id': 'V6-RR-SELLER',
            'marketplace_id': 'ARBP9OOSHTCHU', 'region': 'eu',
            'fba_warehouse_id': self.fba_wh.id,
            'fba_source_location_id': self.customer_wh.lot_stock_id.id,
            'fba_removal_return_partner_id': partner.id,
            'return_stock_policy': 'restock_after_audit',
        })
        self.instance.sudo().action_create_fba_stock_structure()
        self.product = self.env['product.product'].sudo().with_company(self.company).create({
            'name': 'RR SKU', 'default_code': 'V6-RR-SKU', 'is_storable': True,
            'company_id': self.company.id,
        })
        self.env['amazon.product'].sudo().create({
            'name': 'RR AP', 'instance_id': self.instance.id, 'sku': 'V6-RR-SKU', 'asin': 'B0VRR00001',
            'fulfillment_channel': 'AFN', 'odoo_product_id': self.product.id,
        })
        so = self.env['sale.order'].sudo().with_company(self.company).create({
            'partner_id': partner.id, 'company_id': self.company.id})
        self.env['sale.order.line'].sudo().create({
            'order_id': so.id, 'product_id': self.product.id, 'product_uom_qty': 5})
        order = self.env['amazon.sale.order'].sudo().create({
            'amazon_order_ref': 'V6-RR-ORDER', 'instance_id': self.instance.id,
            'sale_order_id': so.id, 'fulfillment_channel': 'AFN'})
        self.env['amazon.sale.order.line'].sudo().create({
            'order_id': order.id, 'amazon_order_item_id': 'V6-RR-ITEM',
            'amazon_product_id': self.env['amazon.product'].search([('sku', '=', 'V6-RR-SKU')]).id,
            'odoo_product_id': self.product.id, 'sku': 'V6-RR-SKU', 'asin': 'B0VRR00001', 'quantity': 5})
        self.report = self.env['amazon.return.report'].sudo().create({
            'instance_id': self.instance.id, 'state': 'downloaded', 'amazon_report_id': 'V6-RR-REP'})

    def _qty(self, location):
        return self.env['stock.quant'].sudo()._get_available_quantity(self.product, location)

    def _return(self, date, disposition='SELLABLE', lpn='L1'):
        event = self.env['amazon.return.report.line'].sudo().import_row(self.report, {
            'return-date': date, 'order-id': 'V6-RR-ORDER', 'sku': 'V6-RR-SKU', 'asin': 'B0VRR00001',
            'fnsku': 'F', 'product-name': 'RR', 'quantity': '1', 'fulfillment-center-id': 'CAI1',
            'detailed-disposition': disposition, 'reason': 'CUSTOMER_RETURN',
            'status': 'Unit returned to inventory', 'license-plate-number': lpn,
            'customer-comments': ''})
        event._classify_and_apply()
        return event

    def test_01_return_after_baseline_restocks_sellable_once(self):
        self.instance.fba_sale_stock_cutover_at = '2026-08-01 00:00:00'
        event = self._return('2026-08-08T10:00:00Z')
        self.assertEqual(event.stock_action_state, 'moved')
        self.assertEqual(self._qty(self.instance.fba_sellable_location_id), 1)
        event._classify_and_apply()  # re-processing must not move stock twice
        self.assertEqual(self._qty(self.instance.fba_sellable_location_id), 1)

    def test_02_unsellable_goes_to_unsellable_location(self):
        self.instance.fba_sale_stock_cutover_at = '2026-08-01 00:00:00'
        event = self._return('2026-08-08T10:00:00Z', 'CUSTOMER_DAMAGED', 'L2')
        self.assertEqual(event.stock_action_state, 'moved')
        self.assertEqual(self._qty(self.instance.fba_unsellable_location_id), 1)
        self.assertEqual(self._qty(self.instance.fba_sellable_location_id), 0)

    def test_03_return_older_than_last_audit_is_not_double_counted(self):
        self.instance.fba_sale_stock_cutover_at = '2026-08-01 00:00:00'
        self.instance.last_inventory_audit_at = '2026-08-09 00:00:00'
        event = self._return('2026-08-08T10:00:00Z', lpn='L3')
        self.assertEqual(event.stock_action_state, 'already_reflected')
        self.assertTrue(event.inventory_reflected)
        self.assertEqual(self._qty(self.instance.fba_sellable_location_id), 0)

    def test_04_default_policy_never_moves_stock(self):
        self.instance.return_stock_policy = 'audit_only'
        self.instance.fba_sale_stock_cutover_at = '2026-08-01 00:00:00'
        event = self._return('2026-08-08T10:00:00Z', lpn='L4')
        self.assertEqual(event.stock_action_state, 'audit_only')
        self.assertEqual(self._qty(self.instance.fba_sellable_location_id), 0)

    def test_05_unmapped_or_unknown_disposition_stays_manual_review(self):
        self.instance.fba_sale_stock_cutover_at = '2026-08-01 00:00:00'
        event = self._return('2026-08-08T10:00:00Z', 'WEIRD', 'L5')
        self.assertEqual(event.stock_action_state, 'manual_review')
        self.assertEqual(self._qty(self.instance.fba_sellable_location_id), 0)


@tagged('post_install', '-at_install', 'amazon_v6_adjustment_codes')
class TestAdjustmentReasonCodes(TransactionCase):

    def test_ledger_codes_are_classified(self):
        model = self.env['amazon.fba.inventory.adjustment']
        expected = {
            'M': 'lost', 'F': 'found', 'N': 'found', 'D': 'destroyed', 'E': 'damaged',
            '6': 'damaged', '7': 'damaged', 'H': 'damaged', 'K': 'damaged', 'U': 'damaged',
            'P': 'transfer', 'Q': 'transfer', 'O': 'correction', 'Z9': 'unknown',
        }
        for code, category in expected.items():
            self.assertEqual(model._category(code, -1), category, code)
        # Existing free-text description matching keeps working unchanged.
        self.assertEqual(model._category('Inventory Misplaced - lost', -1), 'lost')
