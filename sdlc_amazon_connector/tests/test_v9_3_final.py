"""AMAZON-V9.3: multi-quantity Date Range rows, the instance form's analytic
widget contract, and the Date Range menu entry."""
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
