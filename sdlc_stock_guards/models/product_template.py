from odoo import _, fields, models
from odoo.exceptions import AccessError


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    sdlc_zero_cost_approval = fields.Char(
        string='Zero-Cost Written Approval',
        copy=False,
        tracking=True,
        help='Who approved issuing this product at zero cost, and the document reference. '
             'Only inventory managers can set it.',
    )

    def write(self, vals):
        if 'sdlc_zero_cost_approval' in vals and not self.env.su \
                and not self.env.user.has_group('stock.group_stock_manager'):
            raise AccessError(_("Only inventory managers can record a zero-cost approval."))
        return super().write(vals)
