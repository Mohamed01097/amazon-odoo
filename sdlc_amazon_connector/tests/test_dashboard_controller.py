from datetime import date, timedelta
from types import SimpleNamespace

from odoo import fields
from odoo.tests import TransactionCase, tagged

from ..controllers import dashboard_controller as dashboard_controller_module
from ..controllers.dashboard_controller import AmazonDashboardController


@tagged('post_install', '-at_install', 'amazon_dashboard_controller')
class TestAmazonDashboardController(TransactionCase):
    """Dashboard currency reporting, cancelled-order revenue exclusion, and
    the >90-day daily_sales windowing bug."""

    def setUp(self):
        super().setUp()
        self.currency_egp = self.env['res.currency'].sudo().with_context(active_test=False).search([
            ('name', '=', 'EGP'),
        ], limit=1)
        self.currency_egp.active = True
        self.company = self.env['res.company'].sudo().create({
            'name': 'Dashboard Test Company', 'currency_id': self.currency_egp.id,
        })
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Dashboard Test Instance', 'company_id': self.company.id,
            'seller_id': 'DASHBOARD-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU',
            'region': 'eu', 'refresh_token': 'mock-refresh',
            'client_id': 'mock-client', 'client_secret': 'mock-secret',
        })
        self.controller = AmazonDashboardController()

    def _order(self, days_ago, total, status='Shipped', ref=None):
        return self.env['amazon.sale.order'].sudo().create({
            'instance_id': self.instance.id,
            'amazon_order_ref': ref or ('ORDER-%s-%s' % (days_ago, status)),
            'purchase_date': fields.Datetime.now() - timedelta(days=days_ago),
            'order_total': total, 'order_status': status,
            'currency_id': self.currency_egp.id,
        })

    def _call(self, **kwargs):
        # unittest.mock.patch introspects the original object on __enter__,
        # which raises on werkzeug's unbound request LocalProxy outside a
        # real HTTP request. Swap the module attribute directly instead.
        original_request = dashboard_controller_module.request
        dashboard_controller_module.request = SimpleNamespace(env=self.env)
        try:
            return self.controller.dashboard_data(instance_id=self.instance.id, **kwargs)
        finally:
            dashboard_controller_module.request = original_request

    def test_currency_reflects_instance_company_not_hardcoded_inr(self):
        data = self._call()
        self.assertEqual(data['currency']['name'], 'EGP')
        self.assertNotEqual((data['currency']['symbol'] or '').lower(), 'inr')

    def test_cancelled_orders_excluded_from_revenue_but_still_counted(self):
        self._order(1, 100, status='Shipped')
        self._order(1, 500, status='Canceled')
        data = self._call(date_range='30')
        self.assertEqual(data['kpis']['revenue_period'], 100)
        self.assertEqual(data['kpis']['orders_period'], 2)
        self.assertEqual(data['kpis']['cancelled_orders'], 1)

    def test_daily_sales_shows_most_recent_days_for_long_period(self):
        # Regression: for a period longer than 90 days, the old offset
        # (days - 1 - i) showed the OLDEST 90 days of the range instead of
        # the most recent, silently dropping everything close to today.
        self._order(10, 50, status='Shipped')
        data = self._call(date_range='180')
        daily = data['charts']['daily_sales']
        self.assertEqual(len(daily), 90)
        dates = [d['date'] for d in daily]
        ten_days_ago = (date.today() - timedelta(days=10)).isoformat()
        self.assertIn(ten_days_ago, dates)
        self.assertEqual(dates[-1], date.today().isoformat())

    def test_daily_sales_revenue_excludes_cancelled(self):
        self._order(2, 75, status='Shipped')
        self._order(2, 300, status='Canceled', ref='ORDER-CANCEL-DAILY')
        data = self._call(date_range='30')
        two_days_ago = (date.today() - timedelta(days=2)).isoformat()
        day_entry = next(d for d in data['charts']['daily_sales'] if d['date'] == two_days_ago)
        self.assertEqual(day_entry['revenue'], 75)
        self.assertEqual(day_entry['orders'], 2)
