"""PROD-005B: persistent record of a historical order's real owner.

Exists solely to make a cross-database cutover's "this order already
belongs to another database" decision durable, auditable, and explicit --
never inferred from a timestamp alone. See
``shopify.order.import.job._resolve_ownership`` for where this is
consulted, and ``shopify.instance.production_cutover_at`` for the
companion timestamp boundary.

Deliberately has no direct connection to any other Odoo database: the
decision of which external order IDs belong elsewhere is recorded here by
an authorized administrator (e.g. from a plain list of IDs already
present in the other database at cutover time), not discovered live.
"""

from odoo import fields, models


class ShopifyOrderOwnershipExclusion(models.Model):
    _name = 'shopify.order.ownership.exclusion'
    _description = 'Shopify Order Ownership Exclusion (Cross-Database Cutover)'
    _order = 'create_date desc'

    instance_id = fields.Many2one(
        'shopify.instance', string='Connection', required=True, index=True,
        ondelete='cascade',
        help="The connection this exclusion applies to. An order id is "
             "only ever excluded for the one connection it is recorded "
             "against -- this has no effect on any other database.",
    )
    company_id = fields.Many2one(related='instance_id.company_id', store=True, index=True)

    shopify_order_id = fields.Char(
        'Shopify Order ID', required=True, index=True,
        help="Shopify's numeric order id (the same value stored on "
             "shopify.order.import.job.shopify_order_id) that this "
             "connection must never import automatically.",
    )
    reason = fields.Text(
        'Exclusion Reason', required=True,
        help="Why this order is excluded on this connection -- e.g. "
             "'Already imported and fulfilled in shopify_dev prior to "
             "the 2026-12-20 production cutover.' Required so the "
             "decision is auditable, not just the fact of the exclusion.",
    )

    _shopify_order_id_unique_per_instance = models.Constraint(
        'UNIQUE (instance_id, shopify_order_id)',
        'This Shopify order is already recorded as excluded for this connection.',
    )
