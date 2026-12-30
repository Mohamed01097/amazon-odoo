from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.sdlc_amazon_connector.models.amazon_api import AmazonAPI


@tagged('post_install', '-at_install', 'amazon_v1119')
class TestV1119ReadOnlyGuard(TransactionCase):
    """Spec v7 item 11: Odoo only reads from Amazon, plus FBA inbound and reports."""

    def test_reads_are_always_allowed(self):
        AmazonAPI._assert_write_allowed('GET', 'https://sellingpartnerapi-eu.amazon.com/orders/2026-01-01/orders')

    def test_report_requests_and_fba_inbound_are_allowed(self):
        AmazonAPI._assert_write_allowed('POST', 'https://x.amazon.com/reports/2021-06-30/reports')
        AmazonAPI._assert_write_allowed('POST', 'https://x.amazon.com/inbound/fba/2024-03-20/inboundPlans')
        AmazonAPI._assert_write_allowed('PUT', 'https://x.amazon.com/inbound/fba/2024-03-20/inboundPlans/1/name')

    def test_every_other_write_is_refused(self):
        for method, url in [
            ('POST', 'https://x.amazon.com/feeds/2021-06-30/feeds'),
            ('POST', 'https://x.amazon.com/feeds/2021-06-30/documents'),
            ('PUT', 'https://x.amazon.com/listings/2021-08-01/items/S1/SKU1'),
            ('PATCH', 'https://x.amazon.com/listings/2021-08-01/items/S1/SKU1'),
            ('POST', 'https://x.amazon.com/fba/outbound/2020-07-01/fulfillmentOrders'),
            ('DELETE', 'https://x.amazon.com/listings/2021-08-01/items/S1/SKU1'),
        ]:
            with self.assertRaises(UserError, msg='%s %s' % (method, url)):
                AmazonAPI._assert_write_allowed(method, url)

    def test_feed_upload_is_refused_before_any_network_call(self):
        with self.assertRaises(UserError):
            AmazonAPI().upload_feed_document('https://s3.example.com/up', b'x')

    def test_push_prices_button_cannot_reach_amazon(self):
        instance = self.env['amazon.instance'].search([], limit=1)
        if not instance:
            return
        with self.assertRaises(UserError):
            AmazonAPI().submit_feed(instance, 'token', 'JSON_LISTINGS_FEED', '{}', 'application/json')


from odoo import Command  # noqa: E402

from .test_v9_event_matching_and_reset import V9Case  # noqa: E402


@tagged('post_install', '-at_install', 'amazon_v1120_grids')
class TestV1120TaxGrids(V9Case):
    """Spec v7 item 5: tax grids on settlement sales lines, nowhere else."""

    def setUp(self):
        super().setUp()
        self.tag_base = self.env['account.account.tag'].sudo().create({
            'name': '+V7 base', 'applicability': 'taxes', 'country_id': self.company.country_id.id or False,
        })
        self.tag_tax = self.env['account.account.tag'].sudo().create({
            'name': '+V7 tax', 'applicability': 'taxes', 'country_id': self.company.country_id.id or False,
        })
        group = self.env['account.tax.group'].sudo().create({
            'name': 'V7 VAT group', 'company_id': self.company.id,
            'country_id': self.company.country_id.id or self.env.ref('base.eg').id,
        })
        self.tax = self.env['account.tax'].sudo().create({
            'name': 'V7 VAT 14', 'tax_group_id': group.id, 'amount': 14.0, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'company_id': self.company.id,
            'price_include_override': 'tax_included',
            'invoice_repartition_line_ids': [
                Command.create({'repartition_type': 'base', 'tag_ids': [Command.set([self.tag_base.id])]}),
                Command.create({'repartition_type': 'tax', 'tag_ids': [Command.set([self.tag_tax.id])]}),
            ],
        })
        self.instance.write({
            'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0,
            'amazon_sales_tax_id': self.tax.id,
        })

    def _entry(self, sid):
        settlement = self._import_settlement(sid, [
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'Principal', 'amount': 114.00},
            {'transaction-type': 'Order', 'amount-type': 'ItemFees',
             'amount-description': 'Commission', 'amount': -15.00},
        ])
        settlement.sudo().action_create_accounting_entry()
        return settlement._all_moves().line_ids

    def test_01_off_by_default_no_tags(self):
        lines = self._entry('V7-G1')
        self.assertFalse(lines.mapped('tax_tag_ids'))

    def test_02_enabled_tags_revenue_base_and_vat_line_only(self):
        self.instance.settlement_apply_tax_grids = True
        lines = self._entry('V7-G2')
        vat = lines.filtered(lambda l: l.account_id == self.acc['tax'])
        self.assertTrue(vat)
        self.assertEqual(vat.tax_tag_ids, self.tag_tax)
        tagged_base = lines.filtered(lambda l: self.tag_base in l.tax_tag_ids)
        self.assertTrue(tagged_base)
        self.assertNotIn(self.acc['tax'], tagged_base.account_id)
        # fee lines and the clearing line never carry grids
        self.assertFalse((lines - vat - tagged_base).mapped('tax_tag_ids'))
        self.assertAlmostEqual(sum(lines.mapped('debit')), sum(lines.mapped('credit')), places=2)
