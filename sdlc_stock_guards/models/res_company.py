from odoo import fields, models


class ResCompany(models.Model):
    _inherit = 'res.company'

    block_negative_stock = fields.Boolean(
        string='Block Negative Stock',
        help='No storable product may go below zero in any internal location of this company.',
    )
    block_zero_cost_moves = fields.Boolean(
        string='Block Zero-Cost Issues',
        help='A storable product with zero cost cannot be sold, consumed, scrapped or used '
             'in manufacturing, unless a written approval is recorded on the product.',
    )
