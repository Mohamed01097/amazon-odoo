"""The per (connection, product) inventory-sync unit: mapping, queue state,
and compare-and-swap/idempotency bookkeeping all live on one row.

Why one model instead of a separate mapping table plus a separate job
queue table: the two previously-separate concepts collapse onto the same
natural key -- ``(instance_id, product_id)`` -- and keeping them on one row
makes "at most one pending unit of work per product" a real, enforced
database unique constraint (the row already has to be unique on that key
for mapping purposes alone) instead of a search-then-create race between
two tables. Serialization per connection+inventory-item+destination is
therefore automatic: there is only ever one row to lock.

A separate ``shopify.sync.log`` entry is still written for every actual
publish/preview/resolve attempt, so history is never lost even though the
"current pending work" state is a single mutable row.

SHOPIFY-INV-003 safety model, replacing the SHOPIFY-INV-002 version:

- Every real publish -- the first one for a mapping included -- starts
  with a live read of Shopify's own current quantity and always passes
  that observed value as ``changeFromQuantity``. ``null`` is never sent to
  the live mutation any more (see ``_process_one``/``_read_live_shopify_quantity``).
- The published quantity is compared against that LIVE observed value,
  never only against our own locally-cached ``last_pushed_quantity`` --
  that cache can be stale in exactly the way a delayed Shopify webhook
  makes dangerous (see the module-level example in ``_process_one``'s
  docstring below).
- An increase relative to the live-observed value always triggers the
  *existing* missed-order recovery sweep (``shopify.instance.
  _recover_missed_orders``, unmodified, just called from here) before
  ever being allowed through -- never on a passive checkpoint-age check
  alone, and never released from a deferral purely because time passed.
- Ownership of a claimed row is tracked by a fresh ``processing_token``
  per claim; every write-back after the (lock-free) network call is a
  conditional UPDATE guarded by that token, so a worker whose lease
  already expired and was reclaimed by someone else can never clobber
  newer state with a late-arriving result.
- An uncertain prior mutation (``idempotency_pending``) is always resolved
  first, with its ORIGINAL stored key and payload, before any fresh
  recompute is even considered -- a stock change that happens while a
  result is uncertain schedules more work, it never jumps the queue.
"""
import hashlib
import json
import logging
import time
import uuid
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import config

from .shopify_inventory_api import (
    CHANGE_FROM_QUANTITY_STALE,
    IDEMPOTENCY_CONCURRENT_REQUEST,
    IDEMPOTENCY_KEY_PARAMETER_MISMATCH,
    IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED,
    INVENTORY_LEVEL_QUERY,
    INVENTORY_SET_QUANTITIES_MUTATION,
    PRODUCT_VARIANT_BY_BARCODE_QUERY,
    PRODUCT_VARIANT_BY_SKU_QUERY,
    raise_for_user_errors,
)
from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError

_logger = logging.getLogger(__name__)

MAX_RETRY_COUNT = 5
RETRY_BACKOFF_BASE_MINUTES = 2
PROCESSING_LEASE_SECONDS = 120  # a crashed worker's claim expires after this
RECOVERY_LOOKBACK_HOURS = 48
RECOVERY_PAGE_SIZE = 50


class ShopifyInventoryMapping(models.Model):
    _name = 'shopify.inventory.mapping'
    _description = 'Shopify Inventory Mapping and Sync State'
    _order = 'write_date desc, id desc'

    # QA-003: an explicit, code-level kill switch for scoping live
    # processing (both the live read AND the publish mutation -- not just
    # the write) down to one or a few named SKUs during a controlled live
    # test. Unset (the default, and the state this must always return to
    # outside of such a test) means NO restriction -- normal production
    # behaviour for every mapping, unchanged. Deliberately a system
    # parameter rather than a per-mapping field or a UI selection: it is
    # checked unconditionally at the top of _process_one, before ANY other
    # mapping on the SAME instance can reach a live call, regardless of
    # how that other mapping became pending (stock hook, reconciliation
    # drift, a manual button) -- a manual UI selection alone could never
    # offer that guarantee, since nothing stops the cron from also picking
    # up a different, unrelated pending mapping in the same run.
    _ALLOWLIST_PARAM = 'sdlc_shopify_inventory_sync.live_publish_allowlist_skus'

    def _allowlist_permits_live_processing(self):
        self.ensure_one()
        raw = self.env['ir.config_parameter'].sudo().get_param(self._ALLOWLIST_PARAM)
        if not raw:
            return True  # unset: no restriction, normal behaviour
        allowed = {s.strip() for s in raw.split(',') if s.strip()}
        return (self.product_id.default_code or '') in allowed

    # QA-005: a SEPARATE, fail-CLOSED test-isolation gate for a controlled
    # live test, deliberately distinct from the QA-003 allowlist above
    # (which fails OPEN when unset -- correct for normal production, wrong
    # for a live test where "nothing configured" must mean "nothing may
    # publish," not "everything may"). Off by default (no param set), so
    # normal/future production operation is completely unaffected -- this
    # only restricts anything once a test operator explicitly turns it on.
    _TEST_ISOLATION_MODE_PARAM = 'sdlc_shopify_inventory_sync.test_isolation_mode'
    _TEST_ISOLATION_ALLOWLIST_PARAM = 'sdlc_shopify_inventory_sync.test_isolation_allowlist'

    def _test_isolation_permits_live_processing(self, instance):
        """Checked at every live-mutation boundary (_process_one, manual
        retry, pending-mutation recovery, reconciliation) -- never relies
        on SKU alone: the exact Shopify inventory item GID and destination
        location GID must also match, so a mapping that happens to share a
        SKU string with the allowed one but resolves to a different
        Shopify variant/location is still blocked.
        """
        self.ensure_one()
        IParam = self.env['ir.config_parameter'].sudo()
        if not IParam.get_param(self._TEST_ISOLATION_MODE_PARAM):
            return True  # test isolation mode not in use -- no restriction
        raw = IParam.get_param(self._TEST_ISOLATION_ALLOWLIST_PARAM)
        if not raw:
            return False  # fail CLOSED: mode on, nothing configured
        try:
            allowed = json.loads(raw)
        except (TypeError, ValueError):
            return False  # fail CLOSED: malformed configuration
        location_gid = (
            instance.inventory_location_id.shopify_location_gid
            if instance.inventory_location_id else False
        )
        return bool(
            allowed.get('sku') and allowed.get('item_gid') and allowed.get('location_gid')
            and allowed.get('sku') == (self.product_id.default_code or '')
            and allowed.get('item_gid') == self.shopify_inventory_item_gid
            and allowed.get('location_gid') == location_gid
        )

    instance_id = fields.Many2one('shopify.instance', string='Connection', required=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='instance_id.company_id', store=True, index=True)
    product_id = fields.Many2one('product.product', string='Product', required=True, index=True, ondelete='cascade', check_company=True)
    product_barcode = fields.Char(related='product_id.barcode', string='Barcode', readonly=True)
    active = fields.Boolean(default=True)

    # -- Shopify-side identity, resolved live, never typed in -----------
    shopify_sku = fields.Char(readonly=True)
    shopify_variant_gid = fields.Char('Shopify Variant GID', readonly=True)
    shopify_inventory_item_gid = fields.Char('Shopify Inventory Item GID', readonly=True)
    shopify_item_tracked = fields.Boolean('Tracked on Shopify', readonly=True)
    resolved_location_id = fields.Many2one(
        'shopify.inventory.location', readonly=True,
        help="The destination location this mapping was resolved/validated against. If "
             "the connection's destination location changes, this mapping's "
             "location-specific state is invalidated (see shopify.instance.write).",
    )
    mapping_state = fields.Selection([
        ('unmapped', 'Not Yet Resolved'),
        ('active', 'Active'),
        ('error', 'Error'),
    ], default='unmapped', required=True, index=True)
    mapping_error_message = fields.Text(readonly=True)

    # -- Queue / dirty-state tracking ------------------------------------
    queue_state = fields.Selection([
        ('idle', 'Idle'),
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('previewed', 'Previewed'),
        ('deferred', 'Deferred'),
        ('failed', 'Failed'),
        ('done', 'Done'),
    ], default='idle', required=True, index=True)
    generation = fields.Integer(default=0, help="Bumped on every relevant stock change; used to detect a change that happened mid-processing.")
    claimed_generation = fields.Integer(help="Generation captured at claim time, compared again just before publishing.")
    processing_token = fields.Char(
        readonly=True,
        help="Fresh random value set on every claim. All write-backs after the "
             "(lock-free) network call are conditional on this token still matching, "
             "so a worker whose lease expired and was reclaimed by someone else can "
             "never overwrite newer state with a late result.",
    )
    next_run_at = fields.Datetime(index=True)
    first_dirty_at = fields.Datetime(help="When this row first became pending since it was last settled -- bounds the debounce window.")
    retry_count = fields.Integer(default=0)
    last_queue_error = fields.Text(readonly=True)
    trigger_source = fields.Char(readonly=True)
    last_safety_status = fields.Char(readonly=True, help="Short machine-readable outcome of the last processing attempt, for the preview list.")
    requires_admin_review = fields.Boolean(
        readonly=True, default=False,
        help="SHOPIFY-INV-004: set when an increase was withheld because Shopify's "
             "quantity dropped below what Odoo expects and a fresh missed-order "
             "recovery sweep found no unresolved job that explains it. A clean sweep "
             "is NOT treated as proof every recent Shopify order is already visible "
             "through the orders() query -- it only proves no CURRENTLY KNOWN order is "
             "unresolved. This flag can only be cleared by an authorized administrator "
             "action (action_mark_reconciled_by_admin), never automatically and never "
             "merely because a retry timeout elapsed.",
    )
    admin_review_reason = fields.Text(readonly=True)

    # -- Increase approval (QA-005) ---------------------------------------
    # The exact discrepancy an admin was shown when requires_admin_review
    # was set -- snapshotted here so action_approve_increase() can persist
    # an approval scoped to PRECISELY what was reviewed, never a vague
    # "whatever this mapping wants now" at approval time.
    pending_review_observed_quantity = fields.Integer(readonly=True)
    pending_review_proposed_quantity = fields.Integer(readonly=True)
    pending_review_generation = fields.Integer(readonly=True)
    pending_review_item_gid = fields.Char(readonly=True)
    pending_review_location_gid = fields.Char(readonly=True)

    # A persisted authorization to publish ONE specific, exact discrepancy.
    # Checked (never trusted blindly) against the CURRENT live-observed
    # quantity, current generation, and current item/location GIDs every
    # time -- any drift on any one of these invalidates it automatically,
    # it is never a standing "trust this mapping" flag. Consumed (cleared)
    # the moment it is used to start a mutation, so it can never silently
    # authorize a second, different discrepancy later.
    approved_increase_observed_quantity = fields.Integer(readonly=True)
    approved_increase_proposed_quantity = fields.Integer(readonly=True)
    approved_increase_generation = fields.Integer(readonly=True)
    approved_increase_item_gid = fields.Char(readonly=True)
    approved_increase_location_gid = fields.Char(readonly=True)
    approved_increase_by = fields.Many2one('res.users', readonly=True)
    approved_increase_at = fields.Datetime(readonly=True)

    # -- Compare-and-swap / idempotency -----------------------------------
    current_idempotency_key = fields.Char(readonly=True)
    current_idempotency_payload_hash = fields.Char(readonly=True)
    idempotency_pending = fields.Boolean(
        default=False, readonly=True,
        help="True from the moment a mutation is sent until its outcome is known "
             "for certain (success, or a definite rejection). While True, the exact "
             "same key and payload (pending_quantity/pending_change_from_quantity) "
             "must be resent before anything else is attempted for this mapping.",
    )
    pending_quantity = fields.Integer(readonly=True)
    pending_change_from_quantity = fields.Integer(readonly=True)
    pending_generation = fields.Integer(
        readonly=True,
        help="Generation captured at the moment this uncertain mutation was SENT -- "
             "deliberately distinct from claimed_generation, which is reset on every "
             "claim (including the reclaim that resolves this very mutation) and so "
             "cannot by itself reveal a stock change that happened before that reclaim. "
             "Comparing the current generation against this field, after resolving, is "
             "what correctly schedules follow-up work for a change that occurred while "
             "the result was uncertain -- it never lets that change be silently dropped.",
    )

    # -- Audit trail of the last computation/publish ---------------------
    computed_on_hand = fields.Integer(readonly=True)
    computed_reserved = fields.Integer(readonly=True)
    computed_free_to_use = fields.Integer(readonly=True)
    last_pushed_quantity = fields.Integer(readonly=True)
    last_pushed_at = fields.Datetime(readonly=True)
    last_observed_quantity = fields.Integer(
        readonly=True, help="Shopify's own available quantity, as of the last live read -- "
                             "NOT the same thing as Last Pushed Quantity.",
    )
    last_observed_at = fields.Datetime(readonly=True)

    # -- Performance instrumentation (QA-006) -----------------------------
    processing_started_at = fields.Datetime(
        readonly=True, help="Set when a worker claims this row; cleared once "
                             "the attempt reaches done/deferred/failed.",
    )
    last_sync_duration_seconds = fields.Float(
        readonly=True, help="Wall-clock seconds from first_dirty_at (the "
                             "committed stock change) to the most recent "
                             "done/deferred/failed outcome for this row.",
    )

    _shopify_inventory_mapping_unique = models.Constraint(
        'UNIQUE (instance_id, product_id)',
        'A Shopify inventory mapping already exists for this product on this connection.',
    )

    @api.constrains('shopify_inventory_item_gid', 'mapping_state', 'instance_id')
    def _check_no_cross_instance_conflict(self):
        """Two instances pointed at the same real Shopify store/location
        must never both believe they own publishing for the same
        inventory item -- that would let them race each other with
        neither aware of the other.
        """
        for mapping in self:
            if mapping.mapping_state != 'active' or not mapping.shopify_inventory_item_gid:
                continue
            instance = mapping.instance_id
            if not instance.inventory_location_id:
                continue
            conflicting = self.search([
                ('id', '!=', mapping.id),
                ('mapping_state', '=', 'active'),
                ('shopify_inventory_item_gid', '=', mapping.shopify_inventory_item_gid),
                ('instance_id.shop_domain', '=', instance.shop_domain),
                ('instance_id.inventory_location_id.shopify_location_gid', '=', instance.inventory_location_id.shopify_location_gid),
            ], limit=1)
            if conflicting:
                raise ValidationError(_(
                    "Shopify inventory item %(item)s at location %(loc)s on store %(shop)s is "
                    "already actively mapped by another connection (%(other)s). Two connections "
                    "must never both publish to the same real inventory item and location.",
                    item=mapping.shopify_inventory_item_gid,
                    loc=instance.inventory_location_id.shopify_location_gid,
                    shop=instance.shop_domain, other=conflicting.instance_id.name,
                ))

    def _safe_commit(self):
        """Commit now, EXCEPT under Odoo's own test runner, which patches
        ``cr.commit`` to raise (TransactionCase relies on nothing ever
        really committing, so it can roll back cleanly between tests).
        Production crons are never run under ``test_enable`` -- this never
        weakens the real lock-release behaviour, it only keeps the test
        suite able to exercise the same code without a broken cursor.
        """
        if not config['test_enable']:
            self.env.cr.commit()

    def _duration_since_dirty_seconds(self):
        """QA-006: wall-clock seconds from the committed stock change that
        made this row dirty to right now. Returns 0.0 if first_dirty_at is
        unset (e.g. a row processed before ever being marked dirty, such
        as the very first dry-run preview)."""
        self.ensure_one()
        if not self.first_dirty_at:
            return 0.0
        return (fields.Datetime.now() - self.first_dirty_at).total_seconds()

    def _guarded_write(self, vals):
        """Write-back that is a silent no-op if this worker's claim has
        since been superseded (its processing lease expired and another
        worker reclaimed the row) -- a stale, late-arriving result can
        never overwrite newer state. Falls back to a plain write when no
        token is set yet (e.g. the very first "disabled -> idle" check,
        before any claim has happened).
        """
        self.ensure_one()
        if not vals:
            return True
        if not self.processing_token:
            self.write(vals)
            return True
        set_clause = ", ".join(f"{k} = %s" for k in vals)
        self.env.cr.execute(
            f"UPDATE shopify_inventory_mapping SET {set_clause} WHERE id = %s AND processing_token = %s",  # noqa: S608 - keys are our own field names, not user input
            list(vals.values()) + [self.id, self.processing_token],
        )
        affected = self.env.cr.rowcount
        self.invalidate_recordset(list(vals.keys()))
        return affected > 0

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------

    @api.model
    def _get_or_create(self, instance, product):
        mapping = self.search([('instance_id', '=', instance.id), ('product_id', '=', product.id)], limit=1)
        if not mapping:
            mapping = self.create({'instance_id': instance.id, 'product_id': product.id})
        return mapping

    def action_resolve_mapping(self):
        """Live SKU-then-barcode lookup against Shopify. Never creates a
        Shopify product or variant, never activates inventory tracking or
        a location, and never guesses on an ambiguous or conflicting
        identifier -- mirrors the base connector's own SKU/barcode
        resolution principles (SHOPIFY-004), just in the Odoo-to-Shopify
        direction.
        """
        self.ensure_one()
        instance = self.instance_id
        if not instance.inventory_location_id:
            self.write({'mapping_state': 'error', 'mapping_error_message': _("No Shopify destination location configured.")})
            return self

        sku = (self.product_id.default_code or '').strip()
        barcode = (self.product_id.barcode or '').strip()
        if not sku and not barcode:
            self.write({'mapping_state': 'error', 'mapping_error_message': _("Product has neither a SKU nor a barcode.")})
            return self

        if sku and not barcode:
            # Owner-approved SKU fallback (UNIFIED-005), mirrored from the
            # base connector's order-import direction: with no barcode of
            # its own to query Shopify with, this product can only ever be
            # resolved by SKU -- there is no barcode-side lookup to
            # conflict with, so whatever Shopify variant the SKU alone
            # uniquely resolves to below is trusted, even if some other
            # unrelated Shopify variant happens to carry a barcode matching
            # a different Odoo product. Logged here for traceability.
            _logger.info(
                "Inventory mapping %s: product id %s (SKU %s) has no "
                "barcode configured; resolving via SKU alone against "
                "Shopify (owner-approved SKU fallback rule, UNIFIED-005).",
                self.id, self.product_id.id, sku,
            )

        log = self.env['shopify.sync.log'].log_start(instance, 'inventory_mapping_resolve', source=self)
        location_gid = instance.inventory_location_id.shopify_location_gid

        sku_match = None
        if sku:
            sku_match = self._lookup_variant(instance, PRODUCT_VARIANT_BY_SKU_QUERY, f"sku:'{sku}'", location_gid, log,
                                              expect_field='sku', expect_value=sku)
            if sku_match == 'api_error':
                return self

        barcode_match = None
        if barcode:
            barcode_match = self._lookup_variant(instance, PRODUCT_VARIANT_BY_BARCODE_QUERY, f"barcode:'{barcode}'", location_gid, log,
                                                  expect_field='barcode', expect_value=barcode)
            if barcode_match == 'api_error':
                return self

        resolved = self._reconcile_sku_and_barcode_matches(sku_match, barcode_match, sku, barcode, log)
        if resolved is None:
            return self  # already written an error state by the helper above

        variant, item_gid, tracked, location_active = resolved
        if not tracked:
            self.write({'mapping_state': 'error', 'mapping_error_message': _("Inventory tracking is disabled for this Shopify variant.")})
            log.log_fail("Inventory tracking disabled.", error_category='mapping')
            return self
        if not location_active:
            self.write({'mapping_state': 'error', 'mapping_error_message': _(
                "This Shopify inventory item is not activated at the configured destination location.")})
            log.log_fail("Inventory item not activated at destination location.", error_category='mapping')
            return self

        self.write({
            'shopify_sku': variant.get('sku') or sku or False,
            'shopify_variant_gid': variant.get('id'),
            'shopify_inventory_item_gid': item_gid,
            'shopify_item_tracked': tracked,
            'resolved_location_id': instance.inventory_location_id.id,
            'mapping_state': 'active',
            'mapping_error_message': False,
        })
        log.log_success(_("Resolved to inventory item %s.", item_gid))
        return self

    @staticmethod
    def _extract_first_barcode(variant):
        """SHOPIFY-INV-004: ``ProductVariant.barcode`` (singular, scalar)
        does not exist in the live 2026-10 schema -- confirmed by live
        ``__type`` introspection against ``shopify_dev``. It was replaced
        by ``barcodes(first: N) { nodes { value } }``, a connection. The
        base connector (``sdlc_shopify_connector``) already made this same
        correction for the opposite (Shopify -> Odoo) direction; this
        mirrors it rather than re-querying a field that would fail live.
        """
        nodes = ((variant or {}).get('barcodes') or {}).get('nodes') or []
        for node in nodes:
            value = (node or {}).get('value')
            if value:
                return value
        return None

    def _lookup_variant(self, instance, query, query_string, location_gid, log, expect_field, expect_value):
        """Returns a list of exact-matching variant dicts, or the sentinel
        string ``'api_error'`` (and writes the error state) on failure.
        """
        try:
            data = instance._graphql(query, {'query': query_string, 'locationId': location_gid})
        except ShopifyAPIError as exc:
            self.write({'mapping_state': 'error', 'mapping_error_message': str(exc)})
            log.log_fail(str(exc), error_category='api')
            return 'api_error'
        nodes = ((data or {}).get('productVariants') or {}).get('nodes') or []
        if expect_field == 'barcode':
            return [n for n in nodes if (self._extract_first_barcode(n) or '').strip() == expect_value]
        return [n for n in nodes if (n.get(expect_field) or '').strip() == expect_value]

    def _reconcile_sku_and_barcode_matches(self, sku_matches, barcode_matches, sku, barcode, log):
        """Implements the same decision table as the base connector's
        order-import product resolution, just for this direction:
        - both present and both resolve to the SAME item -> that item.
        - both present, resolve to DIFFERENT items -> conflict, blocked.
        - only one identifier present/matching -> that unique match.
        - anything ambiguous (0 or >1 matches with nothing to
          disambiguate) -> blocked, never guessed.
        Returns (variant, item_gid, tracked, location_active) or None
        (having already written the error state) on any blocked case.
        """
        def _item_gid(variant):
            return ((variant or {}).get('inventoryItem') or {}).get('id')

        if sku_matches is not None and barcode_matches is not None:
            sku_gids = {_item_gid(v) for v in sku_matches if _item_gid(v)}
            barcode_gids = {_item_gid(v) for v in barcode_matches if _item_gid(v)}
            if len(sku_gids) == 1 and sku_gids == barcode_gids:
                variant = sku_matches[0]
            elif sku_gids and barcode_gids and sku_gids != barcode_gids:
                self.write({'mapping_state': 'error', 'mapping_error_message': _(
                    "SKU '%(sku)s' and barcode '%(barcode)s' resolve to different Shopify variants.",
                    sku=sku, barcode=barcode)})
                log.log_fail("Conflicting SKU/barcode identifiers.", error_category='mapping')
                return None
            elif len(sku_gids) == 1:
                variant = sku_matches[0]
            elif len(barcode_gids) == 1:
                variant = barcode_matches[0]
            else:
                self.write({'mapping_state': 'error', 'mapping_error_message': _("Ambiguous or missing identifiers; cannot resolve.")})
                log.log_fail("Ambiguous SKU and barcode.", error_category='mapping')
                return None
        else:
            matches = sku_matches if sku_matches is not None else barcode_matches
            identifier = sku if sku_matches is not None else barcode
            if not matches:
                self.write({'mapping_state': 'error', 'mapping_error_message': _(
                    "No Shopify variant matching '%s' was found.", identifier)})
                log.log_fail(f"No match for '{identifier}'.", error_category='mapping')
                return None
            if len(matches) > 1:
                self.write({'mapping_state': 'error', 'mapping_error_message': _(
                    "Multiple Shopify variants match '%s'; cannot resolve unambiguously.", identifier)})
                log.log_fail(f"Ambiguous match for '{identifier}': {len(matches)} variants.", error_category='mapping')
                return None
            variant = matches[0]

        inventory_item = variant.get('inventoryItem') or {}
        item_gid = inventory_item.get('id')
        if not item_gid:
            self.write({'mapping_state': 'error', 'mapping_error_message': _("Shopify variant has no inventory item.")})
            log.log_fail("No inventoryItem.id.", error_category='mapping')
            return None
        tracked = bool(inventory_item.get('tracked'))
        level = inventory_item.get('inventoryLevel')
        location_active = bool(level and level.get('isActive'))
        return variant, item_gid, tracked, location_active

    # ------------------------------------------------------------------
    # Free to Use calculation (exact locations only, never recursive)
    # ------------------------------------------------------------------

    def _compute_free_to_use(self):
        """On Hand - Reserved, summed over the connection's exact,
        configured source locations only -- a plain equality filter on
        ``location_id``, never a ``child_of``/recursive expansion. This is
        what keeps a non-sellable sub-location (an Amazon FBA bucket, a
        damaged-stock bin, a transit location, ...) out of the published
        number with zero Amazon/Bosta/Wix-specific code: such a location's
        quants simply never match unless an admin explicitly lists it.
        """
        self.ensure_one()
        instance = self.instance_id
        location_ids = instance.inventory_source_location_ids.ids
        if not location_ids:
            return 0, 0, 0
        quants = self.env['stock.quant'].sudo().search([
            ('product_id', '=', self.product_id.id),
            ('location_id', 'in', location_ids),
            ('company_id', '=', instance.company_id.id),
        ])
        on_hand = sum(quants.mapped('quantity'))
        reserved = sum(quants.mapped('reserved_quantity'))
        free = on_hand - reserved
        return on_hand, reserved, free

    def _integer_quantity_or_raise(self, raw_free_to_use):
        self.ensure_one()
        uom = self.product_id.uom_id
        if uom.rounding and uom.rounding < 1 and not float(raw_free_to_use).is_integer():
            raise ValueError(_(
                "Product %(name)s has a fractional unit of measure (%(uom)s); "
                "inventory sync requires an integer-compatible UoM.",
                name=self.product_id.display_name, uom=uom.name,
            ))
        clamped = max(0, raw_free_to_use)
        if clamped != raw_free_to_use:
            _logger.warning(
                "Shopify inventory sync: clamped negative free-to-use (%s) to 0 for product %s on instance %s.",
                raw_free_to_use, self.product_id.id, self.instance_id.id,
            )
        return int(round(clamped))

    # ------------------------------------------------------------------
    # Enqueue (called from the stock.quant hook)
    # ------------------------------------------------------------------

    def _mark_dirty(self, trigger_source):
        """Atomic, race-safe re-arm: a plain UPDATE, not a read-modify-write,
        so two concurrent stock operations touching the same product can
        never lose one another's bump.

        QA-006: ``next_run_at`` is now capped against ``first_dirty_at +
        max_debounce_seconds`` -- previously that field existed but was
        never read anywhere, so continuous stock churn on one product
        could re-arm the debounce window forever and postpone
        synchronization indefinitely. Also schedules an ``ir.cron``
        trigger (see ``_schedule_cron_wakeup``) so a worker that is
        already asleep does not have to wait for its own ~60s poll floor
        once this row is actually ready to be claimed.
        """
        self.ensure_one()
        instance = self.instance_id
        now = fields.Datetime.now()
        debounce_until = now + timedelta(seconds=instance.inventory_sync_debounce_seconds)
        self.env.cr.execute("""
            UPDATE shopify_inventory_mapping
               SET generation = generation + 1,
                   queue_state = 'pending',
                   first_dirty_at = COALESCE(
                       CASE WHEN queue_state IN ('pending', 'processing') THEN first_dirty_at END,
                       %(now)s
                   ),
                   next_run_at = LEAST(
                       %(debounce_until)s,
                       COALESCE(
                           CASE WHEN queue_state IN ('pending', 'processing') THEN first_dirty_at END,
                           %(now)s
                       ) + %(max_debounce)s * INTERVAL '1 second'
                   ),
                   trigger_source = %(trigger_source)s
             WHERE id = %(id)s
         RETURNING next_run_at
        """, {
            'now': now, 'debounce_until': debounce_until,
            'max_debounce': instance.inventory_sync_max_debounce_seconds,
            'trigger_source': trigger_source, 'id': self.id,
        })
        (next_run_at,) = self.env.cr.fetchone()
        self.invalidate_recordset(['generation', 'queue_state', 'next_run_at', 'first_dirty_at', 'trigger_source'])
        self._schedule_cron_wakeup(next_run_at)

    def _schedule_cron_wakeup(self, next_run_at):
        """QA-006: request an ``ir.cron`` wakeup for this connection's
        processing cron instead of relying solely on its own ~60-second
        poll floor (Odoo's cron worker thread blocks in a 60s `select()`
        and only wakes early on a Postgres NOTIFY -- see
        ``odoo/service/server.py::cron_thread``). Scheduled via
        ``cr.postcommit`` so a rolled-back stock change never fires a
        wakeup for work that no longer exists, and deduplicated per
        transaction so N quant writes in one picking don't create N
        trigger rows for the same two timestamps.

        Two timestamps are requested: ``now`` (gets an immediate NOTIFY if
        the debounce window is already effectively zero) and
        ``next_run_at`` (the actual debounce-elapse moment -- does not
        itself get an immediate NOTIFY per Odoo core's own
        ``_trigger_list``, but still registers so a worker woken by ANY
        other activity on this database after that moment will find this
        job ready). This does not guarantee sub-minute latency by itself
        on a contended, single-cron-thread server -- see this change's
        own documentation for the measured, honest limitation.

        QA-006B: the callback body is wrapped in try/except. ``Cursor.
        commit()`` (odoo/sql_db.py) calls ``self.postcommit.run()``
        UNWRAPPED as its last step -- an exception here would propagate
        out of ``commit()`` itself, making an otherwise fully-successful,
        already-durably-committed stock transaction look like it failed
        to whatever code called ``.commit()``. Scheduling this wakeup is
        a pure latency optimization with a working fallback (the
        periodic cron); it must never be allowed to turn a real business
        transaction's success into an apparent failure.
        """
        cron = self.env.ref(
            'sdlc_shopify_inventory_sync.cron_shopify_process_inventory_sync_jobs',
            raise_if_not_found=False,
        )
        if not cron:
            return
        key = '_shopify_inventory_sync_cron_wakeup_scheduled'
        if self.env.cr.postcommit.data.get(key):
            return
        self.env.cr.postcommit.data[key] = True

        def _fire():
            try:
                cron.sudo()._trigger(at=[fields.Datetime.now(), next_run_at])
            except Exception:  # noqa: BLE001 - see docstring: must never fail the caller's commit
                _logger.exception(
                    "Shopify inventory sync: failed to schedule a cron wakeup trigger; "
                    "the periodic cron fallback will still pick this row up."
                )

        self.env.cr.postcommit.add(_fire)

    # ------------------------------------------------------------------
    # Cron: claim
    # ------------------------------------------------------------------

    @api.model
    def cron_process_pending(self, limit=50):
        """Claim eligible rows, release the lock immediately (never held
        across a Shopify network call), then process each one.

        A row already ``processing`` whose lease (``next_run_at``, reused
        as the lease deadline while claimed) has expired is reclaimed here
        too -- that is the crash-recovery path for an abandoned worker.
        Reclaiming assigns a FRESH ``processing_token``, so a very late
        write-back from the original, presumed-dead worker will find its
        old token no longer matches and silently do nothing (see
        ``_guarded_write``) rather than clobber whatever the new claim
        produces.
        """
        now = fields.Datetime.now()
        lease_until = now + timedelta(seconds=PROCESSING_LEASE_SECONDS)
        self.env.flush_all()
        self.env.cr.execute("""
            WITH claimable AS (
                SELECT id FROM shopify_inventory_mapping
                 WHERE (
                        queue_state = 'pending'
                        AND (next_run_at IS NULL OR next_run_at <= %(now)s)
                    ) OR (
                        queue_state = 'processing'
                        AND next_run_at IS NOT NULL AND next_run_at <= %(now)s
                    )
                 ORDER BY COALESCE(next_run_at, now())
                 FOR UPDATE SKIP LOCKED
                 LIMIT %(limit)s
            )
            UPDATE shopify_inventory_mapping m
               SET queue_state = 'processing',
                   claimed_generation = m.generation,
                   processing_token = md5(random()::text || clock_timestamp()::text),
                   next_run_at = %(lease_until)s,
                   processing_started_at = %(now)s
             WHERE m.id IN (SELECT id FROM claimable)
         RETURNING m.id
        """, {'now': now, 'lease_until': lease_until, 'limit': limit})
        job_ids = [row[0] for row in self.env.cr.fetchall()]
        if job_ids:
            # The claim above is raw SQL -- the ORM's field cache for these
            # ids must be dropped, or a field already cached earlier in
            # this environment would keep returning its pre-claim value.
            self.browse(job_ids).invalidate_recordset([
                'queue_state', 'claimed_generation', 'generation', 'next_run_at',
                'processing_token', 'processing_started_at',
            ])
        self._safe_commit()  # release the row locks before any network call
        if not job_ids:
            return False
        for mapping in self.browse(job_ids):
            # QA-007: two explicitly separate phases, each in its OWN
            # savepoint, with a real durable commit happening strictly
            # BETWEEN them (never inside either). Phase 1 only ever
            # writes local Odoo state (never calls Shopify); phase 2 is
            # the one that may call Shopify and must start from a
            # transaction with no open savepoint, since the durable
            # pre-call commit phase 1 may have just performed would
            # otherwise silently invalidate it (see
            # ``_prepare_idempotent_attempt``'s docstring for the exact
            # mechanism and how this was reproduced with real,
            # non-mocked Postgres commits).
            to_send = None
            try:
                with self.env.cr.savepoint():
                    to_send = mapping._process_one()
            except Exception as exc:  # noqa: BLE001 - recorded on the mapping, loop continues
                _logger.exception("Shopify inventory sync job failed for mapping %s (phase 1)", mapping.id)
                mapping._mark_failed(str(exc))
                mapping._safe_commit()
                continue
            mapping._safe_commit()  # durably persist phase 1's result -- no savepoint is open here

            if to_send:
                idempotency_key, quantity, change_from_quantity = to_send
                try:
                    with self.env.cr.savepoint():
                        mapping._send_and_resolve(idempotency_key, quantity, change_from_quantity, 'correction')
                except Exception as exc:  # noqa: BLE001 - recorded on the mapping, loop continues
                    _logger.exception("Shopify inventory sync job failed for mapping %s (phase 2)", mapping.id)
                    mapping._mark_failed(str(exc))
                mapping._safe_commit()
        return True

    # ------------------------------------------------------------------
    # Processing
    # ------------------------------------------------------------------

    def _process_one(self):
        """QA-007: this method now has two distinct outcomes, surfaced to
        ``cron_process_pending`` as a return value instead of a direct
        call to ``_send_and_resolve``/``_prepare_idempotent_attempt``:

        - ``None``: everything needed was already done (and, if anything
          was written, already durably committed or safely re-committable
          within THIS method's own savepoint -- nothing external was
          called).
        - ``(idempotency_key, quantity, change_from_quantity)``: a fresh
          or previously-pending mutation is ready to be SENT. The actual
          network call happens in a SEPARATE phase, after this method's
          savepoint has been closed and its own writes durably committed
          by the caller -- see ``cron_process_pending`` for why this
          split exists (an external API call, and the durable pre-call
          commit it requires, must never happen while an Odoo savepoint
          is still open; a real COMMIT invalidates any open savepoint at
          the Postgres level, which is exactly the bug this split fixes).

        The delayed-webhook race this whole method exists to close:

            Last published quantity: 100. Odoo Free to Use: 100.
            Shopify accepts a 10-unit order -> Shopify available = 90.
            The order's webhook has not reached Odoo yet.
            Amazon reserves 5 units -> Odoo Free to Use becomes 95.

        95 is LOWER than our last published 100, which SHOPIFY-INV-002's
        policy treated as an automatic "safe decrease" -- but 95 is still
        HIGHER than Shopify's actual current 90, so publishing it would
        restore inventory already sold to a Shopify customer. The fix:
        never compare against our own cached last_pushed_quantity to
        decide safety -- always compare against a LIVE read of Shopify's
        own current quantity, every single time, first-ever publish
        included.
        """
        self.ensure_one()
        instance = self.instance_id

        if not instance.inventory_sync_enabled:
            self._guarded_write({'queue_state': 'idle'})
            return

        if not self._allowlist_permits_live_processing():
            self._guarded_write({
                'queue_state': 'deferred',
                'next_run_at': fields.Datetime.now() + timedelta(hours=1),
                'last_safety_status': 'blocked_by_allowlist',
                'last_queue_error': _(
                    "Live inventory processing is restricted to an explicit "
                    "allowlist (system parameter '%(key)s') and this "
                    "product's SKU is not on it. No live Shopify call -- "
                    "read or write -- was made for this mapping.",
                    key=self._ALLOWLIST_PARAM,
                ),
            })
            return

        if not self._test_isolation_permits_live_processing(instance):
            self._guarded_write({
                'queue_state': 'deferred',
                'next_run_at': fields.Datetime.now() + timedelta(hours=1),
                'last_safety_status': 'blocked_by_test_isolation',
                'last_queue_error': _(
                    "Test isolation mode is active and this mapping's SKU/item/"
                    "location does not exactly match the configured test "
                    "allowlist ('%(key)s'). No live Shopify call was made.",
                    key=self._TEST_ISOLATION_ALLOWLIST_PARAM,
                ),
            })
            return

        # An uncertain prior mutation is resolved first, with its ORIGINAL
        # key and payload -- never abandoned for a fresh recompute, and a
        # stock change that happened in the meantime must wait its turn.
        # Nothing to prepare or commit here: the key/payload are already
        # durably stored from the attempt that set idempotency_pending.
        if self.idempotency_pending:
            return (self.current_idempotency_key, self.pending_quantity, self.pending_change_from_quantity)

        on_hand, reserved, raw_free = self._compute_free_to_use()
        try:
            quantity = self._integer_quantity_or_raise(raw_free)
        except ValueError as exc:
            self._guarded_write({
                'computed_on_hand': on_hand, 'computed_reserved': reserved,
                'queue_state': 'failed', 'last_queue_error': str(exc), 'last_safety_status': 'error',
            })
            return
        self._guarded_write({'computed_on_hand': on_hand, 'computed_reserved': reserved, 'computed_free_to_use': quantity})

        if self.mapping_state != 'active' or self.resolved_location_id != instance.inventory_location_id:
            self.action_resolve_mapping()
            if self.mapping_state != 'active':
                self._mark_failed(self.mapping_error_message or _("Mapping could not be resolved."))
                return

        if instance.inventory_sync_dry_run or instance.inventory_sync_paused:
            self._guarded_write({'queue_state': 'previewed', 'last_queue_error': False, 'last_safety_status': 'preview'})
            self.env['shopify.sync.log'].log_start(
                instance, 'inventory_preview', source=self,
            ).log_success(_("Preview: would publish %(qty)s (paused=%(paused)s, dry_run=%(dry)s).",
                             qty=quantity, paused=instance.inventory_sync_paused, dry=instance.inventory_sync_dry_run))
            return

        observed = self._read_live_shopify_quantity()
        if observed is None:
            self._defer(_("Could not retrieve or validate Shopify's current quantity; deferring."))
            return
        self._guarded_write({'last_observed_quantity': observed, 'last_observed_at': fields.Datetime.now()})

        if quantity == observed and self.last_pushed_at:
            # QA-005, case B tail: a baseline already exists and nothing
            # needs to change -- no mutation needed. Deliberately gated on
            # last_pushed_at: the VERY FIRST publish must still go through
            # for real even if it happens to already equal Shopify's
            # current value, to actually record a confirmed baseline
            # (SHOPIFY-INV-003's "never send changeFromQuantity: null"
            # guarantee requires that first real round-trip).
            self._guarded_write({
                'last_pushed_quantity': quantity, 'last_pushed_at': fields.Datetime.now(),
                'queue_state': 'done', 'last_safety_status': 'already_matches', 'last_queue_error': False,
                'last_sync_duration_seconds': self._duration_since_dirty_seconds(),
            })
            return

        if quantity <= observed:
            return self._prepare_idempotent_attempt(quantity, observed, 'correction')

        # quantity > observed: an increase.
        if self.last_pushed_at and observed == self.last_pushed_quantity:
            # QA-005, case B: Shopify's own quantity is EXACTLY what we
            # last confirmed we published -- nothing has happened on
            # Shopify's side that we don't already know about, so a
            # legitimate Odoo-side increase (PO receipt, return, etc.)
            # needs no per-occurrence admin review. This is the only
            # condition that makes an increase self-evidently safe; it is
            # never inferred from a clean recovery sweep alone (that is
            # cases A/C below, which still require an explicit approval).
            return self._prepare_idempotent_attempt(quantity, observed, 'correction')

        location_gid = (
            instance.inventory_location_id.shopify_location_gid
            if instance.inventory_location_id else False
        )
        if self._has_valid_increase_approval(quantity, observed, self.generation, location_gid):
            # QA-005, cases A/C: an administrator already approved THIS
            # exact discrepancy (same observed qty, same proposed qty,
            # same stock generation, same item/location GIDs). Consumed
            # atomically with the mutation attempt so it can never be
            # reused for a different, later discrepancy.
            return self._prepare_idempotent_attempt(quantity, observed, 'correction', consume_approval=True)

        safe, reason, requires_review = self._verify_safe_to_increase(instance)
        if not safe:
            self._defer(reason, requires_admin_review=requires_review, review_snapshot=(
                observed, quantity, self.generation, self.shopify_inventory_item_gid, location_gid,
            ) if requires_review else None)
            return
        return self._prepare_idempotent_attempt(quantity, observed, 'correction')

    def _read_live_shopify_quantity(self):
        """Read-only. Returns None (never a guess) if the item/location
        can't be read, isn't activated there, or the call fails --
        callers must defer, never publish, on None.
        """
        self.ensure_one()
        instance = self.instance_id
        if not self.shopify_inventory_item_gid or not instance.inventory_location_id:
            return None
        try:
            data = instance._graphql(INVENTORY_LEVEL_QUERY, {
                'inventoryItemId': self.shopify_inventory_item_gid,
                'locationId': instance.inventory_location_id.shopify_location_gid,
            })
        except ShopifyAPIError:
            return None
        item = (data or {}).get('inventoryItem') or {}
        level = item.get('inventoryLevel')
        if not level or not level.get('isActive', True):
            return None
        for q in (level.get('quantities') or []):
            if q.get('name') == 'available':
                try:
                    return int(q.get('quantity'))
                except (TypeError, ValueError):
                    return None
        return None

    def _verify_safe_to_increase(self, instance):
        """Reuses the EXISTING missed-order recovery mechanism
        (``shopify.instance._recover_missed_orders``, unmodified) to get
        an up-to-date answer instead of trusting a possibly-stale
        checkpoint passively. Includes draft (pending/queued for retry)
        AND failed import jobs as "unresolved" -- the job model has no
        separate literal "deferred" state; a draft job with a future
        ``next_run_at`` from its own backoff IS the deferred case.

        ``_recover_missed_orders`` deliberately never raises (it swallows
        its own exceptions and records them on a ``shopify.sync.log`` row
        instead, specifically so a failed sweep doesn't roll back its own
        failure record -- see its docstring). To still treat "the sweep
        itself could not complete" as unsafe rather than silently safe,
        this reads that same log row back rather than relying on an
        exception that will never arrive.

        SHOPIFY-INV-004: a sweep that runs cleanly and finds zero
        unresolved jobs is explicitly NOT treated as proof that every
        recently placed Shopify order is already visible through the
        orders() query it relies on -- that would be trusting the sweep's
        own search index as if it were a guarantee, which it is not. So
        the THIRD, final outcome here is never "safe" outright: it is
        "no currently-known blocker, but still requires a human to look
        at this before anything is restored" -- ``requires_review=True``.
        That state can only ever be cleared by an authorized admin action
        (``action_mark_reconciled_by_admin``), never automatically and
        never merely because a retry timeout elapsed.

        Returns (safe: bool, reason: str|None, requires_review: bool).
        ``safe`` is True only when nothing at all needs attention (not
        reachable from this method under INV-004 -- a real caller must
        always treat an increase as needing at least a review gate; kept
        as a 3-tuple rather than collapsing to a 2-state result so a
        future, more complete reconciliation signal has somewhere to
        report an actual "yes, genuinely safe" without another redesign).
        Never releases a deferral just because time passed -- every call
        here actively re-verifies via a real recovery sweep, it never
        trusts a previous conclusion.
        """
        self.ensure_one()
        Job = self.env['shopify.order.import.job']
        Log = self.env['shopify.sync.log']
        try:
            instance._recover_missed_orders(RECOVERY_LOOKBACK_HOURS, RECOVERY_PAGE_SIZE)
        except Exception as exc:  # noqa: BLE001 - belt-and-suspenders; see docstring above
            return False, _("Could not verify order-import freshness (recovery sweep failed: %s); deferring the increase.", exc), False
        sweep_log = Log.search([
            ('instance_id', '=', instance.id), ('operation', '=', 'missed_order_recovery'),
        ], order='id desc', limit=1)
        if sweep_log and sweep_log.state == 'failed':
            return False, _(
                "Could not verify order-import freshness (recovery sweep failed: %s); deferring the increase.",
                sweep_log.error_message or sweep_log.summary or 'unknown error',
            ), False
        pending = Job.search_count([
            ('instance_id', '=', instance.id),
            ('state', 'in', ('draft', 'failed')),
        ])
        if pending:
            return False, _(
                "%(n)s unresolved Shopify order import job(s) found after a fresh recovery sweep; "
                "deferring the increase until they are processed.", n=pending,
            ), False
        return False, _(
            "Shopify's available quantity is lower than Odoo expects, and a fresh "
            "missed-order recovery sweep found no unresolved import job that explains "
            "it. A clean sweep does not prove every recent Shopify order is already "
            "visible through Shopify's own orders() search -- this requires an "
            "administrator to reconcile or explicitly review before any increase is "
            "published.",
        ), True

    def _prepare_idempotent_attempt(self, quantity, change_from_quantity, reason, consume_approval=False):
        """Always a NEW key: only ever called to start a genuinely new
        logical mutation (idempotency_pending is guaranteed False on
        entry -- an unresolved prior one is surfaced by ``_process_one``
        directly from its own stored key/payload instead of coming
        through here).

        QA-007: this method only WRITES the prepared state -- it does
        NOT commit. The durable commit that crash-safety depends on
        (so a retry can reuse this exact key/payload if the process dies
        before Shopify responds) happens in ``cron_process_pending``,
        AFTER this method's caller's savepoint has been closed. Calling
        ``self._safe_commit()`` from inside this method used to be the
        bug: it executed while ``cron_process_pending``'s ``with
        self.env.cr.savepoint():`` was still open, and a real Postgres
        COMMIT unconditionally ends the whole transaction -- silently
        invalidating that open savepoint, so the savepoint's own
        eventual RELEASE/ROLLBACK TO on exit failed with
        ``InvalidSavepointSpecification``, even though the mutation
        itself had already been safely, durably committed. Reproduced
        with real (non-mocked) Postgres commits before this fix.

        ``consume_approval`` clears a QA-005 increase approval in this
        SAME write -- atomic with committing to the mutation attempt, so
        an approval can never be left dangling to be mistakenly reused
        for a later, different discrepancy.

        Returns ``(idempotency_key, quantity, change_from_quantity)`` --
        the exact triple ``cron_process_pending`` must pass to
        ``_send_and_resolve`` in the next, separate phase.
        """
        self.ensure_one()
        canonical = json.dumps({
            'instance_id': self.instance_id.id,
            'inventory_item_gid': self.shopify_inventory_item_gid,
            'location_gid': self.instance_id.inventory_location_id.shopify_location_gid,
            'quantity': quantity,
            'change_from_quantity': change_from_quantity,
            'reason': reason,
        }, sort_keys=True)
        payload_hash = hashlib.sha256(canonical.encode()).hexdigest()
        new_key = str(uuid.uuid4())
        vals = {
            'current_idempotency_key': new_key,
            'current_idempotency_payload_hash': payload_hash,
            'idempotency_pending': True,
            'pending_quantity': quantity,
            'pending_change_from_quantity': change_from_quantity,
            'pending_generation': self.generation,
        }
        if consume_approval:
            # _guarded_write is raw SQL -- None (-> NULL) is required here,
            # not False, which psycopg2 adapts to the SQL boolean literal
            # and fails against these Integer/Char/Many2one columns.
            vals.update(
                approved_increase_observed_quantity=None,
                approved_increase_proposed_quantity=None,
                approved_increase_generation=None,
                approved_increase_item_gid=None,
                approved_increase_location_gid=None,
                approved_increase_by=None,
                approved_increase_at=None,
            )
        self._guarded_write(vals)
        return (new_key, quantity, change_from_quantity)

    def _send_and_resolve(self, idempotency_key, quantity, change_from_quantity, reason):
        self.ensure_one()
        instance = self.instance_id
        log = self.env['shopify.sync.log'].log_start(instance, 'inventory_publish', source=self, request_data={
            'quantity': quantity, 'changeFromQuantity': change_from_quantity,
        })
        mutation_input = {
            'name': 'available',
            'reason': reason,
            'quantities': [{
                'inventoryItemId': self.shopify_inventory_item_gid,
                'locationId': instance.inventory_location_id.shopify_location_gid,
                'quantity': quantity,
                'changeFromQuantity': change_from_quantity,
            }],
        }
        api_start = time.monotonic()
        try:
            data = instance._graphql(INVENTORY_SET_QUANTITIES_MUTATION, {
                'input': mutation_input, 'idempotencyKey': idempotency_key,
            })
        except ShopifyAPIError as exc:
            # Caught here, not left to propagate to the cron loop's own
            # savepoint: an uncertain result (timeout, 5xx, network error)
            # must not roll back anything written above, and
            # idempotency_pending/pending_* are deliberately left
            # untouched -- this attempt is still unresolved.
            log.log_fail(str(exc), error_category='api')
            self._mark_failed(str(exc), retryable=exc.retryable)
            return
        except Exception as exc:  # noqa: BLE001 - same reasoning, any unexpected error
            log.log_fail(str(exc), error_category='unexpected')
            self._mark_failed(str(exc), retryable=True)
            return

        payload = (data or {}).get('inventorySetQuantities') or {}
        errors = raise_for_user_errors(payload, allow_codes=(
            CHANGE_FROM_QUANTITY_STALE, IDEMPOTENCY_CONCURRENT_REQUEST,
            IDEMPOTENCY_KEY_PARAMETER_MISMATCH, IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED,
        ))
        if errors:
            codes = {e.get('code') for e in errors}
            if IDEMPOTENCY_CONCURRENT_REQUEST in codes:
                # A genuinely different request with this SAME key is still
                # in flight at Shopify right now -- this attempt's own
                # outcome remains uncertain, never a definite rejection.
                # idempotency_pending/pending_* MUST stay untouched so the
                # next retry resends the identical key+payload.
                log.log_fail(f"Idempotency key still has a concurrent request in flight: {errors}", error_category='api')
                self._mark_failed(_("Another request with this idempotency key is still in flight; retrying shortly."), retryable=True)
                return
            if IDEMPOTENCY_KEY_PARAMETER_MISMATCH in codes:
                # This should be unreachable given this module's own
                # key-generation rule (a changed payload always gets a new
                # key) -- if it happens anyway, it is a definite rejection
                # AND a sign of an internal-consistency bug, not something
                # safe to silently retry past. Clears the (now-burned) key
                # and flags for admin review rather than minting a fresh
                # one automatically.
                log.log_fail(f"Idempotency key/payload mismatch reported by Shopify: {errors}", error_category='unexpected')
                self._guarded_write({
                    'idempotency_pending': False, 'queue_state': 'failed',
                    'last_safety_status': 'idempotency_key_mismatch',
                    'last_queue_error': _("Shopify reported this idempotency key was reused with a different payload; this indicates an internal bug, not a transient condition."),
                    'requires_admin_review': True,
                    'admin_review_reason': _("Idempotency key/payload mismatch -- needs investigation before this mapping is retried."),
                })
                return
            # CHANGE_FROM_QUANTITY_STALE and IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED
            # are both definite, resolved outcomes (Shopify is certain the
            # write did not apply) -- same handling as the original stale
            # conflict: clear idempotency_pending and requeue for a fresh
            # read/recompute, which naturally mints a new key.
            log.log_fail(f"Definite rejection, re-reconciling: {errors}", error_category='api')
            self._handle_stale_conflict()
            return

        api_seconds = time.monotonic() - api_start
        duration = self._duration_since_dirty_seconds()
        log.log_success(_(
            "Published quantity %(qty)s (changeFromQuantity=%(cfq)s) in %(duration).1fs "
            "end-to-end (API request: %(api).3fs).",
            qty=quantity, cfq=change_from_quantity, duration=duration, api=api_seconds,
        ))
        vals = {
            'last_pushed_quantity': quantity, 'last_pushed_at': fields.Datetime.now(),
            'retry_count': 0, 'last_queue_error': False, 'last_safety_status': 'published',
            'idempotency_pending': False,  # resolved: definite success
            'last_sync_duration_seconds': duration,
        }
        if self.generation != self.pending_generation:
            # Something changed this product's stock either while we were
            # talking to Shopify, or at any point while this mutation sat
            # unresolved (pending_generation is captured once, when the
            # mutation was first sent -- not reset on every reclaim the way
            # claimed_generation is, so a change that happened before a
            # later reclaim is still caught here).
            vals['queue_state'] = 'pending'
            vals['next_run_at'] = fields.Datetime.now()
        else:
            vals['queue_state'] = 'done'
        self._guarded_write(vals)

    def _handle_stale_conflict(self):
        """A stale-comparison rejection IS a definite, resolved outcome --
        Shopify told us for certain that the write did not apply -- so
        this clears idempotency_pending (unlike a transient/unexpected
        error, which must not) and requeues for a fresh re-read and
        recompute, which will naturally produce a new idempotency key
        since the payload (changeFromQuantity, at least) will differ.
        """
        self.ensure_one()
        self._guarded_write({
            'idempotency_pending': False,
            'queue_state': 'pending',
            'next_run_at': fields.Datetime.now(),
            'last_safety_status': 'stale_conflict',
            'last_queue_error': _("Shopify reported the comparison quantity was stale; re-reconciling."),
        })

    def _defer(self, reason, requires_admin_review=False, review_snapshot=None):
        self.ensure_one()
        vals = {
            'queue_state': 'deferred',
            'next_run_at': fields.Datetime.now() + timedelta(minutes=self.instance_id.inventory_sync_defer_minutes),
            'last_safety_status': 'deferred' if not requires_admin_review else 'needs_admin_review',
            'last_queue_error': reason,
            'last_sync_duration_seconds': self._duration_since_dirty_seconds(),
        }
        if requires_admin_review:
            vals.update(requires_admin_review=True, admin_review_reason=reason)
            if review_snapshot:
                observed, proposed, generation, item_gid, location_gid = review_snapshot
                vals.update(
                    pending_review_observed_quantity=observed,
                    pending_review_proposed_quantity=proposed,
                    pending_review_generation=generation,
                    pending_review_item_gid=item_gid,
                    pending_review_location_gid=location_gid,
                )
        elif self.requires_admin_review:
            # A fresh re-evaluation found a normal, self-resolving reason
            # (e.g. an unresolved import job the sweep DID find) -- that
            # supersedes a stale review flag from an earlier cycle, since
            # this defer is no longer the "a human must look at this"
            # case. action_mark_reconciled_by_admin is still the only
            # path that clears the flag WITHOUT a fresh explanation like
            # this one being found first.
            vals.update(requires_admin_review=False, admin_review_reason=False)
        self._guarded_write(vals)
        _logger.info("Shopify inventory sync deferred for mapping %s: %s", self.id, reason)

    def _has_valid_increase_approval(self, quantity, observed, generation, location_gid):
        """QA-005: True only when a previously persisted approval matches
        EVERY current condition exactly -- the observed quantity just read
        live, the proposed quantity just computed, the current stock
        generation, and the current item/location GIDs. Any one of these
        having drifted since the approval was granted means this is, by
        definition, a DIFFERENT discrepancy than what was approved, and
        must go through review again -- never trusted as "close enough."
        """
        self.ensure_one()
        if not self.approved_increase_at:
            return False
        return (
            self.approved_increase_observed_quantity == observed
            and self.approved_increase_proposed_quantity == quantity
            and self.approved_increase_generation == generation
            and self.approved_increase_item_gid == self.shopify_inventory_item_gid
            and self.approved_increase_location_gid == location_gid
        )

    def action_approve_increase(self):
        """The ONLY path that persists a usable authorization for an
        increase -- restricted by this model's write ACL to the Shopify
        manager/technical-admin groups. Unlike
        ``action_mark_reconciled_by_admin`` (which merely clears the flag
        and asks for a fresh, unprejudiced re-evaluation), this commits to
        the EXACT discrepancy currently under review: the next processing
        attempt will actually publish it, provided nothing has changed by
        then (see ``_has_valid_increase_approval``). Approving does not
        itself call Shopify -- the mutation still happens, if at all,
        through the normal queue.
        """
        for mapping in self:
            if not mapping.requires_admin_review:
                continue
            mapping.write({
                'approved_increase_observed_quantity': mapping.pending_review_observed_quantity,
                'approved_increase_proposed_quantity': mapping.pending_review_proposed_quantity,
                'approved_increase_generation': mapping.pending_review_generation,
                'approved_increase_item_gid': mapping.pending_review_item_gid,
                'approved_increase_location_gid': mapping.pending_review_location_gid,
                'approved_increase_by': self.env.user.id,
                'approved_increase_at': fields.Datetime.now(),
                'requires_admin_review': False,
                'admin_review_reason': False,
                'queue_state': 'pending',
                'next_run_at': fields.Datetime.now(),
                'last_safety_status': 'increase_approved',
            })

    def action_mark_reconciled_by_admin(self):
        """The ONLY path past ``requires_admin_review`` -- restricted by
        this model's own write ACL to the Shopify manager/technical-admin
        groups (see security/ir.model.access.csv). Clearing the flag does
        NOT force a publish: it simply allows the next normal processing
        cycle to re-evaluate from scratch (fresh live read, fresh recovery
        sweep) -- an administrator confirming "I've looked at this" is
        never the same thing as "publish this exact number now."
        """
        for mapping in self:
            if not mapping.requires_admin_review:
                continue
            mapping.write({
                'requires_admin_review': False,
                'admin_review_reason': False,
                'queue_state': 'pending',
                'next_run_at': fields.Datetime.now(),
                'last_safety_status': 'reviewed_by_admin',
            })

    def _mark_failed(self, error_message, retryable=True):
        """Deliberately never touches idempotency_pending/pending_* --
        whether this failure happened before any mutation was even
        attempted (those fields are simply unset) or after one was sent
        with an uncertain result (they must stay exactly as they are, so
        the next attempt resolves the SAME uncertain mutation).
        """
        self.ensure_one()
        retry_count = self.retry_count + 1
        vals = {
            'retry_count': retry_count, 'last_queue_error': error_message, 'last_safety_status': 'failed',
            'last_sync_duration_seconds': self._duration_since_dirty_seconds(),
        }
        if not retryable or retry_count >= MAX_RETRY_COUNT:
            vals.update(queue_state='failed', next_run_at=False)
        else:
            delay = RETRY_BACKOFF_BASE_MINUTES ** min(retry_count, 4)
            vals.update(queue_state='pending', next_run_at=fields.Datetime.now() + timedelta(minutes=delay))
        self._guarded_write(vals)

    def action_retry(self):
        for mapping in self:
            if mapping.queue_state != 'failed':
                continue
            # If an idempotency_pending mutation is still unresolved, this
            # only re-queues -- _process_one's own check resolves it with
            # its original key/payload before anything else happens; it
            # is never cleared here.
            mapping.write({'queue_state': 'pending', 'retry_count': 0, 'next_run_at': fields.Datetime.now(), 'last_queue_error': False})

    def _preview(self):
        """Read-only, callable regardless of enabled/dry-run state. Never
        makes a live Shopify call on its own -- "Observed Shopify
        Available Quantity" in the UI is whatever was last actually read
        during real processing (last_observed_quantity/_at), displayed
        with its own timestamp so a viewer can judge its freshness,
        exactly as required: opening the list must never trigger an API
        call by itself.
        """
        self.ensure_one()
        on_hand, reserved, raw_free = self._compute_free_to_use()
        try:
            quantity = self._integer_quantity_or_raise(raw_free)
        except ValueError as exc:
            self.write({'computed_on_hand': on_hand, 'computed_reserved': reserved, 'mapping_error_message': str(exc)})
            return
        self.write({'computed_on_hand': on_hand, 'computed_reserved': reserved, 'computed_free_to_use': quantity})
        if self.mapping_state != 'active':
            self.action_resolve_mapping()

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------

    @api.model
    def cron_reconcile(self, limit=200):
        """Compares against Shopify's OWN live quantity, not only this
        module's locally stored ``last_pushed_quantity`` -- drift can come
        from either side (a missed job here, or an out-of-band change on
        Shopify). Any drift simply requeues the mapping through the normal,
        gated publish path; this cron never writes to Shopify directly.
        """
        instances = self.env['shopify.instance'].search([('inventory_sync_enabled', '=', True)])
        for instance in instances:
            log = self.env['shopify.sync.log'].log_start(instance, 'inventory_reconcile', source=instance)
            mappings = self.search([
                ('instance_id', '=', instance.id),
                ('mapping_state', '=', 'active'),
                ('queue_state', 'not in', ('pending', 'processing')),
            ], limit=limit)
            drift_count = 0
            for mapping in mappings:
                if not mapping._allowlist_permits_live_processing():
                    continue  # QA-003: same kill switch _process_one uses -- no live read here either
                if not mapping._test_isolation_permits_live_processing(instance):
                    continue  # QA-005: same fail-closed test gate _process_one uses
                _on_hand, _reserved, raw_free = mapping._compute_free_to_use()
                try:
                    current = mapping._integer_quantity_or_raise(raw_free)
                except ValueError:
                    continue
                live_qty = mapping._read_live_shopify_quantity()
                if live_qty is not None:
                    mapping.write({'last_observed_quantity': live_qty, 'last_observed_at': fields.Datetime.now()})
                drifted = (live_qty is not None and live_qty != current) or (
                    mapping.last_pushed_quantity is not None and current != mapping.last_pushed_quantity
                )
                if drifted:
                    drift_count += 1
                    mapping._mark_dirty('reconciliation')
            instance.write({'last_inventory_reconciliation_at': fields.Datetime.now()})
            log.log_success(_("Checked %(total)s mapping(s); %(drift)s drifted and were requeued.", total=len(mappings), drift=drift_count))
        return True

    @api.model
    def cron_cleanup_old_sync_logs(self, days=30):
        return self.env['shopify.sync.log'].cron_cleanup_old_logs(days=days)
