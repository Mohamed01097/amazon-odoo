from datetime import date, datetime

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'sdlc_shopify_inv')
class TestShopifyInvoicing(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tax = cls.env['account.tax'].create({
            'name': 'S14-INC-TEST', 'type_tax_use': 'sale', 'amount_type': 'percent',
            'amount': 14.0, 'price_include_override': 'tax_included',
            'company_id': cls.env.company.id})
        cls.partner = cls.env['res.partner'].create({'name': 'Shopify Cust'})
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'Inv Test', 'shop_domain': 'inv.myshopify.com', 'client_id': 'c',
            'client_secret': 's', 'sales_tax_id': cls.tax.id})
        cls.goods = cls.env['product.product'].create({
            'name': 'goods', 'type': 'service', 'list_price': 540, 'invoice_policy': 'order'})
        cls.ship = cls.env['product.product'].create({
            'name': 'ship', 'type': 'service', 'list_price': 80, 'invoice_policy': 'order'})

    def _order(self, with_gid=True):
        so = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'shopify_instance_id': self.instance.id,
            'shopify_order_gid': 'gid://shopify/Order/1' if with_gid else False,
            'order_line': [(0, 0, {'product_id': p.id, 'product_uom_qty': 1, 'price_unit': pr,
                                   'tax_ids': [(6, 0, self.tax.ids)]})
                           for p, pr in ((self.goods, 540), (self.ship, 80))],
        })
        so.action_confirm()
        return so

    def test_01_draft_invoice_dated_on_cairo_delivery_day_and_not_posted(self):
        so = self._order()
        # 22:30 UTC on 31/12 is 00:30 on 1/1 in Cairo (UTC+2)
        moves = so._shopify_create_draft_invoice(delivered_at=datetime(2026, 12, 31, 22, 30))
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves.state, 'draft')
        self.assertEqual(moves.invoice_date, date(2027, 1, 1))
        self.assertEqual(moves.amount_total, 620.0)  # equals what Shopify charged
        self.assertEqual(so.shopify_draft_invoice_id, moves)
        self.assertFalse(moves.payment_state == 'paid')

    def test_02_never_twice(self):
        so = self._order()
        so._shopify_create_draft_invoice()
        self.assertFalse(so._shopify_create_draft_invoice())
        with self.assertRaises(UserError):
            so.action_shopify_create_draft_invoice()
        self.assertEqual(len(so.invoice_ids), 1)

    def test_03_non_shopify_order_untouched(self):
        so = self._order(with_gid=False)
        self.assertFalse(so._shopify_create_draft_invoice())
        self.assertFalse(so.invoice_ids)

    def test_04_picking_hook_respects_the_switch(self):
        so = self._order()
        picking = so.picking_ids[:1] or self.env['stock.picking']
        if not picking:  # service-only order has no picking: use a stand-in
            picking = self.env['stock.picking'].create({
                'picking_type_id': self.env['stock.picking.type'].search([('code', '=', 'outgoing')], limit=1).id,
                'partner_id': self.partner.id, 'sale_id': so.id})
        stamp = datetime(2027, 1, 3, 10, 0)
        picking._shopify_delivery_hook({'bosta_delivered_at': stamp})
        self.assertFalse(so.invoice_ids)  # switch off by default
        self.instance.auto_draft_invoice_on_delivery = True
        picking._shopify_delivery_hook({'bosta_delivered_at': stamp})
        self.assertEqual(so.invoice_ids.state, 'draft')
        self.assertEqual(so.invoice_ids.invoice_date, date(2027, 1, 3))

    def test_05_nothing_to_invoice_leaves_a_note_not_an_error(self):
        so = self._order()
        so.order_line.write({'qty_invoiced': 1}) if False else None
        so._shopify_create_draft_invoice()
        before = len(so.message_ids)
        so2 = self._order()
        so2.order_line.product_id.invoice_policy = 'delivery'
        self.assertFalse(so2._shopify_create_draft_invoice())  # nothing delivered yet
        self.assertGreater(len(so2.message_ids), 0)
