from odoo import Command, fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

SETTLEMENT_HEADER = [
    'settlement-id', 'settlement-start-date', 'settlement-end-date', 'deposit-date',
    'total-amount', 'currency', 'transaction-type', 'order-id', 'merchant-order-id',
    'adjustment-id', 'shipment-id', 'marketplace-name', 'amount-type',
    'amount-description', 'amount', 'fulfillment-id', 'posted-date',
    'posted-date-time', 'order-item-code', 'merchant-order-item-id',
    'merchant-adjustment-item-id', 'sku', 'quantity-purchased', 'promotion-id',
]


def _flat_file(settlement_id, rows):
    """Build a V2 flat file: header row carries settlement totals, then data rows."""
    total = round(sum(row[3] for row in rows), 2)
    lines = ['\t'.join(SETTLEMENT_HEADER)]
    head = dict.fromkeys(SETTLEMENT_HEADER, '')
    head.update({
        'settlement-id': settlement_id,
        'settlement-start-date': '2026-08-01T00:00:00+00:00',
        'settlement-end-date': '2026-08-04T23:59:59+00:00',
        'deposit-date': '2026-08-05T00:00:00+00:00',
        'total-amount': '%.2f' % total, 'currency': 'EGP',
    })
    lines.append('\t'.join(head[key] for key in SETTLEMENT_HEADER))
    for transaction, amount_type, description, amount in rows:
        row = dict.fromkeys(SETTLEMENT_HEADER, '')
        row.update({
            'settlement-id': settlement_id, 'transaction-type': transaction,
            'amount-type': amount_type, 'amount-description': description,
            'amount': '%.2f' % amount, 'marketplace-name': 'Amazon.eg',
            'posted-date': '2026-08-02',
        })
        lines.append('\t'.join(row[key] for key in SETTLEMENT_HEADER))
    return '\n'.join(lines) + '\n'


@tagged('post_install', '-at_install', 'amazon_patch_fees')
class TestShippingAndFeeAccounts(TransactionCase):

    def setUp(self):
        super().setUp()
        currency = self.env['res.currency'].sudo().with_context(active_test=False).search(
            [('name', '=', 'EGP')], limit=1)
        currency.active = True
        self.company = self.env['res.company'].sudo().create({
            'name': 'Amazon Patch Test Company', 'currency_id': currency.id,
        })
        specs = {
            'clearing': ('720001', 'asset_current'), 'sales': ('720002', 'income'),
            'refund': ('720003', 'income'), 'fee': ('720004', 'expense'),
            'fba_fee': ('720005', 'expense'), 'reimbursement': ('720006', 'income_other'),
            'promotion': ('720007', 'income'), 'adjustment': ('720008', 'expense'),
            'shipping': ('720009', 'income'), 'tax': ('720010', 'liability_current'),
            'other_credit': ('720011', 'income_other'), 'other_debit': ('720012', 'expense'),
            'suspense': ('720013', 'asset_current'),
            'referral': ('720021', 'expense'), 'storage': ('720022', 'expense'),
            'advertising': ('720023', 'expense'),
            'refund_admin': ('720024', 'expense'), 'shipping_service': ('720025', 'expense'),
        }
        self.acc = {
            key: self.env['account.account'].sudo().with_company(self.company).create({
                'code': code, 'name': 'Patch %s' % key, 'account_type': kind,
                'company_ids': [Command.set([self.company.id])],
            }) for key, (code, kind) in specs.items()
        }
        self.journal = self.env['account.journal'].sudo().with_company(self.company).create({
            'name': 'Amazon Settlements', 'code': 'AMZP', 'type': 'general',
            'company_id': self.company.id,
        })
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Patch Test EG', 'company_id': self.company.id,
            'seller_id': 'PATCH-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU', 'region': 'eu',
            'settlement_accounting_cutoff_date': fields.Date.from_string('2026-08-01'),
            'settlement_journal_id': self.journal.id,
            'amazon_clearing_account_id': self.acc['clearing'].id,
            'amazon_sales_account_id': self.acc['sales'].id,
            'amazon_refund_account_id': self.acc['refund'].id,
            'amazon_fee_account_id': self.acc['fee'].id,
            'amazon_fba_fee_account_id': self.acc['fba_fee'].id,
            'amazon_reimbursement_account_id': self.acc['reimbursement'].id,
            'amazon_promotion_account_id': self.acc['promotion'].id,
            'amazon_adjustment_account_id': self.acc['adjustment'].id,
            'amazon_shipping_account_id': self.acc['shipping'].id,
            'amazon_tax_account_id': self.acc['tax'].id,
            'amazon_other_credit_account_id': self.acc['other_credit'].id,
            'amazon_other_debit_account_id': self.acc['other_debit'].id,
            'amazon_suspense_account_id': self.acc['suspense'].id,
        })
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 295.00),
            ('Order', 'ItemPrice', 'Shipping', 20.00),
            ('Order', 'ItemPrice', 'Tax', 41.30),
            ('Order', 'ItemFees', 'Commission', -44.25),
            ('Order', 'ItemFees', 'FBAPerUnitFulfillmentFee', -22.00),
            ('other-transaction', 'other-transaction', 'Storage Fee', -12.40),
            ('ServiceFee', 'TransactionTotalAmount', 'Cost of Advertising', -85.00),
            ('Order', 'ItemFees', 'Refund Administration Fee', -3.50),
            ('ServiceFee', 'ServiceFee', 'Shipping Label Fee', -7.25),
        ]

    def _import_and_book(self, settlement_id):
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

    def _amount_by_account(self, move):
        totals = {}
        for line in move.line_ids:
            totals[line.account_id.code] = totals.get(line.account_id.code, 0.0) + line.credit - line.debit
        return totals

    def test_01_shipping_is_not_classified_as_sale(self):
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(classify('Order', 'ItemPrice', 'Shipping', False, 20.0)[0], 'shipping')
        self.assertEqual(classify('Order', 'ItemPrice', 'Principal', False, 295.0)[0], 'sale')
        self.assertEqual(classify('Order', 'ItemPrice', 'Tax', False, 41.3)[0], 'tax')
        self.assertEqual(classify('Order', 'ItemPrice', 'ShippingTax', False, 2.8)[0], 'tax')
        self.assertEqual(classify('Refund', 'ItemPrice', 'Principal', False, -150.0)[0], 'refund')

    def test_01b_refund_administration_and_shipping_service_fee_categories(self):
        """AMAZON-AUDIT-002: missing coverage for the two fee categories
        not previously exercised by any classification-level test."""
        classify = self.env['amazon.settlement.report.line']._classify
        category, fee_category = classify(
            'Order', 'ItemFees', 'Refund Administration Fee', False, -3.50)
        self.assertEqual(category, 'amazon_fee')
        self.assertEqual(fee_category, 'refund_administration')
        category, fee_category = classify(
            'ServiceFee', 'ServiceFee', 'Shipping Label Fee', False, -7.25)
        self.assertEqual(category, 'amazon_fee')
        self.assertEqual(fee_category, 'shipping_service')

    def test_02_shipping_line_posts_to_shipping_account(self):
        _settlement, move = self._import_and_book('PATCH-SHIP-1')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720009'], 20.0)   # shipping income
        self.assertAlmostEqual(totals['720002'], 295.0)  # sales only

    def test_03_without_specific_accounts_fees_fall_back(self):
        _settlement, move = self._import_and_book('PATCH-FALLBACK-1')
        totals = self._amount_by_account(move)
        # commission + advertising + refund-admin + shipping-service share the
        # fee account; FBA + storage share the FBA account
        self.assertAlmostEqual(totals['720004'], -(44.25 + 85.00 + 3.50 + 7.25))
        self.assertAlmostEqual(totals['720005'], -(22.00 + 12.40))

    def test_04_specific_fee_accounts_are_used(self):
        self.instance.write({
            'amazon_referral_fee_account_id': self.acc['referral'].id,
            'amazon_storage_fee_account_id': self.acc['storage'].id,
            'amazon_advertising_account_id': self.acc['advertising'].id,
            'amazon_refund_fee_account_id': self.acc['refund_admin'].id,
            'amazon_shipping_service_fee_account_id': self.acc['shipping_service'].id,
        })
        _settlement, move = self._import_and_book('PATCH-SPECIFIC-1')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720021'], -44.25)   # referral
        self.assertAlmostEqual(totals['720023'], -85.00)   # advertising
        self.assertAlmostEqual(totals['720022'], -12.40)   # storage
        self.assertAlmostEqual(totals['720024'], -3.50)    # refund administration
        self.assertAlmostEqual(totals['720025'], -7.25)    # shipping service
        self.assertAlmostEqual(totals['720005'], -22.00)   # FBA fulfillment stays on FBA account
        self.assertNotIn('720004', totals)                 # generic fee account unused entirely
        clearing = move.line_ids.filtered(lambda l: l.account_id == self.acc['clearing'])
        self.assertAlmostEqual(sum(clearing.mapped('debit')) - sum(clearing.mapped('credit')), 181.90)

    def test_05_specific_account_from_other_company_is_rejected(self):
        other_company = self.env['res.company'].sudo().create({'name': 'Other Co'})
        foreign = self.env['account.account'].sudo().with_company(other_company).create({
            'code': '999901', 'name': 'Foreign', 'account_type': 'expense',
            'company_ids': [Command.set([other_company.id])],
        })
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.instance.write({'amazon_advertising_account_id': foreign.id})


@tagged('post_install', '-at_install', 'amazon_patch_reserved')
class TestReservedCustomerOrderComparison(TransactionCase):

    def _classify(self, amazon, odoo, reserved_customer_orders):
        run = self.env['amazon.inventory.reconciliation.run']
        values = run._comparison_values(amazon, reserved_customer_orders)
        return run._classification(values, odoo, 0.01)

    def test_01_pending_customer_orders_do_not_create_mismatch(self):
        amazon = {'sellable': 10.0, 'reserved': 3.0, 'unsellable': 0.0, 'transit': 0.0}
        odoo = {'received': 0.0, 'sellable': 13.0, 'reserved': 0.0, 'unsellable': 0.0, 'transit': 0.0}
        differences, suggested, status, _severity = self._classify(amazon, odoo, 3.0)
        self.assertEqual(status, 'matched')
        self.assertEqual(suggested, 'none')
        self.assertEqual(differences['sellable'], 0.0)
        self.assertEqual(differences['reserved'], 0.0)

    def test_02_raw_comparison_would_have_mismatched(self):
        amazon = {'sellable': 10.0, 'reserved': 3.0, 'unsellable': 0.0, 'transit': 0.0}
        odoo = {'received': 0.0, 'sellable': 13.0, 'reserved': 0.0, 'unsellable': 0.0, 'transit': 0.0}
        _d, _s, status, _sev = self.env['amazon.inventory.reconciliation.run']._classification(
            amazon, odoo, 0.01)
        self.assertEqual(status, 'mismatch')

    def test_03_real_fc_reservation_still_detected(self):
        # 3 units reserved for FC transfer (not customer orders) missing in Odoo Reserved
        amazon = {'sellable': 10.0, 'reserved': 3.0, 'unsellable': 0.0, 'transit': 0.0}
        odoo = {'received': 0.0, 'sellable': 10.0, 'reserved': 0.0, 'unsellable': 0.0, 'transit': 0.0}
        differences, _s, status, _sev = self._classify(amazon, odoo, 0.0)
        self.assertEqual(status, 'mismatch')
        self.assertEqual(differences['reserved'], 3.0)

    def test_04_customer_orders_larger_than_reserved_are_clamped(self):
        run = self.env['amazon.inventory.reconciliation.run']
        values = run._comparison_values(
            {'sellable': 5.0, 'reserved': 2.0, 'unsellable': 0.0, 'transit': 0.0}, 9.0)
        self.assertEqual(values['reserved'], 0.0)
        self.assertEqual(values['sellable'], 7.0)


@tagged('post_install', '-at_install', 'amazon_patch_vat')
class TestTaxInclusivePrices(TestShippingAndFeeAccounts):
    """PROD-009: corrected Blocker 9 (VAT-inclusive settlement accounting).

    Builds on TestShippingAndFeeAccounts' company/account/instance fixture;
    self.rows is fully replaced here so the inherited fixture data never
    leaks into these amounts. Empirically confirmed elsewhere (PROD-008) that
    Odoo's --test-tags module:ClassName selector attributes each test method
    to the class where it is physically defined, not every subclass in its
    MRO, so TestShippingAndFeeAccounts' own test methods do not re-run here.
    """

    def setUp(self):
        super().setUp()
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00),
            ('Order', 'ItemPrice', 'Shipping', 22.80),
            ('Order', 'ItemFees', 'Commission', -15.00),
            ('Refund', 'ItemPrice', 'Principal', -57.00),
        ]

    def test_01_flag_off_keeps_gross_amounts(self):
        _settlement, move = self._import_and_book('PATCH-VAT-OFF')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720002'], 114.00)
        self.assertNotIn('720010', totals)

    def test_02_prices_include_vat_split_net_and_tax(self):
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        settlement, move = self._import_and_book('PATCH-VAT-ON')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720002'], 100.00)           # net sales
        self.assertAlmostEqual(totals['720009'], 20.00)            # net shipping
        self.assertAlmostEqual(totals['720003'], -50.00)           # net refund
        self.assertAlmostEqual(totals['720010'], 14.00 + 2.80 - 7.00)  # VAT net of refund
        self.assertAlmostEqual(sum(l.debit - l.credit for l in move.line_ids), 0.0)
        clearing = move.line_ids.filtered(lambda l: l.account_id == self.acc['clearing'])
        self.assertAlmostEqual(sum(clearing.mapped('debit')) - sum(clearing.mapped('credit')),
                               settlement.reported_net_amount)

    def test_03_explicit_tax_rows_disable_the_split_for_that_order(self):
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemPrice', 'Tax', 14.00),
            ('Order', 'ItemFees', 'Commission', -15.00),
        ]
        _settlement, move = self._import_and_book('PATCH-VAT-EXPLICIT')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720002'], 100.00)
        self.assertAlmostEqual(totals['720010'], 14.00)

    def test_04_invalid_rate_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 0.0})

    def test_05_missing_tax_account_is_rejected_at_save_time(self):
        """Corrected: fail fast on the instance, not only lazily inside
        accounting generation."""
        self.instance.write({'amazon_tax_account_id': False})
        with self.assertRaises(ValidationError):
            self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})

    def test_06_invoice_aware_strategy_is_rejected_not_silently_ignored(self):
        """Corrected: PROD-008 found this combination silently no-op'd.
        It must now be rejected explicitly instead."""
        with self.assertRaises(ValidationError):
            self.instance.write({
                'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0,
                'settlement_accounting_strategy': 'invoice_aware',
            })

    def test_07_mixed_settlement_unrelated_order_still_splits_per_order(self):
        """Corrected: PROD-008 found detection was settlement-wide, so one
        order's explicit tax row suppressed the split for every other,
        unrelated order in the same settlement. It must now be scoped to
        the order that actually carries the tax row."""
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        body = '\n'.join([
            '\t'.join(SETTLEMENT_HEADER),
            self._settlement_header_row('PATCH-VAT-MIXED', 100.00 + 14.00 + 114.00 - 15.00),
            self._settlement_data_row('PATCH-VAT-MIXED', 'Order', 'ItemPrice', 'Principal', 100.00, order_id='ORDER-A'),
            self._settlement_data_row('PATCH-VAT-MIXED', 'Order', 'ItemPrice', 'Tax', 14.00, order_id='ORDER-A'),
            self._settlement_data_row('PATCH-VAT-MIXED', 'Order', 'ItemPrice', 'Principal', 114.00, order_id='ORDER-B'),
            self._settlement_data_row('PATCH-VAT-MIXED', 'Order', 'ItemFees', 'Commission', -15.00, order_id='ORDER-B'),
        ]) + '\n'
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, body, {'reportId': 'R-PATCH-VAT-MIXED'})
        settlement = result['settlements']
        settlement.sudo().action_create_accounting_entry()
        move = settlement.account_move_id
        totals = self._amount_by_account(move)
        # ORDER-A: explicit tax present -> not split -> gross 100 posted as-is.
        # ORDER-B: no tax row of its own -> split -> net 100 + order A's 100 = 200 total.
        self.assertAlmostEqual(totals['720002'], 100.00 + 100.00)
        # VAT total: order A's explicit 14.00 is untouched (not generated by
        # the split); order B contributes its own derived 14.00.
        self.assertAlmostEqual(totals['720010'], 14.00 + 14.00)
        self.assertAlmostEqual(sum(l.debit - l.credit for l in move.line_ids), 0.0)

    def test_07b_ambiguous_suppression_is_posted_to_chatter_not_silent(self):
        """PROD-010: a suppressed-but-otherwise-qualifying line must be
        visible, not merely safe. The gross figure itself (already proven
        correct in test_03) is not re-asserted here -- only the visibility."""
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemPrice', 'Tax', 14.00),
            ('Order', 'ItemFees', 'Commission', -15.00),
        ]
        settlement, _move = self._import_and_book('PATCH-VAT-AMBIGUOUS-NOTE')
        messages = settlement.message_ids.mapped('body')
        self.assertTrue(any('qualified for the VAT-inclusive' in body for body in messages))

    def test_07c_no_order_reference_ambiguity_is_also_suppressed_and_visible(self):
        """A line with no order reference at all falls back to the
        settlement-wide check; when that check finds a conflicting tax row
        elsewhere, the line must stay gross (safe) and the suppression must
        still be visible (not merely a different kind of silent)."""
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        body = '\n'.join([
            '\t'.join(SETTLEMENT_HEADER),
            self._settlement_header_row('PATCH-VAT-NOREF', 100.00 + 14.00 + 22.80 - 15.00),
            self._settlement_data_row('PATCH-VAT-NOREF', 'Order', 'ItemPrice', 'Principal', 100.00, order_id='ORDER-C'),
            self._settlement_data_row('PATCH-VAT-NOREF', 'Order', 'ItemPrice', 'Tax', 14.00, order_id='ORDER-C'),
            self._settlement_data_row('PATCH-VAT-NOREF', 'Order', 'ItemPrice', 'Shipping', 22.80),  # no order_id
            self._settlement_data_row('PATCH-VAT-NOREF', 'Order', 'ItemFees', 'Commission', -15.00, order_id='ORDER-C'),
        ]) + '\n'
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, body, {'reportId': 'R-PATCH-VAT-NOREF'})
        settlement = result['settlements']
        settlement.sudo().action_create_accounting_entry()
        totals = self._amount_by_account(settlement.account_move_id)
        self.assertAlmostEqual(totals['720009'], 22.80)  # shipping stayed gross, not split
        messages = settlement.message_ids.mapped('body')
        self.assertTrue(any('qualified for the VAT-inclusive' in body for body in messages))

    def test_07d_same_order_inconsistent_reference_never_produces_a_wrong_split(self):
        """PROD-011: proves the key safety invariant -- the no-order-reference
        fallback is a strict superset of the per-order check (it always finds
        at least the same conflicting tax rows, since they are the same
        settlement lines), so a line can never be split when its own order
        actually has an explicit tax row, even if a *different* line of the
        very same real-world order is missing its order reference entirely.
        The failure mode is always "stays gross" (safe), never "split when
        it should not have" (incorrect) -- both lines must stay gross here."""
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        body = '\n'.join([
            '\t'.join(SETTLEMENT_HEADER),
            self._settlement_header_row('PATCH-VAT-INCONSISTENT-REF', 100.00 + 14.00 + 22.80 - 15.00),
            self._settlement_data_row('PATCH-VAT-INCONSISTENT-REF', 'Order', 'ItemPrice', 'Principal', 100.00, order_id='ORDER-D'),
            self._settlement_data_row('PATCH-VAT-INCONSISTENT-REF', 'Order', 'ItemPrice', 'Tax', 14.00, order_id='ORDER-D'),
            # Same real-world order's shipping line, but missing its own order-id.
            self._settlement_data_row('PATCH-VAT-INCONSISTENT-REF', 'Order', 'ItemPrice', 'Shipping', 22.80),
            self._settlement_data_row('PATCH-VAT-INCONSISTENT-REF', 'Order', 'ItemFees', 'Commission', -15.00, order_id='ORDER-D'),
        ]) + '\n'
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, body, {'reportId': 'R-PATCH-VAT-INCONSISTENT-REF'})
        settlement = result['settlements']
        settlement.sudo().action_create_accounting_entry()
        totals = self._amount_by_account(settlement.account_move_id)
        self.assertAlmostEqual(totals['720002'], 100.00)   # sale stayed gross
        self.assertAlmostEqual(totals['720009'], 22.80)    # shipping stayed gross too
        self.assertAlmostEqual(totals['720010'], 14.00)    # only the explicit tax row, nothing derived
        self.assertAlmostEqual(sum(l.debit - l.credit for l in settlement.account_move_id.line_ids), 0.0)

    def test_08_amazon_clearing_unaffected_by_the_split(self):
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        settlement, move = self._import_and_book('PATCH-VAT-CLEARING')
        clearing = move.line_ids.filtered(lambda l: l.account_id == self.acc['clearing'])
        self.assertEqual(len(clearing), 1)
        self.assertAlmostEqual(clearing.debit - clearing.credit, settlement.reported_net_amount)

    def test_09_regenerating_an_existing_entry_does_not_duplicate_vat(self):
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        settlement, move = self._import_and_book('PATCH-VAT-REPEAT')
        line_count_first = len(move.line_ids)
        # Calling it again must return the same, already-created move rather
        # than re-splitting and appending duplicate VAT lines.
        result = settlement.action_create_accounting_entry()
        self.assertEqual(settlement.account_move_id.id, move.id)
        self.assertEqual(len(move.line_ids), line_count_first)

    def test_10_foreign_currency_settlement_rounds_both_currencies_correctly(self):
        """Settlement currency differs from company currency: debit/credit
        must round in company currency, amount_currency in settlement
        currency, independently."""
        usd = self.env['res.currency'].sudo().with_context(active_test=False).search(
            [('name', '=', 'USD')], limit=1)
        usd.active = True
        self.env['res.currency.rate'].sudo().create({
            'currency_id': usd.id, 'rate': 0.5, 'company_id': self.company.id,
            'name': fields.Date.from_string('2026-08-01'),
        })  # 1 USD = 2 EGP company-currency equivalent at this rate
        body = '\n'.join([
            '\t'.join(SETTLEMENT_HEADER),
            self._settlement_header_row('PATCH-VAT-FX', 114.00, currency='USD'),
            self._settlement_data_row('PATCH-VAT-FX', 'Order', 'ItemPrice', 'Principal', 114.00, currency='USD'),
        ]) + '\n'
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, body, {'reportId': 'R-PATCH-VAT-FX'})
        settlement = result['settlements']
        settlement.sudo().action_create_accounting_entry()
        move = settlement.account_move_id
        sales_line = move.line_ids.filtered(lambda l: l.account_id == self.acc['sales'])
        tax_line = move.line_ids.filtered(lambda l: l.account_id == self.acc['tax'])
        # Net + VAT in settlement currency must reconstruct the original 114.00.
        self.assertAlmostEqual(
            abs(sales_line.amount_currency) + abs(tax_line.amount_currency), 114.00, places=2)
        self.assertAlmostEqual(sum(l.debit - l.credit for l in move.line_ids), 0.0)

    @staticmethod
    def _settlement_header_row(settlement_id, total, currency='EGP'):
        head = dict.fromkeys(SETTLEMENT_HEADER, '')
        head.update({
            'settlement-id': settlement_id,
            'settlement-start-date': '2026-08-01T00:00:00+00:00',
            'settlement-end-date': '2026-08-04T23:59:59+00:00',
            'deposit-date': '2026-08-05T00:00:00+00:00',
            'total-amount': '%.2f' % round(total, 2), 'currency': currency,
        })
        return '\t'.join(head[key] for key in SETTLEMENT_HEADER)

    @staticmethod
    def _settlement_data_row(settlement_id, transaction, amount_type, description,
                              amount, order_id='', currency='EGP'):
        row = dict.fromkeys(SETTLEMENT_HEADER, '')
        row.update({
            'settlement-id': settlement_id, 'transaction-type': transaction,
            'amount-type': amount_type, 'amount-description': description,
            'amount': '%.2f' % amount, 'marketplace-name': 'Amazon.eg',
            'posted-date': '2026-08-02', 'order-id': order_id, 'currency': currency,
        })
        return '\t'.join(row[key] for key in SETTLEMENT_HEADER)


@tagged('post_install', '-at_install', 'amazon_order_import_cutoff')
class TestOrderImportCutoffSafety(TransactionCase):
    """PROD-009: the ionic incident this guards against -- Automatic Order
    Import was enabled with neither a cutoff nor prior sync history, and the
    first job silently defaulted to a 30-day lookback of already-fulfilled
    historical orders with no approved cutover date behind that choice.
    """

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create({'name': 'Cutoff Test Co'})
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Cutoff Test Instance', 'company_id': self.company.id,
            'seller_id': 'CUTOFF-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU', 'region': 'eu',
            'client_id': 'test-client-id', 'client_secret': 'test-client-secret',
            'refresh_token': 'test-refresh-token',
        })

    def test_01_cold_start_without_cutoff_or_history_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.instance.write({'order_import_enabled': True})

    def test_02_setting_initial_order_import_from_allows_enabling(self):
        self.instance.write({
            'initial_order_import_from': fields.Datetime.from_string('2026-12-21 22:00:00'),
            'order_import_enabled': True,
        })
        self.assertTrue(self.instance.order_import_enabled)

    def test_03_explicit_acknowledgement_allows_enabling_without_a_cutoff(self):
        self.instance.write({
            'order_import_acknowledge_full_history': True,
            'order_import_enabled': True,
        })
        self.assertTrue(self.instance.order_import_enabled)

    def test_04_existing_sync_history_allows_enabling_without_new_setup(self):
        """Preserve existing behavior when unset: an instance that already
        has sync history is never newly blocked by this safety check."""
        self.instance.write({'last_order_sync': fields.Datetime.now()})
        self.instance.write({'order_import_enabled': True})
        self.assertTrue(self.instance.order_import_enabled)

    def test_05_disabling_is_never_blocked(self):
        self.instance.write({
            'order_import_acknowledge_full_history': True, 'order_import_enabled': True,
        })
        self.instance.write({'order_import_enabled': False})
        self.assertFalse(self.instance.order_import_enabled)

    def test_06_status_sync_job_queueing_is_unaffected_by_the_cutoff(self):
        """Tracking/status updates for already-owned orders must never be
        gated by the import cutoff -- queueing a status-sync job must work
        with no cutoff/history/acknowledgement set at all."""
        job, created = self.instance._queue_order_status_sync_job()
        self.assertTrue(created)
        self.assertEqual(job.instance_id, self.instance)


@tagged('post_install', '-at_install', 'amazon_order_import_cutover')
class TestOrderImportCutoverSafety(TransactionCase):
    """PROD-010: reproduces ionic's actual state -- 6 capped continuation
    jobs sharing one old (pre-cutover) window, plus existing sync history --
    and verifies that approving a production cutover actually stops them
    from being resumed, without deleting any job record or touching
    already-owned orders' status tracking.
    """

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create({'name': 'Cutover Test Co'})
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Cutover Test Instance', 'company_id': self.company.id,
            'seller_id': 'CUTOVER-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU', 'region': 'eu',
            'client_id': 'test-client-id', 'client_secret': 'test-client-secret',
            'refresh_token': 'test-refresh-token',
            'order_import_acknowledge_full_history': True,
        })
        self.old_window_from = fields.Datetime.from_string('2026-11-22 05:57:10')
        self.old_window_to = fields.Datetime.from_string('2026-12-22 05:57:10')
        Job = self.env['amazon.order.import.job'].sudo()
        self.capped_jobs = Job.browse()
        # Reproduce ionic exactly: 6 capped jobs, same frozen window, each
        # one the continuation of the previous, all with a pagination token.
        previous = Job.browse()
        for i in range(6):
            job = Job.create({
                'instance_id': self.instance.id,
                'date_from': self.old_window_from, 'date_to': self.old_window_to,
                'state': 'capped', 'next_token': 'token-%d' % i,
                'continuation_of_id': previous.id if previous else False,
            })
            previous = job
            self.capped_jobs |= job

    def test_01_no_cutover_set_preserves_existing_continuation_behavior(self):
        """Preserve existing behavior when unset: with no cutover configured,
        the latest capped job is still the one that gets continued."""
        job, created, _warn = self.instance._queue_order_import_job()
        self.assertTrue(created)
        self.assertEqual(job.date_from, self.old_window_from)
        self.assertEqual(job.continuation_of_id, self.capped_jobs[-1])
        for old_job in self.capped_jobs:
            self.assertEqual(old_job.state, 'capped')  # none touched

    def test_02_approving_a_cutover_supersedes_old_capped_jobs_not_deletes_them(self):
        new_cutover = fields.Datetime.from_string('2026-12-21 22:00:00')
        self.instance.write({'order_import_cutover_at': new_cutover})
        for old_job in self.capped_jobs:
            self.assertEqual(old_job.state, 'superseded')
        # Preserved, not deleted: still a real, queryable record.
        self.assertEqual(
            self.env['amazon.order.import.job'].search_count(
                [('id', 'in', self.capped_jobs.ids)]),
            6,
        )

    def test_03_next_import_after_cutover_starts_from_the_approved_boundary(self):
        new_cutover = fields.Datetime.from_string('2026-12-21 22:00:00')
        self.instance.write({'order_import_cutover_at': new_cutover})
        job, created, _warn = self.instance._queue_order_import_job()
        self.assertTrue(created)
        self.assertFalse(job.continuation_of_id)  # not a continuation of the superseded chain
        self.assertEqual(job.date_from, new_cutover)

    def test_04_defensive_second_layer_excludes_a_stale_capped_job_even_if_not_flagged(self):
        """Even if a capped job were somehow never transitioned (e.g. created
        after the cutover was already set, via a direct SQL write bypassing
        write()), the continuation lookup itself must still exclude it."""
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        self.env.cr.execute(
            "UPDATE amazon_order_import_job SET state = 'capped' WHERE id = %s",
            (self.capped_jobs[-1].id,),
        )
        self.capped_jobs.invalidate_recordset()
        job, created, _warn = self.instance._queue_order_import_job()
        self.assertTrue(created)
        self.assertNotEqual(job.date_from, self.old_window_from)

    def test_05_clearing_the_cutover_does_not_resurrect_superseded_jobs(self):
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        self.instance.write({'order_import_cutover_at': False})
        for old_job in self.capped_jobs:
            self.assertEqual(old_job.state, 'superseded')  # one-way ratchet

    def test_06_setting_the_same_cutover_twice_is_a_safe_noop(self):
        new_cutover = fields.Datetime.from_string('2026-12-21 22:00:00')
        self.instance.write({'order_import_cutover_at': new_cutover})
        self.instance.write({'order_import_cutover_at': new_cutover})  # must not error
        self.assertEqual(self.instance.order_import_cutover_at, new_cutover)

    def test_07_a_capped_job_already_at_or_after_the_cutover_is_not_superseded(self):
        future_job = self.env['amazon.order.import.job'].sudo().create({
            'instance_id': self.instance.id,
            'date_from': fields.Datetime.from_string('2026-12-22 00:00:00'),
            'date_to': self.old_window_to, 'state': 'capped', 'next_token': 'future-token',
        })
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        self.assertEqual(future_job.state, 'capped')

    def test_07b_a_queued_draft_job_with_a_stale_window_is_also_superseded(self):
        """PROD-011: the processing cron picks up a draft job directly by its
        own stored date_from/date_to -- never re-deriving the window -- so a
        queued-but-not-yet-started job with a stale window must also be
        superseded, not just a capped one."""
        draft_job = self.env['amazon.order.import.job'].sudo().create({
            'instance_id': self.instance.id,
            'date_from': self.old_window_from, 'date_to': self.old_window_to,
            'state': 'draft',
        })
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        self.assertEqual(draft_job.state, 'superseded')
        self.assertFalse(draft_job._process_next_batch())  # inert, never runs

    def test_07c_a_running_job_is_left_alone_to_finish_safely(self):
        running_job = self.env['amazon.order.import.job'].sudo().create({
            'instance_id': self.instance.id,
            'date_from': self.old_window_from, 'date_to': self.old_window_to,
            'state': 'running', 'started_at': fields.Datetime.now(),
        })
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        self.assertEqual(running_job.state, 'running')  # not interrupted mid-flight

    def test_08_status_sync_for_already_owned_orders_is_unaffected_by_the_cutover(self):
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        job, created = self.instance._queue_order_status_sync_job()
        self.assertTrue(created)
        self.assertEqual(job.instance_id, self.instance)

    def test_09_historical_sale_orders_are_never_touched_by_setting_a_cutover(self):
        """The 53 real historical orders on ionic (modeled here as a single
        representative order) must never be read, written, or otherwise
        affected merely by approving a production cutover."""
        product = self.env['product.product'].sudo().create(
            {'name': 'Cutover Test Product', 'type': 'consu', 'is_storable': True})
        partner = self.env['res.partner'].sudo().create({'name': 'Cutover Test Customer'})
        order = self.env['sale.order'].sudo().with_company(self.company).create({
            'partner_id': partner.id, 'company_id': self.company.id,
            'amazon_instance_id': self.instance.id,
            'order_line': [Command.create({'product_id': product.id, 'product_uom_qty': 1})],
        })
        write_date_before = order.write_date
        self.instance.write({'order_import_cutover_at': fields.Datetime.from_string('2026-12-21 22:00:00')})
        order.invalidate_recordset()
        self.assertEqual(order.state, 'draft')
        self.assertEqual(order.write_date, write_date_before)


@tagged('post_install', '-at_install', 'amazon_cod_fee_classification')
class TestCodAndFeeTaxClassification(TestShippingAndFeeAccounts):
    """AMAZON-DEV-001: fixes the confirmed defect from AMAZON-AUDIT-003 --
    a COD-fee-refund row (amount-type=ItemPrice, amount-description=COD) was
    falling through to the generic ItemPrice-to-sale rule and being counted
    as ordinary product-sale revenue (and, with a negative/Refund-typed
    amount, as an ordinary product refund instead). All rows below are
    SYNTHETIC fixtures built from the documented V2 flat-file column
    semantics (amount-type/amount-description), not captured real Amazon
    data -- no sanitized real settlement example containing a COD row was
    available for this task (see the final report's evidence-gap note).
    """

    def test_01_defect_reproduction_cod_refund_previously_misclassified(self):
        """Reproduces, with the classifier in isolation, exactly what a
        clean checkout of aca3f3b does for these two rows -- confirmed
        empirically against the actual pre-fix code during this task:
        ('Order','ItemPrice','COD',+) -> ('sale', False)
        ('Refund','ItemPrice','COD',-) -> ('refund', False)
        Both are wrong: a COD-fee refund is neither ordinary sale revenue
        nor an ordinary product refund. This test documents the FIXED
        behavior as the permanent regression guard; the pre-fix values are
        recorded here only as evidence, not re-asserted (asserting them
        would defeat the point of the fix)."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(classify('Order', 'ItemPrice', 'COD', False, 4.80), ('cod_refund', False))
        self.assertEqual(classify('Refund', 'ItemPrice', 'COD', False, -4.80), ('cod_refund', False))

    def test_02_cod_fee_classification(self):
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(classify('Order', 'ItemFees', 'CODFee', False, -5.70), ('amazon_fee', 'cod_fee'))

    def test_02b_tax_on_fee_is_not_specially_classified_by_classify(self):
        """AMAZON-DEV-001B: _classify itself must NOT special-case 'Tax on
        fee' -- it is left to fall through to the exact same fee_evidence
        logic every other fee row uses, so the (category, fee_category) it
        produces, and therefore the account it posts to, is identical to
        aca3f3b's. See test_11_* for the full baseline-vs-candidate proof
        across every fee context."""
        classify = self.env['amazon.settlement.report.line']._classify
        # Storage context: amount_group itself contains 'storage', which the
        # ORIGINAL fee_evidence block already checks -- so this one DOES
        # reach a specific fee_category, same as before this correction.
        self.assertEqual(
            classify('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', False, -1.40),
            ('fba_fee', 'storage'),
        )
        # No recognizable fee context in amount_type or description beyond
        # the word 'fee' itself: falls to the generic bucket, exactly as any
        # other unrecognized fee description already did before this fix.
        self.assertEqual(
            classify('Order', 'ItemFees', 'Tax on fee', False, -0.50),
            ('amazon_fee', 'other_amazon_fee'),
        )

    def test_02c_is_fee_tax_description_is_the_separate_reporting_label(self):
        is_fee_tax = self.env['amazon.settlement.report.line']._is_fee_tax_description
        self.assertTrue(is_fee_tax('Tax on fee'))
        self.assertTrue(is_fee_tax('TAX ON FEE'))
        self.assertTrue(is_fee_tax(' Tax  on   fee '))
        self.assertFalse(is_fee_tax('Tax'))
        self.assertFalse(is_fee_tax('Storage Fee'))
        self.assertFalse(is_fee_tax(''))
        self.assertFalse(is_fee_tax(False))

    def test_03_case_and_whitespace_variations(self):
        classify = self.env['amazon.settlement.report.line']._classify
        for description in ('COD', 'cod', ' Cod ', '  COD  '):
            self.assertEqual(
                classify('Order', 'ItemPrice', description, False, 4.80)[0], 'cod_refund',
                'failed for %r' % description,
            )
        for description in ('CODFee', 'codfee', ' CodFee ', 'CODFEE'):
            self.assertEqual(
                classify('Order', 'ItemFees', description, False, -5.0)[1], 'cod_fee',
                'failed for %r' % description,
            )

    def test_04_ambiguous_cod_descriptions_do_not_trigger_the_new_category(self):
        """Only an EXACT match on the normalized description triggers the
        new categories -- a description that merely mentions COD/CODFee
        alongside other words is not confirmed to BE one of those rows, so
        it must fall through to whatever it would otherwise classify as,
        not be silently assumed to be a COD refund/fee."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertNotEqual(
            classify('Order', 'ItemPrice', 'COD Payment', False, 4.80)[0], 'cod_refund')
        self.assertNotEqual(
            classify('Order', 'ItemPrice', 'Cash on Delivery', False, 4.80)[0], 'cod_refund')
        self.assertNotEqual(
            classify('Order', 'ItemFees', 'COD Handling Fee', False, -2.0)[1], 'cod_fee')

    def test_05_unrelated_descriptions_containing_similar_substrings_are_unaffected(self):
        classify = self.env['amazon.settlement.report.line']._classify
        # 'cod' appears inside 'Encoded'/'Decoder' but these are unrelated rows.
        self.assertEqual(classify('Order', 'ItemPrice', 'Encoded Item', False, 10.0)[0], 'sale')
        category, fee_category = classify('Order', 'ItemFees', 'Decoder Fee', False, -2.0)
        self.assertEqual((category, fee_category), ('amazon_fee', 'other_amazon_fee'))

    def test_06_shipping_refund_classification_is_unchanged_by_this_fix(self):
        """Compatibility baseline for AMAZON-DEV-001/this COD/fee-tax patch
        specifically: that task never touched shipping-refund precedence, so
        a shipping REFUND still classified as 'refund' immediately after it.

        Superseded by a later, separate, explicit fix (see
        test_06b_shipping_refund_is_now_reclassified_as_shipping below): a
        refunded shipping charge is still shipping income reversed, not a
        product refund, and posting it as a generic 'refund' put it on the
        wrong GL account (amazon_refund_account_id instead of
        amazon_shipping_account_id) for any newly-classified line. This test
        is kept, with its assertion corrected, as the record of what
        AMAZON-DEV-001 itself did and did not change."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(classify('Refund', 'ItemPrice', 'Shipping', False, -20.0)[0], 'shipping')

    def test_06b_shipping_refund_is_now_reclassified_as_shipping(self):
        """Follow-up fix: a refunded shipping charge reverses shipping income
        (amazon_shipping_account_id), not a generic product refund
        (amazon_refund_account_id) -- a real difference in which GL account a
        newly-classified shipping-refund line posts to, not a cosmetic
        relabeling. Only applies going forward, to lines classified from this
        fix onward; action_reclassify_lines() still refuses to touch a
        settlement that already has an accounting entry, so no historical or
        already-posted line is retroactively reclassified by this change."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(classify('Refund', 'ItemPrice', 'Shipping', False, -10.0)[0], 'shipping')
        self.assertEqual(classify('Refund', 'ItemPrice', 'Principal', False, -100.0)[0], 'refund')
        self.assertEqual(classify('Refund', 'Promotion', 'Shipping', False, 10.0)[0], 'promotion')

    def test_07_existing_fee_categories_are_unaffected(self):
        """Re-confirms, after this change, the exact fee categories already
        covered by TestShippingAndFeeAccounts/TestTaxInclusivePrices --
        guards against this fix's new checks accidentally intercepting any
        of them (they all contain 'fee' and could in principle have been
        swallowed by a careless exact-match placement)."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(
            classify('Order', 'ItemFees', 'Commission', False, -44.25),
            ('amazon_fee', 'referral_commission'),
        )
        self.assertEqual(
            classify('Order', 'ItemFees', 'FBAPerUnitFulfillmentFee', False, -22.00),
            ('fba_fee', 'fba_fulfillment'),
        )
        self.assertEqual(
            classify('other-transaction', 'other-transaction', 'Storage Fee', False, -12.40),
            ('fba_fee', 'storage'),
        )
        self.assertEqual(
            classify('ServiceFee', 'TransactionTotalAmount', 'Cost of Advertising', False, -85.00),
            ('amazon_fee', 'advertising'),
        )
        self.assertEqual(
            classify('Order', 'ItemFees', 'Refund Administration Fee', False, -3.50),
            ('amazon_fee', 'refund_administration'),
        )

    def _cod_rows(self):
        return [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemPrice', 'COD', 5.00),
            ('Order', 'ItemFees', 'Commission', -15.00),
            ('Order', 'ItemFees', 'CODFee', -3.50),
        ]

    def test_08_missing_cod_account_blocks_accounting_entry_creation(self):
        """The explicit review/blocking mechanism: no fallback account, no
        silent posting to Sales/Other Credit/Suspense. The settlement stays
        importable and reconciled; only accounting-entry creation blocks."""
        self.rows = self._cod_rows()
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _flat_file('COD-NOACCOUNT-1', self.rows), {'reportId': 'R-COD-NOACCOUNT-1'})
        settlement = result['settlements']
        self.assertEqual(settlement.reconciliation_state, 'matched')  # import/reconciliation unaffected
        from odoo.exceptions import UserError
        with self.assertRaises(UserError):
            settlement.sudo().action_create_accounting_entry()
        self.assertFalse(settlement.account_move_id)

    def test_09_configured_account_excludes_cod_from_sales_revenue(self):
        cod_account = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720031', 'name': 'Patch COD Refund', 'account_type': 'income_other',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({'amazon_cod_refund_account_id': cod_account.id})
        self.rows = self._cod_rows()
        settlement, move = self._import_and_book('COD-POST-1')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720002'], 100.00)   # sales: Principal ONLY, COD excluded
        self.assertAlmostEqual(totals['720031'], 5.00)     # COD refund lands on its own account
        # Commission alone now reaches the generic fee account. AMAZON-DEV-001
        # left CODFee falling back here beside it; AMAZON-V8 §2 superseded that
        # by routing the merchant-billed COD fee to the FBA fee account as an
        # approved accounting change. What this test still proves is its own
        # subject: that customer-collected COD stays out of sales revenue and
        # on its dedicated account, which is unaffected either way.
        self.assertAlmostEqual(totals['720004'], -15.00)
        self.assertAlmostEqual(totals['720005'], -3.50)    # CODFee -> FBA fee account
        self.assertEqual(settlement.gross_sales_amount, 100.00)
        # Balanced entry, nothing dropped or duplicated.
        self.assertAlmostEqual(sum(line.debit - line.credit for line in move.line_ids), 0.0)
        clearing = move.line_ids.filtered(lambda line: line.account_id == self.acc['clearing'])
        self.assertAlmostEqual(
            clearing.debit - clearing.credit, settlement.reported_net_amount)

    def test_10_vat_inclusive_prices_do_not_extract_vat_from_cod(self):
        """COD refunds are excluded from TAX_INCLUSIVE_CATEGORIES: enabling
        "Amazon Prices Include VAT" must not split or shrink the COD amount,
        and must not require/consume the COD account for VAT purposes."""
        cod_account = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720032', 'name': 'Patch COD Refund VAT Co', 'account_type': 'income_other',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'amazon_cod_refund_account_id': cod_account.id,
            'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0,
        })
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00),
            ('Order', 'ItemPrice', 'COD', 5.00),
            ('Order', 'ItemFees', 'Commission', -15.00),
        ]
        settlement, move = self._import_and_book('COD-VAT-1')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720002'], 100.00)   # sales net of VAT, as before this fix
        self.assertAlmostEqual(totals['720010'], 14.00)    # VAT derived only from the sale
        self.assertAlmostEqual(totals['720032'], 5.00)     # COD refund posted gross, untouched
        self.assertAlmostEqual(sum(line.debit - line.credit for line in move.line_ids), 0.0)

    def test_11_cross_company_cod_account_is_rejected(self):
        other_company = self.env['res.company'].sudo().create({'name': 'Other Co COD'})
        foreign = self.env['account.account'].sudo().with_company(other_company).create({
            'code': '999902', 'name': 'Foreign COD', 'account_type': 'income_other',
            'company_ids': [Command.set([other_company.id])],
        })
        with self.assertRaises(ValidationError):
            self.instance.write({'amazon_cod_refund_account_id': foreign.id})

    def test_12_settlement_total_and_clearing_unaffected_by_cod_rows(self):
        """No amount silently dropped or duplicated: the settlement's own
        reconciliation total (category-agnostic) and the clearing line both
        still equal the full reported total, COD included."""
        cod_account = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720033', 'name': 'Patch COD Refund Clearing', 'account_type': 'income_other',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({'amazon_cod_refund_account_id': cod_account.id})
        self.rows = self._cod_rows()
        expected_total = sum(row[3] for row in self.rows)
        settlement, move = self._import_and_book('COD-CLEARING-1')
        self.assertAlmostEqual(settlement.calculated_net_amount, expected_total)
        self.assertEqual(settlement.reconciliation_state, 'matched')
        clearing = move.line_ids.filtered(lambda line: line.account_id == self.acc['clearing'])
        self.assertAlmostEqual(clearing.debit - clearing.credit, settlement.reported_net_amount)

    def test_13_fee_tax_is_included_in_the_existing_amazon_fee_amount_aggregate(self):
        """No new aggregate field was introduced and none was needed: a
        'Tax on fee' row still lands under normalized_category in
        ('amazon_fee', 'fba_fee') -- exactly as aca3f3b already did, since
        this correction does not change that classification at all -- so
        the existing, unmodified amazon_fee_amount compute already includes
        it. The is_fee_tax reporting label is independently True without
        affecting this total."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemFees', 'Commission', -15.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _flat_file('COD-AGG-1', self.rows), {'reportId': 'R-COD-AGG-1'})
        settlement = result['settlements']
        self.assertAlmostEqual(settlement.amazon_fee_amount, -(15.00 + 1.40))
        tax_line = settlement.line_ids.filtered(lambda line: line.amount_description == 'Tax on fee')
        self.assertEqual(tax_line.normalized_category, 'fba_fee')
        self.assertEqual(tax_line.fee_category, 'storage')
        self.assertTrue(tax_line.is_fee_tax)

    def test_14_no_automatic_reclassification_of_an_existing_line(self):
        """A line already classified under the OLD (pre-fix) rule -- as
        would exist on a settlement imported before this change -- must not
        be silently rewritten merely by this code existing. Reclassification
        only ever happens through an explicit, separate action (none is
        implemented in this phase); nothing here does it implicitly."""
        settlement = self.env['amazon.settlement.report'].sudo().create({
            'instance_id': self.instance.id, 'settlement_id': 'COD-HISTORICAL-1',
            'settlement_start_date': fields.Datetime.from_string('2026-01-01 00:00:00'),
            'settlement_end_date': fields.Datetime.from_string('2026-01-04 23:59:59'),
            'deposit_date': fields.Datetime.from_string('2026-01-05 00:00:00'),
            'currency_id': self.company.currency_id.id, 'currency_code': self.company.currency_id.name,
            'reported_net_amount': 5.00, 'state': 'imported',
        })
        historical_line = self.env['amazon.settlement.report.line'].sudo().create({
            'report_id': settlement.id, 'line_key': 'HISTORICAL-COD-LINE-1',
            'transaction_type': 'Order', 'amazon_transaction_type_raw': 'Order',
            'amazon_amount_type_raw': 'ItemPrice', 'amount_description': 'COD',
            'amount': 5.00, 'currency_id': self.company.currency_id.id,
            'currency_code': self.company.currency_id.name,
            'normalized_category': 'sale',  # the old, now-known-wrong classification
        })
        settlement.invalidate_recordset()
        self.assertEqual(historical_line.normalized_category, 'sale')


def _baseline_classify(transaction_type, amount_type, description, promotion_id, amount):
    """Verbatim transcription of amazon.settlement.report.line._classify as
    it existed at production commit aca3f3b (before AMAZON-DEV-001 and this
    correction) -- captured via `git show aca3f3b:.../amazon_settlement.py`
    during AMAZON-DEV-001B. Used only as a comparison baseline in
    TestFeeTaxAccountRoutingCorrection; never imported from or called by
    production code."""
    transaction = str(transaction_type or '').strip().lower()
    amount_group = str(amount_type or '').strip().lower()
    detail = str(description or '').strip().lower()
    text = ' '.join((transaction, amount_group, detail))

    if 'reimburse' in text:
        return 'reimbursement', False
    if 'seller reward' in text:
        return ('other_credit' if amount >= 0 else 'other_debit'), False
    if promotion_id or 'promotion' in amount_group or 'promotion' in detail:
        return 'promotion', False
    if 'adjust' in transaction or 'adjust' in amount_group:
        return 'adjustment', False
    if 'advertis' in text:
        return 'amazon_fee', 'advertising'
    fee_evidence = (
        'fee' in amount_group or 'fee' in detail
        or any(token in detail for token in ('commission', 'referral'))
    )
    if fee_evidence:
        if any(token in detail for token in ('commission', 'referral')):
            fee_category = 'referral_commission'
        elif 'storage' in detail or 'storage' in amount_group:
            fee_category = 'storage'
        elif 'refund' in detail:
            fee_category = 'refund_administration'
        elif any(token in detail for token in ('fba', 'fulfillment')):
            fee_category = 'fba_fulfillment'
        elif any(token in detail for token in ('shipping', 'service')):
            fee_category = 'shipping_service'
        else:
            fee_category = 'other_amazon_fee'
        category = 'fba_fee' if fee_category in ('fba_fulfillment', 'storage') else 'amazon_fee'
        return category, fee_category
    if 'refund' in transaction:
        return 'refund', False
    if 'tax' in amount_group or 'tax' in detail:
        return 'tax', False
    if 'shipping' in amount_group or 'shipping' in detail:
        return 'shipping', False
    if any(token in amount_group for token in ('itemprice', 'item price', 'principal')):
        return 'sale', False
    if 'other' in transaction or 'other' in amount_group:
        return ('other_credit' if amount >= 0 else 'other_debit'), False
    return 'unknown', False


@tagged('post_install', '-at_install', 'amazon_fee_tax_routing_correction')
class TestFeeTaxAccountRoutingCorrection(TestShippingAndFeeAccounts):
    """AMAZON-DEV-001B: proves that a 'Tax on fee' row's classification --
    and therefore the account _account_for_line resolves for it -- is
    byte-for-byte identical to what production commit aca3f3b produced,
    across every fee context the task asked to cover. The only change is
    the separate, reporting-only is_fee_tax label, asserted independently.
    """

    # (transaction_type, amount_type, description) for every required context.
    CONTEXTS = {
        'storage': ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee'),
        'fulfillment': ('Order', 'FBAPerUnitFulfillmentFee', 'Tax on fee'),
        'referral_commission': ('Order', 'Commission', 'Tax on fee'),
        'advertising': ('ServiceFee', 'Cost of Advertising', 'Tax on fee'),
        'refund_administration': ('Order', 'Refund Administration Fee', 'Tax on fee'),
        'shipping_service': ('ServiceFee', 'Shipping Label Fee', 'Tax on fee'),
        'generic': ('Order', 'ItemFees', 'Tax on fee'),
        'ambiguous': ('other-transaction', 'other-transaction', 'Tax on fee'),
    }

    def test_01_baseline_vs_candidate_classification_matches_for_every_context(self):
        """Items 1, 3-9: storage, fulfillment, referral, advertising,
        refund-administration, shipping-service, generic and ambiguous fee
        contexts all classify identically to aca3f3b. This is an EMPIRICAL
        comparison against the actual baseline code, not a hand-computed
        expectation."""
        classify = self.env['amazon.settlement.report.line']._classify
        for label, (transaction, amount_type, description) in self.CONTEXTS.items():
            baseline = _baseline_classify(transaction, amount_type, description, False, -1.40)
            candidate = classify(transaction, amount_type, description, False, -1.40)
            self.assertEqual(candidate, baseline, 'mismatch for context %r' % label)

    def test_02_tax_on_storage_fee_with_specific_storage_account_configured(self):
        """Item 1: a specific storage account, once configured, is used --
        exactly as it already was before this correction existed."""
        self.instance.write({'amazon_storage_fee_account_id': self.acc['storage'].id})
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -10.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]
        _settlement, move = self._import_and_book('FEETAX-STORAGE-SPECIFIC')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720022'], -(10.00 + 1.40))  # storage account, both lines
        self.assertNotIn('720005', totals)  # generic FBA fee account unused

    def test_03_tax_on_storage_fee_using_the_existing_fallback_account(self):
        """Item 2: with no specific storage account configured, the tax
        line falls back to amazon_fba_fee_account_id -- the SAME fallback
        every other storage line already uses, not a new one."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -10.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]
        _settlement, move = self._import_and_book('FEETAX-STORAGE-FALLBACK')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720005'], -(10.00 + 1.40))  # generic FBA fee account

    def test_04_tax_on_fulfillment_fee_context(self):
        """Item 3: the fba/fulfillment check (like commission/referral/
        refund/shipping/service, and unlike storage) only ever looks at the
        row's OWN description, never amount_type -- confirmed empirically
        via _baseline_classify in test_01. A Tax-on-fee row's own detail is
        always literally 'tax on fee', which contains none of those tokens,
        so it lands generic regardless of what fee it is textually
        associated with; the real FBAPerUnitFulfillmentFee base line
        (description carries the fee name, matching this file's own
        established fixture convention, e.g. test_03's rows) still correctly
        reaches the FBA fee account, proving the two lines are independent,
        not that the tax line somehow inherits its neighbor's category."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemFees', 'FBAPerUnitFulfillmentFee', -10.00),
            ('Order', 'ItemFees', 'Tax on fee', -0.80),
        ]
        _settlement, move = self._import_and_book('FEETAX-FULFILL')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720005'], -10.00)  # base fulfillment fee: FBA fee account
        self.assertAlmostEqual(totals['720004'], -0.80)   # tax-on-fee: generic fee account

    def test_05_tax_on_referral_commission_context(self):
        """Item 4."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'Commission', 'Tax on fee', -0.60),
        ]
        _settlement, move = self._import_and_book('FEETAX-REFERRAL')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720004'], -0.60)  # generic fee account, per test_01

    def test_06_tax_on_advertising_fee_context(self):
        """Item 5: 'advertis' is matched against transaction+amount_group+
        detail combined, so an advertising-context amount_type routes a
        Tax-on-fee row the same way aca3f3b already routed ANY advertising
        line -- to the advertising fee_category, not a generic bucket."""
        self.instance.write({'amazon_advertising_account_id': self.acc['advertising'].id})
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('ServiceFee', 'Cost of Advertising', 'Tax on fee', -0.90),
        ]
        _settlement, move = self._import_and_book('FEETAX-ADVERTISING')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720023'], -0.90)

    def test_07_tax_on_refund_administration_fee_context(self):
        """Item 6."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'Refund Administration Fee', 'Tax on fee', -0.30),
        ]
        _settlement, move = self._import_and_book('FEETAX-REFUNDADMIN')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720004'], -0.30)  # generic, per test_01

    def test_08_tax_on_shipping_service_fee_context(self):
        """Item 7."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('ServiceFee', 'Shipping Label Fee', 'Tax on fee', -0.40),
        ]
        _settlement, move = self._import_and_book('FEETAX-SHIPSERVICE')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720004'], -0.40)  # generic, per test_01

    def test_09_tax_on_generic_amazon_fee_context(self):
        """Item 8."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemFees', 'Tax on fee', -0.20),
        ]
        _settlement, move = self._import_and_book('FEETAX-GENERIC')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720004'], -0.20)

    def test_10_ambiguous_fee_tax_context_falls_back_safely(self):
        """Item 9: no recognizable fee signal anywhere except the word
        'fee' itself -- falls to the generic bucket, same as aca3f3b,
        never raises and never guesses a specific destination."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(
            classify('other-transaction', 'other-transaction', 'Tax on fee', False, -0.10),
            ('amazon_fee', 'other_amazon_fee'),
        )

    def test_11_positive_and_negative_fee_tax_amounts(self):
        """Item 10: classification does not depend on sign; is_fee_tax is
        equally correct either way."""
        classify = self.env['amazon.settlement.report.line']._classify
        is_fee_tax = self.env['amazon.settlement.report.line']._is_fee_tax_description
        for amount in (-1.40, 1.40):
            self.assertEqual(
                classify('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', False, amount),
                ('fba_fee', 'storage'),
            )
            self.assertTrue(is_fee_tax('Tax on fee'))

    def test_12_reporting_aggregate_amazon_fee_amount_unaffected(self):
        """Item 12: total fees remain consistent with the original
        settlement -- no amount disappears, none is counted twice."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemFees', 'Commission', -15.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -10.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _flat_file('FEETAX-AGG', self.rows), {'reportId': 'R-FEETAX-AGG'})
        settlement = result['settlements']
        self.assertAlmostEqual(settlement.amazon_fee_amount, -(15.00 + 10.00 + 1.40))
        self.assertAlmostEqual(settlement.calculated_net_amount, sum(row[3] for row in self.rows))

    def test_13_balanced_journal_entry_and_unchanged_clearing_total(self):
        """Item 13."""
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -10.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]
        settlement, move = self._import_and_book('FEETAX-BALANCE')
        self.assertAlmostEqual(sum(line.debit - line.credit for line in move.line_ids), 0.0)
        clearing = move.line_ids.filtered(lambda line: line.account_id == self.acc['clearing'])
        self.assertAlmostEqual(clearing.debit - clearing.credit, settlement.reported_net_amount)

    def test_14_existing_vat_inclusive_behavior_is_unaffected(self):
        """Item 16: fee-tax rows are not in TAX_INCLUSIVE_CATEGORIES either
        way (they are amazon_fee/fba_fee, never sale/refund/promotion/
        shipping), so enabling "Amazon Prices Include VAT" changes nothing
        about how they post."""
        self.instance.write({'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0})
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -10.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -1.40),
        ]
        _settlement, move = self._import_and_book('FEETAX-VAT')
        totals = self._amount_by_account(move)
        self.assertAlmostEqual(totals['720002'], 100.00)  # sale still split net of VAT
        self.assertAlmostEqual(totals['720010'], 14.00)   # VAT derived only from the sale
        self.assertAlmostEqual(totals['720005'], -(10.00 + 1.40))  # fee lines posted gross
