from odoo import Command, fields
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
