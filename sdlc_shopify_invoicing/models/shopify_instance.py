from odoo import fields, models


class ShopifyInstance(models.Model):
    _inherit = 'shopify.instance'

    auto_draft_invoice_on_delivery = fields.Boolean(
        string='Draft Invoice on Delivery',
        default=False,
        help="When the customer receives a Shopify order, create a DRAFT customer "
             "invoice dated on the delivery day. Never posted automatically, and no "
             "payment is ever registered.",
    )
