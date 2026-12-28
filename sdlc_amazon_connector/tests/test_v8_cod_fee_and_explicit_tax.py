"""AMAZON-V8 Phase 1: merchant fee routing and explicit fee-tax accounting.

Every row shape below was taken from the real instance-2 settlement data in
the production database (the distinct transaction-type / amount-type /
amount-description combinations actually present), not invented -- the
removal fee in particular only carries the word "removal" in its amount-type,
with the generic "Base fee" as its description, which is exactly why it used
to fall through to the generic Amazon fee account.
"""

from odoo import Command
from odoo.tests import tagged

from .test_patch_classification_fees_reserved import TestShippingAndFeeAccounts, _flat_file


@tagged('post_install', '-at_install', 'amazon_v8_fees')
class TestV8FeeRoutingAndExplicitTax(TestShippingAndFeeAccounts):

    def setUp(self):
        super().setUp()
        self.acc['pending_input_vat'] = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '720030', 'name': 'Patch pending input VAT',
            'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.sudo().write({
            'amazon_pending_input_tax_account_id': self.acc['pending_input_vat'].id,
            'amazon_storage_fee_account_id': self.acc['storage'].id,
            'amazon_shipping_service_fee_account_id': self.acc['shipping_service'].id,
            # Mirrors the real ionic configuration: fee VAT accounting is on.
            # The explicit fee-tax routing is gated on this flag, so a test
            # instance that left it off would exercise the pre-V8 path.
            'settlement_fees_include_tax': True,
            'settlement_tax_rate': 14.0,
        })

    def _classify(self, transaction_type, amount_type, description, amount=-10.0):
        return self.env['amazon.settlement.report.line']._classify(
            transaction_type, amount_type, description, False, amount,
        )

    def _book(self, settlement_id, rows):
        result = self.env['amazon.settlement.report'].sudo().with_company(
            self.company
        ).import_flat_file(
            self.instance, _flat_file(settlement_id, rows), {'reportId': 'R-' + settlement_id},
        )
        settlement = result['settlements']
        settlement.sudo().action_create_accounting_entry()
        return settlement

    def _account_of(self, settlement, description):
        line = settlement.line_ids.filtered(lambda l: l.amount_description == description)
        self.assertEqual(len(line), 1, 'expected exactly one %s line' % description)
        return settlement._account_for_line(line)

    # -- Section 2: merchant COD fee and shipping chargeback ---------------

    def test_01_cod_fee_routes_to_fba_fee_account(self):
        """The COD collection fee Amazon bills the merchant is a fulfillment
        charge, so it posts to the FBA fee account, not the generic Amazon
        fee account it previously fell back to."""
        self.assertEqual(
            self._classify('Order', 'ItemFees', 'CODFee'), ('amazon_fee', 'cod_fee'))
        settlement = self._book('V8-01', [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemFees', 'CODFee', -6.85),
        ])
        self.assertEqual(self._account_of(settlement, 'CODFee'), self.acc['fba_fee'])

    def test_02_shipping_chargeback_routes_to_fba_fee_account(self):
        """ShippingChargeback gets its own fee_category rather than reusing
        'shipping_service', so it can reach the FBA fee account without
        dragging a genuine shipping-service fee along with it."""
        self.assertEqual(
            self._classify('Order', 'ItemFees', 'ShippingChargeback'),
            ('amazon_fee', 'shipping_chargeback'))
        settlement = self._book('V8-02', [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('Order', 'ItemFees', 'ShippingChargeback', -13.54),
        ])
        self.assertEqual(
            self._account_of(settlement, 'ShippingChargeback'), self.acc['fba_fee'])

    def test_03_genuine_shipping_service_fee_is_not_moved(self):
        """Regression guard for the change above: a real shipping/service fee
        still resolves to its own configured account."""
        self.assertEqual(
            self._classify('ServiceFee', 'ServiceFee', 'Shipping Label Fee'),
            ('amazon_fee', 'shipping_service'))
        settlement = self._book('V8-03', [
            ('Order', 'ItemPrice', 'Principal', 100.00),
            ('ServiceFee', 'ServiceFee', 'Shipping Label Fee', -7.25),
        ])
        self.assertEqual(
            self._account_of(settlement, 'Shipping Label Fee'), self.acc['shipping_service'])

    def test_04_customer_collected_cod_revenue_is_untouched(self):
        """The customer-collected COD row (ItemPrice/COD) keeps its dedicated
        cod_refund classification and account -- this phase must not disturb
        it, and it is never confused with the merchant-billed CODFee."""
        self.assertEqual(self._classify('Order', 'ItemPrice', 'COD', 6.85), ('cod_refund', False))

    # -- Section 3: explicit "Tax on fee" ---------------------------------

    def test_05_explicit_storage_fee_tax_posts_to_pending_input_vat(self):
        """Amazon's own explicit tax figure is input VAT, not more fee
        expense, so it overrides the fee-category routing -- while the
        underlying fee's category and subtype stay intact for traceability."""
        settlement = self._book('V8-05', [
            ('Order', 'ItemPrice', 'Principal', 500.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -701.16),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -98.16),
        ])
        tax_line = settlement.line_ids.filtered(lambda l: l.amount_description == 'Tax on fee')
        self.assertTrue(tax_line.is_fee_tax)
        self.assertEqual(tax_line.normalized_category, 'fba_fee')
        self.assertEqual(tax_line.fee_category, 'storage')
        self.assertEqual(
            self._account_of(settlement, 'Tax on fee'), self.acc['pending_input_vat'])
        self.assertEqual(self._account_of(settlement, 'Base fee'), self.acc['storage'])

    def test_06_removal_fee_principal_routes_to_removal_account(self):
        """The removal fee principal previously reached the generic Amazon fee
        account: its description is the generic "Base fee" and only its
        amount-type carries the word "removal", so neither the storage nor
        the fba/fulfillment test matched it."""
        self.assertEqual(
            self._classify('FBAFees', 'FBA Removal Order: Return Fee', 'Base fee'),
            ('fba_fee', 'removal'))
        settlement = self._book('V8-06', [
            ('Order', 'ItemPrice', 'Principal', 500.00),
            ('FBAFees', 'FBA Removal Order: Return Fee', 'Base fee', -28.13),
            ('FBAFees', 'FBA Removal Order: Return Fee', 'Tax on fee', -3.96),
        ])
        self.assertEqual(self._account_of(settlement, 'Base fee'), self.acc['storage'])
        self.assertEqual(
            self._account_of(settlement, 'Tax on fee'), self.acc['pending_input_vat'])

    def test_07_removal_is_separable_from_storage(self):
        """Same account, different fee_category: routing them together must
        not make removal indistinguishable from storage in reporting."""
        self.assertEqual(
            self._classify('FBAFees', 'FBA Inventory Storage Fee', 'Base fee'),
            ('fba_fee', 'storage'))
        self.assertEqual(
            self._classify('FBAFees', 'FBA Removal Order: Return Fee', 'Base fee'),
            ('fba_fee', 'removal'))

    def test_08_removal_word_alone_does_not_create_a_fee(self):
        """The removal test lives inside the fee-evidence branch, so a removal
        reimbursement is still a reimbursement."""
        self.assertEqual(
            self._classify('other-transaction', 'FBA Inventory Reimbursement',
                           'REMOVAL_ORDER_LOST', 12.0),
            ('reimbursement', False))

    # -- VAT interaction --------------------------------------------------

    def test_09_explicit_tax_row_is_never_split_again(self):
        """Double-counting guard: a row that already IS the VAT must not have
        VAT extracted from it a second time."""
        self.instance.sudo().write({
            'settlement_fees_include_tax': True, 'settlement_tax_rate': 14.0,
        })
        settlement = self._book('V8-09', [
            ('Order', 'ItemPrice', 'Principal', 500.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -98.16),
        ])
        tax_line = settlement.line_ids.filtered(lambda l: l.amount_description == 'Tax on fee')
        self.assertFalse(settlement._fee_vat_applies(tax_line))

    def test_10_removal_principal_is_not_vat_split(self):
        """Removal carries its own explicit tax row, exactly like storage, so
        splitting the principal as VAT-inclusive would count that VAT twice."""
        self.instance.sudo().write({
            'settlement_fees_include_tax': True, 'settlement_tax_rate': 14.0,
        })
        settlement = self._book('V8-10', [
            ('Order', 'ItemPrice', 'Principal', 500.00),
            ('FBAFees', 'FBA Removal Order: Return Fee', 'Base fee', -28.13),
        ])
        principal = settlement.line_ids.filtered(lambda l: l.amount_description == 'Base fee')
        self.assertFalse(settlement._fee_vat_applies(principal))

    def test_11_cod_fee_and_chargeback_are_vat_inclusive(self):
        """Both merchant-billed charges carry VAT inside the reported amount,
        per the approved treatment. ShippingChargeback was already split this
        way as a 'shipping_service' fee -- that must not regress now that it
        has its own category."""
        self.instance.sudo().write({
            'settlement_fees_include_tax': True, 'settlement_tax_rate': 14.0,
        })
        settlement = self._book('V8-11', [
            ('Order', 'ItemPrice', 'Principal', 500.00),
            ('Order', 'ItemFees', 'CODFee', -6.85),
            ('Order', 'ItemFees', 'ShippingChargeback', -13.54),
        ])
        for description in ('CODFee', 'ShippingChargeback'):
            line = settlement.line_ids.filtered(lambda l: l.amount_description == description)
            self.assertTrue(
                settlement._fee_vat_applies(line),
                '%s should be treated as VAT-inclusive' % description)

    def test_12_instance_without_fee_vat_accounting_keeps_pre_v8_behaviour(self):
        """AMAZON-V8 §9: the new routing must not activate for an instance
        that has not opted into input-VAT accounting. The tax rides along
        with its fee exactly as it did before, so other installations are
        unaffected by this phase.

        Both the flag and the account are cleared together because the model
        constrains the account to be set whenever the flag is on -- an
        instance with fee VAT accounting enabled can never be missing the
        account, so "opted out" is the only state this can describe."""
        self.instance.sudo().write({
            'settlement_fees_include_tax': False,
            'amazon_pending_input_tax_account_id': False,
        })
        settlement = self._book('V8-12', [
            ('Order', 'ItemPrice', 'Principal', 500.00),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Base fee', -701.16),
            ('FBAFees', 'FBA Inventory Storage Fee', 'Tax on fee', -98.16),
        ])
        self.assertTrue(settlement.account_move_id)
        self.assertEqual(self._account_of(settlement, 'Tax on fee'), self.acc['storage'])
        self.assertEqual(self._account_of(settlement, 'Base fee'), self.acc['storage'])
