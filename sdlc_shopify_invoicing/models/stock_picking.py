from odoo import models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def write(self, vals):
        res = super().write(vals)
        # 'bosta_delivered_at' exists only when the Bosta connector is installed.
        if vals.get('bosta_delivered_at'):
            self._shopify_delivery_hook(vals)
        return res

    def _shopify_delivery_hook(self, vals):
        for picking in self:
            order = picking.sale_id
            if order and order.shopify_instance_id.auto_draft_invoice_on_delivery:
                order._shopify_create_draft_invoice(delivered_at=vals['bosta_delivered_at'])
