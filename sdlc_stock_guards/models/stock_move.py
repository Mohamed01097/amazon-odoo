from odoo import _, models
from odoo.exceptions import UserError
from odoo.tools import float_compare

ISSUE_USAGES = ('customer', 'production', 'inventory')


class StockMove(models.Model):
    _inherit = 'stock.move'

    def _sdlc_is_costed_issue(self):
        self.ensure_one()
        return (
            self.company_id.block_zero_cost_moves
            and self.product_id.is_storable
            and not self.is_inventory
            and self.location_id.usage == 'internal'
            and self.location_dest_id.usage in ISSUE_USAGES
        )

    def _action_done(self, cancel_backorder=False):
        for move in self:
            if not move._sdlc_is_costed_issue():
                continue
            product = move.product_id.with_company(move.company_id)
            if product.product_tmpl_id.sdlc_zero_cost_approval:
                continue
            if float_compare(product.standard_price, 0.0, precision_digits=6) <= 0:
                raise UserError(_(
                    "Zero cost: %(product)s has no cost, so it cannot be issued (sale, consumption, "
                    "scrap or manufacturing). Enter the cost or record a written approval on the product.",
                    product=product.display_name,
                ))
        return super()._action_done(cancel_backorder=cancel_backorder)
