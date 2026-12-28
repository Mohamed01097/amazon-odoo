"""AMAZON-V8: monthly Amazon Clearing allocation, group-level VAT rounding,
journal-item aggregation, and the advertising vendor-bill clearing policy.

Scope note. These are the four changes that alter the SHAPE of a settlement's
accounting entry, so they are tested together against entries built end to
end from a flat file rather than by calling the helpers directly -- the
failure modes that matter here (an entry that does not balance, a Clearing
total that no longer equals the payout, VAT counted twice) only appear once
the whole entry exists.

What is deliberately NOT asserted here: the specific October/November/
December Clearing figures from the acceptance dataset. Those depend on real
Date Range Reports assigning real transaction dates, which are not available
in this environment; asserting invented figures would prove nothing about
production. What IS asserted is every invariant those figures must satisfy --
one Clearing line per month, months carrying their own balance, the total
equalling the payout exactly -- so the mechanism is verified even though the
dataset is not.
"""
from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .test_patch_classification_fees_reserved import TestShippingAndFeeAccounts
from .test_v6_patch_integration import _flat_file


class V8EntryCase(TestShippingAndFeeAccounts):
    """Shared fixture: an instance wired for VAT-inclusive prices, with the
    extra accounts the V8 paths resolve, and a flat-file importer that keeps
    each row's explicit posted date (needed to place rows in months)."""

    def setUp(self):
        super().setUp()
        self.acc['carry'] = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '720041', 'name': 'V8 carry', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.acc['pending_vat'] = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '720043', 'name': 'V8 pending input VAT',
            'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'settlement_prices_include_tax': True,
            'settlement_tax_rate': 14.0,
            'amazon_advertising_account_id': self.acc['advertising'].id,
            'amazon_storage_fee_account_id': self.acc['storage'].id,
            'amazon_referral_fee_account_id': self.acc['referral'].id,
            'amazon_pending_input_tax_account_id': self.acc['pending_vat'].id,
        })

    def _book(self, settlement_id, rows):
        result = self.env['amazon.settlement.report'].sudo().with_company(
            self.company
        ).import_flat_file(
            self.instance, _flat_file(settlement_id, rows),
            {'reportId': 'R-' + settlement_id},
        )
        settlement = result['settlements']
        self.assertEqual(len(settlement), 1)
        settlement.sudo().action_create_accounting_entry()
        return settlement

    def _lines_on(self, settlement, account):
        return settlement._all_moves().line_ids.filtered(
            lambda line: line.account_id == account
        )

    def _balance_on(self, settlement, account):
        lines = self._lines_on(settlement, account)
        return sum(lines.mapped('debit')) - sum(lines.mapped('credit'))


@tagged('post_install', '-at_install', 'amazon_v8_monthly_clearing')
class TestMonthlyClearing(V8EntryCase):
    """AMAZON-V8 §5. Each monthly entry carries its own Amazon Clearing line,
    so the Clearing account reflects the month the money was earned instead
    of deferring the whole settlement to the month it closed in."""

    def setUp(self):
        super().setUp()
        dec = ('2026-12-30', '2026-12-30T21:30:00+00:00')   # Cairo 30 Dec 23:30
        jan = ('2026-12-31', '2026-12-31T22:30:00+00:00')   # Cairo 1 Jan 00:30
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00, *dec),
            ('Order', 'ItemFees', 'Commission', -15.00, *dec),
            ('Order', 'ItemPrice', 'Principal', 57.00, *jan),
            ('Order', 'ItemFees', 'Commission', -7.50, *jan),
        ]

    def _enable_monthly(self):
        # The carry account is set here because the instance itself refuses
        # "Account by Amazon Transaction Date" without one -- a pre-Cut-Off
        # transaction always needs the opening-closing entry it balances.
        # Under monthly Clearing it is used ONLY for that, which is what
        # test_04 and test_05 assert.
        self.instance.write({
            'settlement_split_by_month': True,
            'settlement_use_transaction_date': True,
            'amazon_month_carry_account_id': self.acc['carry'].id,
        })

    def test_01_every_month_gets_its_own_clearing_line(self):
        self._enable_monthly()
        settlement = self._book('V8-MC-01', self.rows)
        moves = settlement._all_moves().sorted('date')
        self.assertEqual(len(moves), 2)
        for move in moves:
            clearing = move.line_ids.filtered(
                lambda line: line.account_id == self.acc['clearing'])
            self.assertEqual(
                len(clearing), 1,
                'each monthly entry must carry exactly one Clearing line',
            )

    def test_02_each_clearing_line_carries_only_its_own_month(self):
        self._enable_monthly()
        settlement = self._book('V8-MC-02', self.rows)
        moves = settlement._all_moves().sorted('date')
        by_month = {}
        for move in moves:
            clearing = move.line_ids.filtered(
                lambda line: line.account_id == self.acc['clearing'])
            by_month[str(move.date)] = clearing.debit - clearing.credit
        # December's own net is 114.00 - 15.00; January's is 57.00 - 7.50.
        self.assertAlmostEqual(by_month['2026-12-30'], 99.00)
        self.assertAlmostEqual(by_month['2027-01-01'], 49.50)

    def test_03_clearing_total_still_equals_the_payout(self):
        self._enable_monthly()
        settlement = self._book('V8-MC-03', self.rows)
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['clearing']),
            settlement.reported_net_amount,
            msg='splitting Clearing by month must not change what the payout '
                'reconciles against',
        )

    def test_04_no_carry_lines_remain_under_the_monthly_policy(self):
        self._enable_monthly()
        settlement = self._book('V8-MC-04', self.rows)
        self.assertFalse(
            self._lines_on(settlement, self.acc['carry']),
            'the Month Carry deferral is what monthly Clearing replaces',
        )

    def test_05_a_multi_month_settlement_books_without_carrying_anything(self):
        # Previously a multi-month settlement balanced its earlier months
        # against the carry account. Under monthly Clearing each month
        # balances against its own Clearing line, so an ordinary multi-month
        # settlement books two entries and never touches carry at all --
        # the account now exists purely for the pre-Cut-Off case.
        self._enable_monthly()
        self.assertTrue(self.instance.amazon_month_carry_account_id)
        settlement = self._book('V8-MC-05', self.rows)
        self.assertEqual(len(settlement._all_moves()), 2)
        self.assertFalse(self._lines_on(settlement, self.acc['carry']))

    def test_06_every_monthly_entry_balances_on_its_own(self):
        self._enable_monthly()
        settlement = self._book('V8-MC-06', self.rows)
        for move in settlement._all_moves():
            self.assertAlmostEqual(
                sum(move.line_ids.mapped('debit')),
                sum(move.line_ids.mapped('credit')),
            )

    def test_07_previous_policy_is_untouched_without_transaction_dating(self):
        # "Split Entries by Month" alone is the pre-V8 policy: one Clearing
        # line in the final month, earlier months carried. Settlements booked
        # under it must keep behaving exactly as they did.
        self.instance.write({
            'settlement_split_by_month': True,
            'amazon_month_carry_account_id': self.acc['carry'].id,
        })
        settlement = self._book('V8-MC-07', self.rows)
        clearing = self._lines_on(settlement, self.acc['clearing'])
        self.assertEqual(len(clearing), 1)
        self.assertAlmostEqual(
            clearing.debit - clearing.credit, settlement.reported_net_amount)
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['carry']), 0.0)

    def test_08_clearing_residual_covers_every_month(self):
        """What a payout sees as still open must be the whole settlement.

        The entries are posted and the Clearing account made reconcilable
        first, because an open residual only exists under those conditions --
        Odoo reports zero residual on a draft line regardless of its amount,
        so asserting this on a draft entry would pass or fail for reasons
        having nothing to do with the monthly allocation.
        """
        self.acc['clearing'].reconcile = True
        self._enable_monthly()
        settlement = self._book('V8-MC-08', self.rows)
        lines = settlement._settlement_clearing_lines()
        self.assertEqual(len(lines), 2)
        settlement._all_moves().action_post()
        settlement.invalidate_recordset()
        self.assertAlmostEqual(
            settlement._settlement_clearing_residual(),
            abs(settlement.reported_net_amount),
            msg='a payout must see the whole settlement as open, not just its '
                'final month',
        )

    def test_09_pre_cutoff_entry_is_flagged_and_kept_out_of_payout_evidence(self):
        # A row dated before the Cut-Off is already in the opening balance.
        # Its closing entry must still exist, still use the carry account,
        # and must never be offered to the payout as Clearing to settle.
        self._enable_monthly()
        self.instance.write({
            'amazon_month_carry_account_id': self.acc['carry'].id,
        })
        rows = self.rows + [
            ('Order', 'ItemPrice', 'Principal', 22.80,
             '2026-07-15', '2026-07-15T09:00:00+00:00'),
        ]
        settlement = self._book('V8-MC-09', rows)
        opening = settlement._all_moves().filtered('amazon_opening_closing')
        self.assertEqual(len(opening), 1)
        self.assertEqual(
            str(opening.date), '2026-07-31',
            'the closing entry is dated one day before the Cut-Off',
        )
        self.assertTrue(opening.line_ids.filtered(
            lambda line: line.account_id == self.acc['carry']))
        self.assertNotIn(
            opening, settlement._settlement_clearing_lines().move_id,
            'the opening-balance correction is not payout evidence',
        )

    def test_09b_pre_cutoff_portion_keeps_the_clearing_total_whole(self):
        """The shortfall this guards against is specific and was real.

        With a pre-Cut-Off portion, the monthly Clearing lines must still add
        up to the payout before the opening entry removes that portion again.
        An earlier version of this allocation left each month carrying only
        its own balance, so the opening entry's subtraction had nothing to
        subtract from and the settlement's Clearing came out short by exactly
        the pre-Cut-Off amount.
        """
        self._enable_monthly()
        self.instance.write({
            'amazon_month_carry_account_id': self.acc['carry'].id,
        })
        rows = self.rows + [
            ('Order', 'ItemPrice', 'Principal', 22.80,
             '2026-07-15', '2026-07-15T09:00:00+00:00'),
        ]
        settlement = self._book('V8-MC-09B', rows)
        payout_lines = settlement._settlement_clearing_lines()
        self.assertAlmostEqual(
            sum(payout_lines.mapped('debit')) - sum(payout_lines.mapped('credit')),
            settlement.reported_net_amount,
            msg='Clearing offered to the payout must equal the payout',
        )
        # The carry account still nets to zero across the whole settlement:
        # what the earliest month parks there, the opening entry releases.
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['carry']), 0.0)
        for move in settlement._all_moves():
            self.assertAlmostEqual(
                sum(move.line_ids.mapped('debit')),
                sum(move.line_ids.mapped('credit')),
            )

    def test_10_monthly_posting_readiness_still_needs_every_entry(self):
        self._enable_monthly()
        settlement = self._book('V8-MC-10', self.rows)
        moves = settlement._all_moves().sorted('date')
        moves[0].action_post()
        self.assertFalse(settlement._moves_all_posted())
        moves[1].action_post()
        settlement.invalidate_recordset()
        self.assertTrue(settlement._moves_all_posted())


@tagged('post_install', '-at_install', 'amazon_v8_group_vat')
class TestGroupVatRounding(V8EntryCase):
    """AMAZON-V8 §6. VAT is Tax = ROUND(Gross x 14 / 114) applied once to a
    whole group's gross -- same settlement, same accounting month, same
    account -- with Net taken as Gross - Tax."""

    def test_01_vat_is_rounded_once_on_the_group_not_per_line(self):
        # Three 1.00 rows. Per line the VAT would round to 0.12 each (0.36
        # total); on the group's 3.00 gross it is 0.37. The difference is
        # the whole point of the change, so it is asserted directly.
        rows = [('Order', 'ItemPrice', 'Principal', 1.00) for _i in range(3)]
        settlement = self._book('V8-VAT-01', rows)
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['tax']), -0.37)
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['sales']), -2.63)

    def test_02_net_plus_vat_equals_gross_exactly(self):
        rows = [('Order', 'ItemPrice', 'Principal', 1.00) for _i in range(3)]
        settlement = self._book('V8-VAT-02', rows)
        net = self._balance_on(settlement, self.acc['sales'])
        vat = self._balance_on(settlement, self.acc['tax'])
        self.assertAlmostEqual(
            net + vat, -3.00,
            msg='deriving Net by subtraction is what prevents a rounding '
                'residual from unbalancing the entry',
        )

    def test_03_an_explicit_tax_row_is_never_grouped_with_inclusive_amounts(self):
        # An Amazon-reported Tax row is already VAT; it must land on the tax
        # account as reported and must not be treated as a gross to split.
        rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemPrice', 'Tax', 14.00),
        ]
        settlement = self._book('V8-VAT-03', rows)
        # The explicit tax row suppresses the split for its own order, so the
        # principal stays gross -- the conservative direction, unchanged by V8.
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['sales']), -100.00)
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['tax']), -14.00)

    def test_04_a_refund_group_yields_vat_of_the_same_sign(self):
        rows = [('Refund', 'ItemPrice', 'Principal', -1.00) for _i in range(3)]
        settlement = self._book('V8-VAT-04', rows)
        self.assertAlmostEqual(self._balance_on(settlement, self.acc['tax']), 0.37)
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['refund'])
            + self._balance_on(settlement, self.acc['tax']),
            3.00,
        )


@tagged('post_install', '-at_install', 'amazon_v8_aggregation')
class TestJournalAggregation(V8EntryCase):
    """AMAZON-V8 §8. Compatible journal items are combined, so an entry is a
    couple of dozen lines rather than one per settlement row -- without
    changing any account's total."""

    def _many_rows(self):
        rows = []
        for index in range(40):
            rows.append(('Order', 'ItemPrice', 'Principal', 114.00 + index))
            rows.append(('Order', 'ItemFees', 'Commission', -(15.00 + index)))
            rows.append(('Order', 'ItemPrice', 'Shipping', 20.00))
        return rows

    def test_01_a_large_settlement_stays_well_under_thirty_items(self):
        settlement = self._book('V8-AGG-01', self._many_rows())
        move = settlement.account_move_id
        self.assertEqual(len(settlement.line_ids), 120)
        self.assertLess(
            len(move.line_ids), 30,
            'aggregation is what makes the entry readable; 120 settlement '
            'rows must not become 120+ journal items',
        )

    def test_02_account_totals_are_identical_to_the_unaggregated_sum(self):
        rows = self._many_rows()
        settlement = self._book('V8-AGG-02', rows)
        # Principal + Shipping are VAT-inclusive revenue; Commission is a fee.
        gross_principal = sum(row[3] for row in rows if row[2] == 'Principal')
        gross_shipping = sum(row[3] for row in rows if row[2] == 'Shipping')
        gross_fees = sum(row[3] for row in rows if row[2] == 'Commission')
        rate = 14.0 / 114.0
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['sales']),
            -(gross_principal - round(gross_principal * rate, 2)), places=2)
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['shipping']),
            -(gross_shipping - round(gross_shipping * rate, 2)), places=2)
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['referral']), -gross_fees, places=2)

    def test_03_the_aggregated_entry_still_balances(self):
        settlement = self._book('V8-AGG-03', self._many_rows())
        for move in settlement._all_moves():
            self.assertAlmostEqual(
                sum(move.line_ids.mapped('debit')),
                sum(move.line_ids.mapped('credit')),
            )

    def test_04_clearing_still_equals_the_payout_after_aggregation(self):
        settlement = self._book('V8-AGG-04', self._many_rows())
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['clearing']),
            settlement.reported_net_amount, places=2)

    def test_05_aggregated_items_name_their_source(self):
        settlement = self._book('V8-AGG-05', self._many_rows())
        fee_line = self._lines_on(settlement, self.acc['referral'])
        self.assertEqual(len(fee_line), 1)
        self.assertIn('line(s)', fee_line.name)
        self.assertIn(settlement.settlement_id, fee_line.name)

    def test_06_the_settlement_rows_themselves_are_untouched(self):
        settlement = self._book('V8-AGG-06', self._many_rows())
        self.assertEqual(
            len(settlement.line_ids), 120,
            'aggregation happens in the journal, never by collapsing the '
            'settlement lines that are the audit trail',
        )


@tagged('post_install', '-at_install', 'amazon_v8_advertising_policy')
class TestAdvertisingVendorBillClearing(V8EntryCase):
    """AMAZON-V8 §4. Where an Amazon advertising vendor bill already books
    the expense and its VAT, the settlement deduction clears that bill
    instead of booking the expense a second time."""

    def setUp(self):
        super().setUp()
        self.payable = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '201002', 'name': 'V8 advertising payable',
            'account_type': 'liability_payable', 'reconcile': True,
            'company_ids': [Command.set([self.company.id])],
        })
        self.vendor = self.env['res.partner'].sudo().create({
            'name': 'Amazon Advertising V8',
        })
        self.vendor.with_company(self.company).property_account_payable_id = self.payable
        self.ad_rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00),
            ('ServiceFee', 'TransactionTotalAmount', 'Cost of Advertising', -85.00),
        ]

    def test_01_direct_expense_is_the_default_and_books_the_expense(self):
        self.assertEqual(self.instance.amazon_advertising_policy, 'direct_expense')
        settlement = self._book('V8-ADV-01', self.ad_rows)
        self.assertAlmostEqual(
            self._balance_on(settlement, self.acc['advertising']), 85.00)
        self.assertFalse(self._lines_on(settlement, self.payable))

    def test_02_vendor_bill_clearing_routes_to_the_vendor_payable(self):
        self.instance.write({
            'amazon_advertising_policy': 'vendor_bill_clearing',
            'amazon_advertising_partner_id': self.vendor.id,
        })
        settlement = self._book('V8-ADV-02', self.ad_rows)
        self.assertAlmostEqual(self._balance_on(settlement, self.payable), 85.00)
        self.assertFalse(
            self._lines_on(settlement, self.acc['advertising']),
            'the vendor bill already booked this expense',
        )

    def test_03_the_payable_line_carries_the_vendor(self):
        self.instance.write({
            'amazon_advertising_policy': 'vendor_bill_clearing',
            'amazon_advertising_partner_id': self.vendor.id,
        })
        settlement = self._book('V8-ADV-03', self.ad_rows)
        line = self._lines_on(settlement, self.payable)
        self.assertEqual(line.partner_id, self.vendor)

    def test_04_no_vat_is_extracted_from_the_cleared_advertising_amount(self):
        # The bill already recognised the VAT; splitting here would claim it
        # twice. Advertising is excluded from inclusive fee VAT, so the full
        # 85.00 must reach the payable.
        self.instance.write({
            'amazon_advertising_policy': 'vendor_bill_clearing',
            'amazon_advertising_partner_id': self.vendor.id,
            'settlement_fees_include_tax': True,
        })
        settlement = self._book('V8-ADV-04', self.ad_rows)
        self.assertAlmostEqual(self._balance_on(settlement, self.payable), 85.00)

    def test_05_missing_vendor_blocks_the_entry(self):
        self.instance.write({'amazon_advertising_policy': 'vendor_bill_clearing'})
        with self.assertRaises(UserError):
            self._book('V8-ADV-05', self.ad_rows)

    def test_06_vendor_without_a_payable_blocks_the_entry(self):
        other = self.env['res.partner'].sudo().create({'name': 'No payable V8'})
        other.with_company(self.company).property_account_payable_id = False
        self.instance.write({
            'amazon_advertising_policy': 'vendor_bill_clearing',
            'amazon_advertising_partner_id': other.id,
        })
        with self.assertRaises(UserError):
            self._book('V8-ADV-06', self.ad_rows)

    def test_07_the_settlement_line_reconciles_against_a_vendor_bill(self):
        """The point of the policy: the deduction and the bill must meet on
        the same payable and reconcile with standard Odoo reconciliation.

        The bill here is synthetic and local to this test database -- no
        vendor bill is created in production by this change.
        """
        self.instance.write({
            'amazon_advertising_policy': 'vendor_bill_clearing',
            'amazon_advertising_partner_id': self.vendor.id,
        })
        expense = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720042', 'name': 'V8 ad expense', 'account_type': 'expense',
            'company_ids': [Command.set([self.company.id])],
        })
        purchase_journal = self.env['account.journal'].sudo().with_company(
            self.company
        ).create({
            'name': 'V8 Purchases', 'code': 'V8PUR', 'type': 'purchase',
            'company_id': self.company.id,
        })
        bill = self.env['account.move'].sudo().with_company(self.company).create({
            'move_type': 'in_invoice',
            'partner_id': self.vendor.id,
            'journal_id': purchase_journal.id,
            'invoice_date': fields.Date.from_string('2026-08-02'),
            'invoice_line_ids': [Command.create({
                'name': 'Advertising August',
                'quantity': 1.0,
                'price_unit': 85.00,
                'account_id': expense.id,
                'tax_ids': [Command.clear()],
            })],
        })
        bill.action_post()
        settlement = self._book('V8-ADV-07', self.ad_rows)
        settlement_line = self._lines_on(settlement, self.payable)
        bill_line = bill.line_ids.filtered(
            lambda line: line.account_id == self.payable)
        self.assertEqual(len(settlement_line), 1)
        self.assertEqual(len(bill_line), 1)
        settlement.account_move_id.action_post()
        (settlement_line | bill_line).reconcile()
        self.assertTrue(bill_line.reconciled)
        self.assertAlmostEqual(bill_line.amount_residual, 0.0)
