from odoo import _, api, models
from odoo.exceptions import ValidationError
from odoo.tools import float_compare


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    @api.constrains('quantity')
    def _check_sdlc_no_negative_stock(self):
        for quant in self:
            if not quant.company_id.block_negative_stock:
                continue
            if quant.location_id.usage != 'internal' or not quant.product_id.is_storable:
                continue
            rounding = quant.product_id.uom_id.rounding
            if float_compare(quant.quantity, 0.0, precision_rounding=rounding) < 0:
                raise ValidationError(_(
                    "Negative stock is not allowed: %(product)s would be %(qty)s in %(location)s. "
                    "Receive or count the stock first.",
                    product=quant.product_id.display_name,
                    qty=quant.quantity,
                    location=quant.location_id.complete_name,
                ))
