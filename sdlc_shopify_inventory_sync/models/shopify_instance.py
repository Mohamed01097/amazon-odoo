"""Inventory-synchronization configuration on ``shopify.instance``.

``default_warehouse_id`` (order import's destination warehouse) is left
completely untouched -- inventory sync is configured independently via
``inventory_source_location_ids``, an explicit, exact set of leaf
``stock.location`` records, never a warehouse reference that could later be
recursively expanded into a location's own non-sellable children (Amazon
FBA sub-locations, if ever installed in the same database, are real
children of a warehouse's own stock location -- see
``shopify.inventory.mapping._compute_free_to_use`` for why that recursion
is deliberately never used).
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class ShopifyInstance(models.Model):
    _inherit = 'shopify.instance'

    inventory_sync_enabled = fields.Boolean(
        'Enable Inventory Sync', default=False,
        help="Master gate for publishing Odoo's Free to Use quantity to "
             "Shopify for this connection. Disabled by default. Even when "
             "enabled, nothing is actually published while Dry Run Mode is "
             "also on.",
    )
    inventory_sync_dry_run = fields.Boolean(
        'Dry Run Mode', default=True,
        help="Independent of 'Enable Inventory Sync' -- the whole pipeline "
             "runs for real (stock hook, queue, mapping resolution) except "
             "the final Shopify call, which is replaced by a logged preview. "
             "Two separate flags, deliberately never one combined switch, so "
             "enabling sync can never silently also mean 'and publish'.",
    )
    inventory_source_location_ids = fields.Many2many(
        'stock.location', string='Source Stock Locations',
        domain="[('usage', '=', 'internal'), ('company_id', '=', company_id)]",
        help="The exact internal locations summed for this connection's "
             "published quantity. Never expanded to child locations -- list "
             "every leaf location that is genuinely sellable stock. A "
             "warehouse's other internal sub-locations (e.g. an Amazon FBA "
             "sellable/reserved/unsellable bucket, if ever present in this "
             "database) are simply never counted unless explicitly added "
             "here.",
    )
    inventory_location_id = fields.Many2one(
        'shopify.inventory.location', string='Shopify Destination Location',
        domain="[('instance_id', '=', id)]",
        help="The single Shopify location this connection publishes "
             "quantities to. Chosen from a list fetched from Shopify -- "
             "never typed in by hand.",
    )
    inventory_sync_debounce_seconds = fields.Integer(
        'Debounce Window (seconds)', default=5,
        help="A product with rapid successive stock changes is published "
             "once, after this many quiet seconds -- not once per change. "
             "QA-006: lowered from 30s to 5s -- this window is pure added "
             "latency on every sync with no safety role (it only coalesces "
             "bursts), so it is the one delay this module can shrink "
             "unconditionally. Keep it well above zero: a value of 0 would "
             "re-trigger a live Shopify read/mutation attempt for every "
             "single stock.quant write in a multi-line transaction instead "
             "of coalescing them into one.",
    )
    inventory_sync_max_debounce_seconds = fields.Integer(
        'Maximum Debounce (seconds)', default=120,
        help="Ceiling on the debounce window above: continuous stock churn "
             "cannot postpone synchronization past this many seconds from "
             "the first unsynced change.",
    )
    inventory_sync_defer_minutes = fields.Integer(
        'Safety Defer (minutes)', default=5,
        help="How long to wait before re-attempting a publish that was "
             "deferred because a Shopify order import was still pending for "
             "this connection (see the delayed-order safety gate).",
    )
    inventory_sync_import_freshness_minutes = fields.Integer(
        'Order Import Freshness Threshold (minutes)', default=10,
        help="If the missed-order recovery checkpoint is older than this, "
             "an inventory-quantity increase is treated as unsafe to publish "
             "until recovery has run again -- there could be an unimported "
             "order this connection does not know about yet.",
    )
    inventory_sync_paused = fields.Boolean(
        'Inventory Publishing Paused', default=False,
        help="Operator kill-switch: when set, no publish call is made "
             "regardless of the other flags, but the rest of the pipeline "
             "(calculation, mapping, queue) keeps running so nothing is "
             "lost -- pending work simply accumulates as 'deferred' until "
             "unpaused.",
    )
    last_inventory_reconciliation_at = fields.Datetime(
        'Last Reconciliation', readonly=True, copy=False,
    )

    inventory_mapping_ids = fields.One2many('shopify.inventory.mapping', 'instance_id', string='Inventory Mappings')
    inventory_location_ids = fields.One2many('shopify.inventory.location', 'instance_id', string='Cached Shopify Locations')
    inventory_mapping_count = fields.Integer(compute='_compute_inventory_counts')
    inventory_pending_count = fields.Integer(compute='_compute_inventory_counts')
    inventory_deferred_count = fields.Integer(compute='_compute_inventory_counts')
    inventory_failed_count = fields.Integer(compute='_compute_inventory_counts')
    inventory_needs_review_count = fields.Integer(compute='_compute_inventory_counts')

    def _compute_inventory_counts(self):
        Mapping = self.env['shopify.inventory.mapping']
        for instance in self:
            instance.inventory_mapping_count = Mapping.search_count([('instance_id', '=', instance.id)])
            instance.inventory_pending_count = Mapping.search_count([('instance_id', '=', instance.id), ('queue_state', '=', 'pending')])
            instance.inventory_deferred_count = Mapping.search_count([('instance_id', '=', instance.id), ('queue_state', '=', 'deferred')])
            instance.inventory_failed_count = Mapping.search_count([('instance_id', '=', instance.id), ('queue_state', '=', 'failed')])
            instance.inventory_needs_review_count = Mapping.search_count([('instance_id', '=', instance.id), ('requires_admin_review', '=', True)])

    @api.constrains('inventory_sync_enabled', 'inventory_source_location_ids', 'inventory_location_id')
    def _check_inventory_sync_requires_configuration(self):
        for instance in self:
            if instance.inventory_sync_enabled and not instance.inventory_source_location_ids:
                raise ValidationError(_(
                    "Set at least one Source Stock Location before enabling inventory sync for %s.",
                    instance.name,
                ))
            if instance.inventory_sync_enabled and not instance.inventory_location_id:
                raise ValidationError(_(
                    "Set a Shopify Destination Location before enabling inventory sync for %s.",
                    instance.name,
                ))

    @api.constrains('company_id', 'inventory_source_location_ids')
    def _check_inventory_source_locations_company(self):
        for instance in self:
            bad = instance.inventory_source_location_ids.filtered(
                lambda loc: loc.company_id and loc.company_id != instance.company_id
            )
            if bad:
                raise ValidationError(_(
                    "Source Stock Locations must belong to the Shopify connection's own company (%s). "
                    "Offending location(s): %(locs)s.",
                    instance.company_id.name, locs=', '.join(bad.mapped('display_name')),
                ))

    def write(self, vals):
        """Changing the destination location invalidates every existing
        mapping's location-specific synchronization state (SHOPIFY-INV-003):
        a resolved inventory-item GID, "tracked" status, last-pushed
        quantity, last-observed quantity, and any in-flight idempotency
        attempt were all established against the OLD location and must
        never be trusted against a new one.
        """
        changing_location = 'inventory_location_id' in vals
        old_location_by_instance = {}
        if changing_location:
            for instance in self:
                old_location_by_instance[instance.id] = instance.inventory_location_id.id
        result = super().write(vals)
        if changing_location:
            Mapping = self.env['shopify.inventory.mapping'].sudo()
            for instance in self:
                if old_location_by_instance.get(instance.id) != instance.inventory_location_id.id:
                    stale = Mapping.search([('instance_id', '=', instance.id)])
                    if stale:
                        stale.write({
                            'mapping_state': 'unmapped',
                            'resolved_location_id': False,
                            'shopify_inventory_item_gid': False,
                            'shopify_variant_gid': False,
                            'shopify_item_tracked': False,
                            'last_pushed_quantity': False,
                            'last_pushed_at': False,
                            'last_observed_quantity': False,
                            'last_observed_at': False,
                            'idempotency_pending': False,
                            'current_idempotency_key': False,
                            'current_idempotency_payload_hash': False,
                            'queue_state': 'idle',
                            'mapping_error_message': _("Destination location changed; re-resolve before publishing again."),
                        })
        return result

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_fetch_shopify_locations(self):
        self.ensure_one()
        log = self.env['shopify.sync.log'].log_start(self, 'inventory_mapping_resolve', source=self)
        try:
            locations = self.env['shopify.inventory.location']._fetch_for_instance(self)
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised for the UI
            log.log_fail(str(exc), error_category='api')
            raise UserError(_("Could not fetch Shopify locations: %s", exc)) from exc
        log.log_success(_("Fetched %(count)s Shopify location(s).", count=len(locations)))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Shopify Locations"),
                'message': _("Fetched %(count)s location(s).", count=len(locations)),
                'type': 'success',
            },
        }

    def action_resolve_inventory_mappings(self):
        """Create/refresh a mapping row for every product with a SKU that
        is currently sellable for this company -- never auto-creating a
        Shopify-side product or variant, only resolving an existing one.
        """
        self.ensure_one()
        Product = self.env['product.product']
        Mapping = self.env['shopify.inventory.mapping']
        products = Product.search([
            ('default_code', '!=', False),
            ('company_id', 'in', (self.company_id.id, False)),
            ('sale_ok', '=', True),
        ])
        resolved = 0
        errors = 0
        for product in products:
            mapping = Mapping._get_or_create(self, product)
            try:
                mapping.action_resolve_mapping()
                if mapping.mapping_state == 'active':
                    resolved += 1
                else:
                    errors += 1
            except Exception:  # noqa: BLE001 - per-product; one bad SKU must not stop the rest
                _logger.exception("Could not resolve Shopify inventory mapping for product %s", product.id)
                errors += 1
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Inventory Mapping Resolution"),
                'message': _("Resolved %(ok)s mapping(s); %(err)s need attention.", ok=resolved, err=errors),
                'type': 'success' if not errors else 'warning',
            },
        }

    def action_preview_inventory_sync(self):
        """Read-only: compute, for every mapped product, what WOULD be
        published, without ever calling the publish mutation. Safe to run
        at any time regardless of the enabled/dry-run flags.
        """
        self.ensure_one()
        for mapping in self.inventory_mapping_ids:
            mapping._preview()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Inventory Sync Preview"),
            'res_model': 'shopify.inventory.mapping',
            'view_mode': 'list,form',
            'domain': [('instance_id', '=', self.id)],
        }

    def action_pause_inventory_publishing(self):
        self.write({'inventory_sync_paused': True})

    def action_resume_inventory_publishing(self):
        self.write({'inventory_sync_paused': False})
