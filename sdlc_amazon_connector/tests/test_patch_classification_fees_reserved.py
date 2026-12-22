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
