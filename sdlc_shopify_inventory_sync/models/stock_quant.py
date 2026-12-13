"""The single generic stock-change detection point for inventory sync.

Deliberately NOT a set of hooks scattered across Amazon/Bosta/Wix-specific
code. Reservation (``_action_assign``), delivery/receipt/transfer
validation (``_action_done``), and cancellation/unreservation
(``_do_unreserve``) all terminate in ``stock.quant``'s own
``_update_available_quantity``/``_update_reserved_quantity``, which in turn
call plain ORM ``write()``/``create()`` -- confirmed directly from Odoo 19
core source before writing this file. The one known bypass is
``stock.quant._merge_quants`` (a raw-SQL concurrency-dedup path); the
periodic reconciliation cron (``shopify.inventory.mapping.cron_reconcile``)
is the mitigation for that gap, not a second hook here.
"""
import logging

from odoo import api, models

_logger = logging.getLogger(__name__)


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    def write(self, vals):
        touched = self.browse(self.ids) if ({'quantity', 'reserved_quantity'} & vals.keys()) else self.browse()
        pairs = {(q.product_id.id, q.location_id.id) for q in touched} if touched else set()
        result = super().write(vals)
        if pairs:
            self.env['stock.quant']._shopify_enqueue_inventory_sync(pairs, 'stock_quant_write')
        return result

    @api.model_create_multi
    def create(self, vals_list):
        quants = super().create(vals_list)
        pairs = {(q.product_id.id, q.location_id.id) for q in quants}
        if pairs:
            quants._shopify_enqueue_inventory_sync(pairs, 'stock_quant_create')
        return quants

    def unlink(self):
        pairs = {(q.product_id.id, q.location_id.id) for q in self}
        result = super().unlink()
        if pairs:
            self.env['stock.quant']._shopify_enqueue_inventory_sync(pairs, 'stock_quant_unlink')
        return result

    def _shopify_enqueue_inventory_sync(self, pairs, trigger_source):
        """``pairs`` is a set of ``(product_id, location_id)`` tuples. Only
        quants at a location some enabled connection has explicitly listed
        in ``inventory_source_location_ids`` matter -- everything else
        (a different company's stock, a transit/customer/vendor location,
        an Amazon FBA sub-location nobody configured here) is skipped by
        this single query, with no per-connector awareness required.
        """
        if not pairs:
            return
        location_ids = {loc_id for _p, loc_id in pairs}
        Instance = self.env['shopify.instance'].sudo()
        instances = Instance.search([
            ('inventory_sync_enabled', '=', True),
            ('inventory_source_location_ids', 'in', list(location_ids)),
        ])
        if not instances:
            return
        Mapping = self.env['shopify.inventory.mapping'].sudo()
        Product = self.env['product.product'].sudo()
        for instance in instances:
            matching_locations = set(instance.inventory_source_location_ids.ids)
            product_ids = {p for p, loc_id in pairs if loc_id in matching_locations}
            if not product_ids:
                continue
            for product in Product.browse(product_ids):
                mapping = Mapping._get_or_create(instance, product)
                mapping._mark_dirty(trigger_source)
