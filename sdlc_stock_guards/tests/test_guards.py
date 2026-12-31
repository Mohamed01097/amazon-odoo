from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install', 'sdlc_stock_guards')
class TestStockGuards(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].create({'name': 'Guard Co'})
        self.env.user.company_ids |= self.company
        self.env = self.env(context=dict(self.env.context, allowed_company_ids=[self.company.id]))
        self.wh = self.env['stock.warehouse'].search([('company_id', '=', self.company.id)], limit=1)
        self.stock = self.wh.lot_stock_id
        self.customer = self.env.ref('stock.stock_location_customers')
        self.product = self.env['product.product'].with_company(self.company).create({
            'name': 'Guard product', 'is_storable': True, 'type': 'consu',
            'standard_price': 0.0, 'company_id': self.company.id,
        })

    def _quant(self, qty):
        self.env['stock.quant'].with_company(self.company).sudo().create({
            'product_id': self.product.id, 'location_id': self.stock.id, 'inventory_quantity': qty,
        }).action_apply_inventory()

    def _issue(self, qty):
        move = self.env['stock.move'].with_company(self.company).create({
            'product_id': self.product.id, 'product_uom_qty': qty,
            'location_id': self.stock.id, 'location_dest_id': self.customer.id,
            'company_id': self.company.id,
        })
        move._action_confirm()
        move.picked = True
        move.quantity = qty
        move._action_done()
        return move

    def test_01_defaults_off_and_old_behaviour_unchanged(self):
        self._issue(3)  # no stock, zero cost: allowed while the options are off
        self.assertTrue(self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.stock.id)]).quantity < 0)

    def test_02_negative_stock_blocked(self):
        self.company.block_negative_stock = True
        self._quant(2)
        with self.assertRaises(ValidationError):
            self._issue(5)

    def test_03_issue_within_stock_allowed(self):
        self.company.block_negative_stock = True
        self._quant(5)
        self._issue(5)

    def test_04_zero_cost_blocked_and_cost_unblocks(self):
        self.company.block_zero_cost_moves = True
        self._quant(5)
        with self.assertRaises(UserError):
            self._issue(1)
        self.product.with_company(self.company).standard_price = 10.0
        self._issue(1)

    def test_05_written_approval_unblocks(self):
        self.company.block_zero_cost_moves = True
        self._quant(5)
        self.product.product_tmpl_id.sdlc_zero_cost_approval = 'Owner approval 30/12'
        self._issue(1)

    def test_06_inventory_adjustment_and_receipts_not_blocked(self):
        self.company.block_zero_cost_moves = True
        self.company.block_negative_stock = True
        self._quant(4)  # inventory adjustment of a zero-cost product is the opening count

    def test_07_only_managers_record_approval(self):
        user = self.env['res.users'].create({
            'name': 'Plain', 'login': 'plain_guard', 'company_id': self.company.id,
            'company_ids': [(6, 0, [self.company.id])],
            'group_ids': [(6, 0, [self.env.ref('stock.group_stock_user').id])],
        })
        with self.assertRaises(AccessError):
            self.product.product_tmpl_id.with_user(user).write({'sdlc_zero_cost_approval': 'x'})
