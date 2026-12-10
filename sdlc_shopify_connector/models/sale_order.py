"""Shopify traceability on the Odoo sale order.

These fields record what Shopify reports; they never drive accounting.
Payment method/status are stored as opaque informational text only -- this
module does not create invoices, register payments, or post accounting
entries.
"""

from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    shopify_instance_id = fields.Many2one(
        'shopify.instance', string='Shopify Connection', readonly=True, copy=False, index=True,
    )
    shopify_order_id = fields.Char(
        'Shopify Order ID', readonly=True, copy=False, index=True,
    )
    shopify_order_gid = fields.Char('Shopify Order GID', readonly=True, copy=False)
    shopify_order_number = fields.Char('Shopify Order Number', readonly=True, copy=False)

    # Raw platform values, stored as text: Shopify may report a status this
    # module does not know about, and an unknown value must stay visible
    # rather than being rejected or folded onto a nearby one.
    shopify_payment_status = fields.Char(
        'Shopify Payment Status', readonly=True, copy=False,
        help="Shopify's displayFinancialStatus, informational only. Never "
             "used to create an invoice or register a payment.",
    )
    shopify_payment_gateway = fields.Char(
        'Shopify Payment Gateway', readonly=True, copy=False,
        help="Shopify's reported payment gateway name(s), informational "
             "only. A gateway name alone is not proof of a successful "
             "payment -- this module does not act on it.",
    )
    shopify_fulfillment_status = fields.Char(
        'Shopify Fulfillment Status', readonly=True, copy=False,
    )
    shopify_last_event_at = fields.Datetime('Last Shopify Update', readonly=True, copy=False)
    shopify_review_needed = fields.Boolean(
        'Needs Shopify Review', readonly=True, copy=False, index=True,
        help="Set when the Odoo order total did not match the total "
             "Shopify reported, within tolerance.",
    )

    # Defense-in-depth, independent of shopify.order.import.job's own
    # uniqueness constraints: even if a future code path ever created a
    # sale.order for a Shopify order outside the normal job pipeline, the
    # database itself refuses a second one for the same (instance, order id)
    # pair. Both columns are NULL on every normal, non-Shopify order; a plain
    # UNIQUE constraint never restricts those, because SQL treats each NULL
    # as distinct from every other NULL -- only rows where BOTH columns are
    # actually set to the same (instance, order id) pair collide.
    _shopify_order_unique_on_sale_order = models.Constraint(
        'UNIQUE (shopify_instance_id, shopify_order_id)',
        'A sale order for this Shopify order already exists for this connection.',
    )
