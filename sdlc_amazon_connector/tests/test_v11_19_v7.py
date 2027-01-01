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


@tagged('post_install', '-at_install', 'amazon_v1119')
class TestV1119OfflineLockSimulation(TransactionCase):
    """Simulation: every Amazon write path is exercised with the network intercepted.

    No real connection is made: requests.* are replaced by a recorder. The
    test passes only if no write request (other than report requests and FBA
    inbound) reaches the (fake) network.
    """

    def test_all_write_paths_never_reach_network(self):
        import json
        from unittest.mock import patch, MagicMock
        instance = self.env['amazon.instance'].create({
            'name': 'Simulation Instance',
            'refresh_token': 'r', 'client_id': 'c', 'client_secret': 's',
            'aws_access_key': 'a', 'aws_secret_key': 'k',
            'seller_id': 'SELLER1', 'marketplace_id': 'A1ZVRGNO5AYLOV',
        })
        product = self.env['product.product'].create({
            'name': 'SIM product', 'default_code': 'SIM-1', 'is_storable': True,
            'list_price': 100.0,
        })
        self.env['amazon.product'].create({
            'instance_id': instance.id, 'name': 'SIM listing', 'sku': 'SIM-SKU-1', 'asin': 'B000000001',
            'odoo_product_id': product.id, 'fulfillment_channel': 'MFN',
        })
        self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': product.id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'inventory_quantity': 5,
        }).action_apply_inventory()
        calls = []

        def fake_response():
            resp = MagicMock()
            resp.status_code = 200
            resp.ok = True
            resp.headers = {}
            resp.text = '{}'
            resp.json.return_value = {}
            return resp

        def recorder(name):
            def _rec(*args, **kwargs):
                if name == 'request':
                    method, url = args[0], args[1]
                else:
                    method, url = name.upper(), args[0] if args else kwargs.get('url')
                calls.append((str(method).upper(), str(url)))
                return fake_response()
            return _rec

        api = AmazonAPI()
        results = []

        def attempt(label, fn):
            before = len(calls)
            try:
                fn()
                outcome = 'no error'
            except UserError as exc:
                outcome = 'BLOCKED: %s' % str(exc.args[0])[:70]
            except Exception as exc:  # business error before any call
                outcome = 'stopped: %s' % type(exc).__name__
            results.append((label, outcome, calls[before:]))

        with patch('requests.request', side_effect=recorder('request')), \
                patch('requests.post', side_effect=recorder('post')), \
                patch('requests.put', side_effect=recorder('put')), \
                patch('requests.get', side_effect=recorder('get')), \
                patch.object(type(instance), '_get_access_token_or_raise', return_value='FAKE'):
            attempt('submit_feed (stock/prices)', lambda: api.submit_feed(instance, 'FAKE', 'JSON_LISTINGS_FEED', '{}', 'application/json'))
            attempt('create_feed_document', lambda: api.create_feed_document(instance, 'FAKE'))
            attempt('upload_feed_document', lambda: api.upload_feed_document('https://s3.example.com/u', b'x'))
            attempt('put_listings_item', lambda: api.put_listings_item(instance, 'FAKE', 'SKU1', {}))
            attempt('patch_listings_item', lambda: api.patch_listings_item(instance, 'FAKE', 'SKU1', {}))
            attempt('create_fulfillment_order (MCF)', lambda: api.create_fulfillment_order(instance, 'FAKE', {}))
            attempt('cancel_fulfillment_order (MCF)', lambda: api.cancel_fulfillment_order(instance, 'FAKE', 'F1'))
            attempt('Export Products button', instance.action_export_all_products)
            attempt('Update Prices button', instance.action_update_prices)
            attempt('Export Stock button', instance.action_export_stock)
            attempt('Full Sync button', instance.action_full_sync)
            attempt('Update FBM status button', instance.action_update_fbm_order_status)
            attempt('cron Export Stock', instance.cron_export_stock)
            attempt('cron Update Prices', instance.cron_update_prices)
            attempt('cron Full Sync', instance.cron_full_sync)
            attempt('cron FBM status', instance.cron_update_fbm_order_status)
            # allowed controls: reports and FBA inbound must still pass
            attempt('ALLOWED create_report', lambda: api.create_report(instance, 'FAKE', 'GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2'))
            attempt('ALLOWED create_inbound_plan', lambda: api.create_inbound_plan(instance, 'FAKE', {}))

        report = []
        bad = []
        for label, outcome, net in results:
            report.append({'path': label, 'result': outcome,
                           'network_calls': ['%s %s' % (m, u.split('amazon.com')[-1][:60]) for m, u in net]})
            if not label.startswith('ALLOWED'):
                for m, u in net:
                    if m != 'GET' and 'api.amazon.com/auth' not in u \
                            and '/reports/' not in u and '/inbound/fba/' not in u:
                        bad.append((label, m, u))
        with open('/tmp/amazon_lock_simulation.json', 'w') as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
        self.assertFalse(bad, 'Write calls reached the network: %s' % bad)
        allowed = {r['path']: r for r in report}
        self.assertTrue(allowed['ALLOWED create_report']['network_calls'])
        self.assertTrue(allowed['ALLOWED create_inbound_plan']['network_calls'])
