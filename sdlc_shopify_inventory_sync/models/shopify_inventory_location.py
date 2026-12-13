"""Cache of a Shopify connection's own locations.

Populated only by an explicit fetch action -- never typed in by hand, and
never auto-created implicitly -- so a destination location GID can always
be traced back to a real Shopify API response.
"""
import logging

from odoo import api, fields, models

from .shopify_inventory_api import INVENTORY_LOCATIONS_QUERY

_logger = logging.getLogger(__name__)

MAX_LOCATION_PAGES = 20


class ShopifyInventoryLocation(models.Model):
    _name = 'shopify.inventory.location'
    _description = 'Shopify Location (cached)'
    _order = 'name'

    instance_id = fields.Many2one(
        'shopify.instance', string='Connection', required=True, index=True, ondelete='cascade',
    )
    company_id = fields.Many2one(related='instance_id.company_id', store=True, index=True)
    shopify_location_gid = fields.Char('Shopify Location GID', required=True)
    name = fields.Char(required=True)
    is_active_on_shopify = fields.Boolean('Active on Shopify')
    fulfills_online_orders = fields.Boolean('Fulfills Online Orders')
    last_synced_at = fields.Datetime(readonly=True)

    _shopify_location_unique_per_instance = models.Constraint(
        'UNIQUE (instance_id, shopify_location_gid)',
        'This Shopify location is already cached for this connection.',
    )

    @api.model
    def _fetch_for_instance(self, instance):
        """Replace the cached location list for ``instance`` with a fresh
        read from Shopify. Read-only against Shopify -- a plain query, no
        mutation, no side effect on the Shopify side.
        """
        instance.ensure_one()
        seen_gids = []
        after = None
        for _page in range(MAX_LOCATION_PAGES):
            data = instance._graphql(INVENTORY_LOCATIONS_QUERY, {'after': after})
            connection = (data or {}).get('locations') or {}
            nodes = connection.get('nodes') or []
            now = fields.Datetime.now()
            for node in nodes:
                gid = node.get('id')
                if not gid:
                    continue
                seen_gids.append(gid)
                existing = self.search([
                    ('instance_id', '=', instance.id),
                    ('shopify_location_gid', '=', gid),
                ], limit=1)
                vals = {
                    'instance_id': instance.id,
                    'shopify_location_gid': gid,
                    'name': node.get('name') or gid,
                    'is_active_on_shopify': bool(node.get('isActive')),
                    'fulfills_online_orders': bool(node.get('fulfillsOnlineOrders')),
                    'last_synced_at': now,
                }
                if existing:
                    existing.write(vals)
                else:
                    self.create(vals)
            page_info = connection.get('pageInfo') or {}
            if not page_info.get('hasNextPage'):
                break
            after = page_info.get('endCursor')
            if not after:
                break
        return self.search([('instance_id', '=', instance.id), ('shopify_location_gid', 'in', seen_gids)])
