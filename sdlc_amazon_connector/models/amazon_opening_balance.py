import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import float_compare

_logger = logging.getLogger(__name__)

OPENING_BALANCE_PROTECTED_FIELDS = {'opening_balance_run_id', 'opening_balance_applied_at'}


class AmazonOpeningBalanceLog(models.Model):
    """Durable, append-only, IMMUTABLE history of every FBA opening-balance
    application.

    PROD-014: PROD-013 only restricted this model's protected fields on
    `amazon.instance` -- this log model itself still relied on ir.model.access
    (which granted Technical Administrators direct write/create/unlink) with
    no Python-level gate at all. That is the same class of gap PROD-013 fixed
    on amazon.instance: a real audit trail must be unforgeable and
    untamperable by ANY user, including the highest privilege tier, not just
    "normally" protected. The only legitimate writer is the server-side
    action_apply_opening_balance() workflow, which creates exactly one new
    row per application via a genuine .sudo() call (self.env.su) -- never
    settable through any RPC parameter. Once created, a row is never
    written or deleted again, by anyone, for any reason: a correction is a
    NEW row, never an edit of history.
    """

    _name = 'amazon.opening.balance.log'
    _description = 'Amazon FBA Opening Balance Application History'
    _order = 'id desc'

    instance_id = fields.Many2one(
        'amazon.instance', required=True, ondelete='cascade', index=True,
    )
    # Deliberately a plain field frozen at creation time, NOT a related/store
    # field -- an audit log must record the company AS IT WAS at the moment
    # of application, never live-track whatever the instance's company
    # happens to be today. It also avoids any question of whether Odoo's own
    # related-field recompute machinery would need to write to this
    # otherwise fully immutable model.
    company_id = fields.Many2one('res.company', required=True, index=True)
    run_id = fields.Many2one(
        'amazon.inventory.reconciliation.run', required=True, ondelete='restrict',
    )
    snapshot_at = fields.Datetime(required=True)
    applied_at = fields.Datetime(required=True, default=fields.Datetime.now)
    applied_by = fields.Many2one(
        'res.users', required=True, default=lambda self: self.env.user,
    )
    adjustments_count = fields.Integer()
    include_customer_orders = fields.Boolean()
    forced = fields.Boolean()
    reason = fields.Char()

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError(_(
                'Opening Balance History records can only be created by the Apply '
                'Opening Balance workflow itself, never directly.'
            ))
        return super().create(vals_list)

    def write(self, vals):
        # Immutable, unconditionally -- even a genuine server-side .sudo()
        # call is refused here, because nothing in this codebase ever has a
        # legitimate reason to modify an existing audit row. A correction is
        # always a new row (see action_apply_opening_balance), never an edit.
        raise AccessError(_(
            'Opening Balance History records are immutable once created and can '
            'never be modified, including by a Technical Administrator.'
        ))

    def unlink(self):
        raise AccessError(_(
            'Opening Balance History records can never be deleted, including by a '
            'Technical Administrator. The audit history must remain complete.'
        ))


class AmazonInstanceOpeningBalance(models.Model):
    """One-time FBA opening balance taken from a completed inventory audit run.

    Every public entry point (action_apply_opening_balance, the plan/preview
    computation) enforces its own authorization independently of the wizard --
    a caller reaching either method directly (RPC, shell, another module)
    gets the same check the wizard's button would have required.
    """

    _inherit = 'amazon.instance'

    opening_balance_run_id = fields.Many2one(
        'amazon.inventory.reconciliation.run', string='Opening Balance Audit Run',
        readonly=True, copy=False, ondelete='restrict',
    )
    opening_balance_applied_at = fields.Datetime(readonly=True, copy=False)
    opening_balance_log_ids = fields.One2many(
        'amazon.opening.balance.log', 'instance_id', string='Opening Balance History',
        readonly=True,
    )

    @api.model_create_multi
    def create(self, vals_list):
        # Creating a brand-new instance with these fields pre-forged is the
        # same class of risk as a direct write -- block it the same way.
        if not self.env.su:
            for vals in vals_list:
                if OPENING_BALANCE_PROTECTED_FIELDS.intersection(vals):
                    raise AccessError(_(
                        'Opening Balance Audit Run and Opening Balance Applied At cannot '
                        'be set at creation time; they are set only by the Apply Opening '
                        'Balance action.'
                    ))
        return super().create(vals_list)

    def write(self, vals):
        # PROD-013: a context flag is NOT a security boundary -- any RPC
        # caller can pass arbitrary context keys themselves, including this
        # exact one. self.env.su can only become True via a server-side
        # .sudo() call (the standard, non-bypassable Odoo pattern already
        # used internally for ir.rule enforcement); it is never settable
        # through any RPC parameter, so it is the real gate here.
        if OPENING_BALANCE_PROTECTED_FIELDS.intersection(vals) and not self.env.su:
            raise AccessError(_(
                'Opening Balance Audit Run and Opening Balance Applied At can only be '
                'changed by the Apply Opening Balance action itself, never written directly.'
            ))
        return super().write(vals)

    # ------------------------------------------------------------------
    # Authorization -- the real, independent gate. Called first by every
    # public entry point below, so a direct RPC call to any of them (not
    # just the wizard button) is held to the same standard.
    # ------------------------------------------------------------------

    def _check_opening_balance_access(self):
        self.ensure_one()
        self._check_amazon_manager_access()

    def _check_opening_balance_reapply_access(self, reason):
        self.ensure_one()
        if not (
            self.env.su
            or self.env.user.has_group('sdlc_amazon_connector.group_amazon_technical_admin')
        ):
            raise AccessError(_(
                'Re-applying an already-applied opening balance requires a Technical '
                'Administrator, not an ordinary Amazon Connector Manager.'
            ))
        if not (reason or '').strip():
            raise UserError(_(
                'A reason is required to re-apply an opening balance -- this is an '
                'audited correction, not a routine action.'
            ))

    # ------------------------------------------------------------------
    # Planning / preview -- read-only, never writes stock. Shared by both
    # the wizard's preview and the real apply, so both go through the same
    # authorization and the same validation.
    # ------------------------------------------------------------------

    def _opening_balance_targets(self, line, include_customer_orders):
        """Target quantity per FBA location for one audit line.

        All raw Amazon quantities are clamped to non-negative: a negative
        value is a data error, never a legitimate target, and is instead
        caught as a blocking issue in _opening_balance_plan before this is
        ever called to compute a target that would be used.
        """
        customer_orders = max(line.amazon_reserved_customer_orders or 0.0, 0.0)
        reserved = max(line.amazon_reserved or 0.0, 0.0)
        sellable = max(line.amazon_sellable or 0.0, 0.0)
        unsellable = max(line.amazon_unsellable or 0.0, 0.0)
        return {
            'fba_sellable_location_id': sellable + (customer_orders if include_customer_orders else 0.0),
            'fba_reserved_location_id': max(reserved - customer_orders, 0.0),
            'fba_unsellable_location_id': unsellable,
        }

    def _opening_balance_locations(self):
        self.ensure_one()
        field_names = (
            'fba_sellable_location_id', 'fba_reserved_location_id', 'fba_unsellable_location_id',
        )
        locations = {}
        for field_name in field_names:
            location = self[field_name]
            if not location:
                raise UserError(_(
                    'FBA stock structure is incomplete: %s is not set.',
                    self._fields[field_name].string,
                ))
            # Defensive: the location must genuinely belong to this
            # instance's own FBA warehouse, never the main warehouse or an
            # unrelated one -- so this action can never touch stock outside
            # the three FBA buckets it was built for, even if a field were
            # ever misconfigured to point elsewhere.
            if self.fba_warehouse_id and location.warehouse_id != self.fba_warehouse_id:
                raise UserError(_(
                    '%(field)s (%(location)s) does not belong to this instance\'s own FBA '
                    'warehouse (%(warehouse)s). Refusing to adjust stock there.',
                    field=self._fields[field_name].string, location=location.display_name,
                    warehouse=self.fba_warehouse_id.display_name,
                ))
            locations[field_name] = location
        return locations

    def _opening_balance_plan(self, run, include_customer_orders=False):
        """Return (rows, unmapped_skus_with_stock, blocking_issues).

        Never writes anything -- used for both the preview and as the first
        half of the real apply.
        """
        self.ensure_one()
        self._check_opening_balance_access()
        if run.instance_id != self:
            raise UserError(_('The audit run belongs to another Amazon instance.'))
        if run.company_id and run.company_id != self.company_id:
            raise UserError(_('The audit run does not belong to this company.'))

        locations = self._opening_balance_locations()
        fba_location_ids = [loc.id for loc in locations.values()]
        Quant = self.env['stock.quant'].sudo()

        rows = []
        unmapped_with_stock = []
        issues = []
        seen_products = {}  # product.id -> sku, to detect a duplicate mapping

        for line in run.reconciliation_ids:
            product = line.odoo_product_id
            if not product:
                if line.amazon_total:
                    unmapped_with_stock.append(line.sku)
                continue
            if product.company_id and product.company_id != self.company_id:
                issues.append(_(
                    'Product %(name)s (SKU %(sku)s) belongs to a different company '
                    'than this Amazon instance.', name=product.display_name, sku=line.sku,
                ))
                continue
            if product.id in seen_products:
                issues.append(_(
                    'SKUs %(a)s and %(b)s both map to the same product %(product)s. The '
                    'second would silently overwrite the first\'s target quantity.',
                    a=seen_products[product.id], b=line.sku, product=product.display_name,
                ))
                continue
            seen_products[product.id] = line.sku

            if product.tracking != 'none':
                # Confirmed empirically: stock.quant.inventory_quantity_auto_apply
                # on a lot/serial-tracked product with no lot_id does NOT raise
                # -- it silently creates a quant holding the full target
                # quantity with no lot/serial at all (e.g. 5 "serial tracked"
                # units with zero actual serial numbers), which is a real data
                # integrity problem, not a safe simplification. The Amazon
                # snapshot carries one flat quantity per SKU/location with no
                # per-lot/serial breakdown, so there is no safe way to turn it
                # into tracked stock automatically -- this must be blocked,
                # not silently misapplied.
                issues.append(_(
                    '%(sku)s (%(product)s) is lot/serial tracked. The Amazon snapshot has '
                    'no per-lot/serial breakdown, so an opening balance cannot be applied '
                    'automatically for it -- adjust this product\'s stock manually.',
                    sku=line.sku, product=product.display_name,
                ))
                continue

            raw_values = (
                line.amazon_sellable, line.amazon_reserved,
                line.amazon_unsellable, line.amazon_reserved_customer_orders,
            )
            if any(value is not None and value < 0 for value in raw_values):
                issues.append(_(
                    '%(sku)s has a negative Amazon quantity in this audit; refusing to '
                    'use it as an opening balance target.', sku=line.sku,
                ))
                continue

            cost = product.with_company(self.company_id).standard_price
            for field_name, target in self._opening_balance_targets(
                line, include_customer_orders
            ).items():
                location = locations[field_name]
                quants = Quant.search([
                    ('product_id', '=', product.id), ('location_id', '=', location.id),
                    ('company_id', '=', self.company_id.id),
                ])
                # inventory_quantity_auto_apply resolves to a SINGLE matching
                # quant (by product/location/lot/package/owner) and sets its
                # quantity directly -- it does not consolidate multiple
                # pre-existing rows that already share that exact key (a
                # data-integrity anomaly, since normal stock moves always
                # find-or-create the one matching quant and never duplicate
                # it). Applying the target against more than one such row
                # would silently update only one and strand the other(s).
                unqualified = quants.filtered(
                    lambda q: not q.lot_id and not q.package_id and not q.owner_id
                )
                if len(unqualified) > 1:
                    issues.append(_(
                        '%(sku)s at %(location)s already has %(count)s separate stock.quant '
                        'rows with no lot/package/owner to distinguish them -- a data '
                        'anomaly standard Odoo stock moves never create. Consolidate them '
                        'manually before applying an opening balance here.',
                        sku=line.sku, location=location.display_name, count=len(unqualified),
                    ))
                    continue
                qualified = quants - unqualified
                if qualified:
                    # Same miscount class as the duplicate-unqualified-quant
                    # case above, triggered differently: inventory_quantity_
                    # auto_apply with no lot/package/owner only ever touches
                    # the ONE unqualified quant. If lot/package/owner-specific
                    # stock already exists here too, replacing just the
                    # unqualified quant's quantity with the flat Amazon target
                    # leaves the qualified quantity as pure, uncounted
                    # addition -- the real total ends up as target + qualified,
                    # not target. The Amazon snapshot has no per-lot/package/
                    # owner breakdown to resolve this correctly.
                    issues.append(_(
                        '%(sku)s at %(location)s has %(count)s stock.quant row(s) tied to a '
                        'specific lot, package, or owner, which the Amazon snapshot cannot '
                        'break down. Applying a flat target here would leave that stock '
                        'uncounted. Resolve it manually before applying an opening balance.',
                        sku=line.sku, location=location.display_name, count=len(qualified),
                    ))
                    continue
                current = sum(quants.mapped('quantity'))
                rounding = product.uom_id.rounding or 0.01
                delta = target - current
                rows.append({
                    'line': line, 'product': product, 'location': location,
                    'current': current, 'target': target, 'delta': delta, 'cost': cost,
                    'needs_change': float_compare(delta, 0.0, precision_rounding=rounding) != 0,
                })

        # Any product that currently holds non-zero FBA stock in Odoo but is
        # entirely absent from this run would otherwise be silently left
        # untouched while every other product is reset to the snapshot --
        # an inconsistent, partially-stale opening balance.
        covered_product_ids = set(seen_products.keys())
        existing_quants = Quant.search([
            ('location_id', 'in', fba_location_ids),
            ('company_id', '=', self.company_id.id),
        ]).filtered(lambda q: float_compare(
            q.quantity, 0.0, precision_rounding=q.product_id.uom_id.rounding or 0.01,
        ) != 0)
        missing_products = existing_quants.filtered(
            lambda q: q.product_id.id not in covered_product_ids
        ).product_id
        if missing_products:
            issues.append(_(
                'Product(s) %(names)s currently hold FBA stock in Odoo but are not '
                'present in this audit run at all. Applying this opening balance would '
                'leave their existing quantity untouched while every other product is '
                'reset to the snapshot -- resolve this before applying.',
                names=', '.join(missing_products.mapped('display_name')),
            ))

        # Stock that moved in the FBA locations after the relevant reference
        # point would be silently discarded by blindly applying a now-stale
        # target. The reference point is the LATER of the snapshot instant
        # and this instance's own last application time -- using the
        # snapshot alone would mean the first application's own adjustment
        # moves (which necessarily postdate the snapshot) permanently block
        # every future reapplication of that same run.
        reference_at = self._opening_balance_reference_at(run)
        later_moves = self._opening_balance_intervening_moves_count(fba_location_ids, reference_at)
        if later_moves:
            issues.append(_(
                '%(count)s stock move(s) affecting FBA locations completed after '
                '%(reference)s. Applying this opening balance now would discard them '
                '-- take a fresh audit run instead.',
                count=later_moves, reference=reference_at,
            ))

        return rows, unmapped_with_stock, issues

    def _opening_balance_reference_at(self, run):
        self.ensure_one()
        snapshot_at = run.completed_at or run.run_date
        return max(filter(None, (snapshot_at, self.opening_balance_applied_at)), default=None)

    def _opening_balance_intervening_moves_count(self, fba_location_ids, reference_at):
        """How many 'done' stock moves touched the FBA locations after
        reference_at, right now.

        Deliberately a tiny, re-runnable query (not a cached result) so it
        can be called a second time immediately before the actual write --
        PROD-014: a stock movement landing in the gap between
        _opening_balance_plan()'s check and action_apply_opening_balance()'s
        write loop would otherwise be silently erased by
        inventory_quantity_auto_apply (which sets an ABSOLUTE target, not a
        delta) without ever being detected. Re-checking right before the
        write, still inside the instance row lock, closes that window down
        to a single Python statement.
        """
        if not reference_at:
            return 0
        return self.env['stock.move'].sudo().search_count([
            ('state', '=', 'done'), ('date', '>', reference_at),
            '|', ('location_id', 'in', fba_location_ids),
            ('location_dest_id', 'in', fba_location_ids),
        ])

    # ------------------------------------------------------------------
    # Apply
    # ------------------------------------------------------------------

    def _opening_balance_quantities_only_blockers(self, products):
        """Why a quantities-only opening balance is not safe here, if it isn't.

        AMAZON-V9 Sec 9. "Quantities only" is not a suppression switch and
        there is no safe way to build one: under perpetual (real-time)
        valuation Odoo values an inventory adjustment by design, and the only
        ways to stop it -- changing the valuation method, the costing method,
        or the product cost for the duration -- all corrupt the valuation of
        every other movement of that product.

        So this mode does not suppress anything. It verifies that the
        products are already under periodic valuation, where Odoo creates no
        automatic valuation entry in the first place and inventory value is
        recognised deliberately at closing. Where that holds, quantities-only
        is simply what Odoo already does, and no duplicate value can arise.
        Where it does not, this returns the reasons and the caller refuses.
        """
        self.ensure_one()
        blockers = []
        perpetual = products.filtered(
            lambda product: product.with_company(
                self.company_id).valuation == 'real_time')
        if perpetual:
            blockers.append(_(
                '%(count)s product(s) are under Perpetual (at invoicing) '
                'valuation for %(company)s, where Odoo values an inventory '
                'adjustment by design: %(names)s. Quantities-only is refused '
                'rather than suppressing that valuation, which would make '
                'inventory quantity and inventory value disagree. Either '
                'apply the opening balance normally and accept the valuation '
                'entry, or have the accountant move these products to '
                'Periodic valuation as a deliberate, permanent decision '
                'before applying it.',
                count=len(perpetual), company=self.company_id.display_name,
                names=', '.join(perpetual[:5].mapped('display_name')),
            ))
        return blockers

    def _opening_balance_precheck(self, run, force, reason):
        self.ensure_one()
        if run.state != 'completed' or not run.snapshot_complete:
            raise UserError(_(
                'Select a completed audit run with a complete Amazon snapshot.'
            ))
        snapshot_at = run.completed_at or run.run_date
        if not snapshot_at:
            raise UserError(_('The audit run has no snapshot timestamp.'))

        if self.opening_balance_applied_at:
            if not force:
                raise UserError(_(
                    'An opening balance was already applied on %s. Re-applying requires '
                    'the authorized correction workflow (Technical Administrator, with a '
                    'reason), not a routine re-run.',
                    self.opening_balance_applied_at,
                ))
            self._check_opening_balance_reapply_access(reason)

        # order_import_cutover_at and the snapshot are two DIFFERENT business
        # events -- "which orders are new business" versus "what does Amazon's
        # own inventory book say at this instant" -- but they bound the same
        # physical reality, and any gap between them is provably unsafe in
        # both directions, not merely an enforced convenience:
        #   - snapshot BEFORE the cutover: real Amazon activity in the gap
        #     (orders placed/shipped) is captured by NEITHER the snapshot
        #     (taken too early) NOR Odoo's own post-cutover processing
        #     (those orders are pre-cutover, so never imported) -- stock is
        #     silently overstated.
        #   - snapshot AFTER the cutover: orders in the gap are imported as
        #     new post-cutover business AND are already reflected in the
        #     (later, lower) snapshot -- their stock gets deducted twice.
        #
        # PROD-013 let a human "acknowledge" the exact gap size to proceed
        # anyway. PROD-014 review correctly identified that acknowledging a
        # number does not actually RECONCILE anything -- it does not prove
        # every order/stock movement in the gap window is accounted for
        # exactly once, it just records that a human saw the number. No
        # deterministic reconciliation mechanism exists yet (building one
        # from scratch here would be speculative inventory logic, which this
        # phase is explicitly told not to introduce), so until one does,
        # this is a hard, unconditional block -- not even `force` bypasses
        # it. The safe way to proceed today is to actually align
        # order_import_cutover_at to the snapshot instant (a normal
        # configuration action, not a bypass) before applying.
        if self.order_import_cutover_at and self.order_import_cutover_at != snapshot_at:
            gap_seconds = abs((self.order_import_cutover_at - snapshot_at).total_seconds())
            raise UserError(_(
                'Order Import Cutover (%(cutover)s) and this snapshot (%(snapshot)s) differ '
                'by %(gap)s seconds. This is blocked unconditionally: acknowledging the gap '
                'size does not reconcile the orders or stock movements that fall inside it, '
                'and no deterministic reconciliation workflow exists yet to prove they are '
                'accounted for exactly once. Align Order Import Cutover to this snapshot\'s '
                'instant exactly before applying, or take a fresh audit run at the cutover '
                'instant instead.',
                cutover=self.order_import_cutover_at, snapshot=snapshot_at,
                gap=int(gap_seconds),
            ))
        if (
            self.fba_sale_stock_cutover_at
            and self.fba_sale_stock_cutover_at != snapshot_at
            and not force
        ):
            raise UserError(_(
                'FBA Sale Stock Cutover (%(cutover)s) differs from this snapshot '
                '(%(snapshot)s). Use the authorized re-apply workflow if this mismatch '
                'is an intentional correction.',
                cutover=self.fba_sale_stock_cutover_at, snapshot=snapshot_at,
            ))
        return snapshot_at

    def action_apply_opening_balance(
        self, run, include_customer_orders=False, force=False, reason=None,
        quantities_only=False,
    ):
        """Set FBA locations to the Amazon snapshot and align the cutover.

        Stock is changed exclusively through standard Odoo inventory
        adjustments (stock.quant.inventory_quantity_auto_apply) -- never raw
        SQL -- so costing/valuation follow whatever the product's own
        costing method already does; this method makes no claim about what
        that valuation outcome is.

        Concurrency-safe: the instance row is locked (SELECT ... FOR UPDATE)
        before the already-applied check, so two simultaneous callers can
        never both pass it.
        """
        self.ensure_one()
        self._check_opening_balance_access()

        self.flush_recordset(['opening_balance_applied_at'])
        self.env.cr.execute(
            'SELECT opening_balance_applied_at FROM amazon_instance WHERE id = %s FOR UPDATE',
            [self.id],
        )
        self.invalidate_recordset(['opening_balance_applied_at', 'opening_balance_run_id'])

        snapshot_at = self._opening_balance_precheck(run, force, reason)
        if quantities_only:
            # AMAZON-V9 Sec 9: explicit, opt-in, and refused rather than
            # forced where the valuation configuration does not support it.
            rows = self._opening_balance_plan(
                run, include_customer_orders=include_customer_orders)[0]
            products = self.env['product.product'].browse(sorted({
                row['product'].id for row in rows
                if row.get('product') and row.get('needs_change')
            }))
            blockers = self._opening_balance_quantities_only_blockers(products)
            if blockers:
                raise UserError(_(
                    'A quantities-only opening balance is not safe here:\n\n%s',
                    '\n\n'.join(blockers),
                ))
        rows, unmapped, issues = self._opening_balance_plan(run, include_customer_orders)
        if unmapped:
            raise UserError(_(
                'Unmapped SKU(s) with a non-zero Amazon quantity would be silently '
                'omitted from the opening balance: %(skus)s. Map them to Odoo products '
                'first.', skus=', '.join(unmapped),
            ))
        if issues:
            raise UserError(_('Opening balance blocked:\n- %s') % '\n- '.join(issues))

        # PROD-014: row-lock every EXISTING stock.quant this apply is about
        # to overwrite, before re-checking staleness. Odoo opens every
        # connection at REPEATABLE READ (see odoo/sql_db.py), under which a
        # plain re-query within this same transaction can NEVER observe a
        # row committed by a different, concurrent transaction, no matter
        # how many times it is repeated -- confirmed empirically with two
        # genuinely independent processes, not assumed. FOR UPDATE is the
        # one documented exception: Postgres always re-fetches the LATEST
        # committed version of a row it is about to lock, even under
        # REPEATABLE READ (the EvalPlanQual mechanism), so locking the
        # existing quant rows here forces a competing writer to either
        # block until this transaction ends, or fail with a serialization
        # error on commit if it already read a now-stale version. This
        # protects every row this apply would actually touch which has a
        # pre-existing quant. It does NOT protect a location/product
        # combination with NO existing quant row yet (there is nothing to
        # lock in advance) -- closing that remaining gap completely would
        # require an instance-wide advisory lock that every other FBA-
        # stock-writing code path in this module would also need to
        # acquire, which is a broad, invasive change out of scope for this
        # phase's smallest-safe-fix instruction; it is reported as a known,
        # unmitigated residual risk rather than silently assumed fixed.
        to_write = [row for row in rows if row['needs_change']]
        quant_ids_to_lock = []
        for row in to_write:
            self.env.cr.execute(
                'SELECT id FROM stock_quant WHERE product_id = %s AND location_id = %s '
                'AND company_id = %s AND lot_id IS NULL AND package_id IS NULL '
                'AND owner_id IS NULL FOR UPDATE',
                [row['product'].id, row['location'].id, self.company_id.id],
            )
            quant_ids_to_lock += [r[0] for r in self.env.cr.fetchall()]
        if quant_ids_to_lock:
            self.env['stock.quant'].sudo().browse(quant_ids_to_lock).invalidate_recordset()

        # Re-verify staleness a second time, as the very last check before
        # the write loop. This DOES catch a stock move that landed in the
        # gap within THIS SAME transaction's own earlier processing (e.g. a
        # retry path), but -- per the REPEATABLE READ limitation above --
        # cannot by itself catch one committed by a genuinely different,
        # concurrent transaction; the row-lock above is what actually
        # protects the realistic concurrent case where the target quant
        # already exists.
        fba_location_ids = [loc.id for loc in self._opening_balance_locations().values()]
        reference_at = self._opening_balance_reference_at(run)
        if self._opening_balance_intervening_moves_count(fba_location_ids, reference_at):
            raise UserError(_(
                'A stock move affecting FBA locations completed while this opening '
                'balance was being applied. Nothing was written -- take a fresh audit '
                'run and retry.'
            ))

        Quant = self.env['stock.quant'].sudo().with_company(self.company_id).with_context(
            inventory_mode=True,
        )
        changed = 0
        for row in to_write:
            Quant.create({
                'product_id': row['product'].id,
                'location_id': row['location'].id,
                'inventory_quantity_auto_apply': row['target'],
            })
            changed += 1

        zero_cost = sorted({
            row['product'].display_name for row in rows if row['needs_change'] and row['cost'] == 0.0
        })
        vals = {
            'opening_balance_run_id': run.id,
            'opening_balance_applied_at': fields.Datetime.now(),
        }
        if not self.fba_sale_stock_cutover_at:
            vals['fba_sale_stock_cutover_at'] = snapshot_at
        self.sudo().write(vals)
        self.env['amazon.opening.balance.log'].sudo().create({
            'instance_id': self.id, 'company_id': self.company_id.id, 'run_id': run.id,
            'snapshot_at': snapshot_at,
            'applied_by': self.env.user.id, 'adjustments_count': changed,
            'include_customer_orders': include_customer_orders,
            'forced': force, 'reason': reason or False,
        })
        # amazon.instance does not inherit mail.thread -- the durable record
        # of this application is the amazon.opening.balance.log row created
        # above, not a chatter note. This is still logged for operational
        # visibility in the server log.
        _logger.info(
            "FBA opening balance applied for instance %s from run %s (snapshot %s): "
            "%s stock adjustments, %s zero-cost product(s).",
            self.display_name, run.display_name, snapshot_at, changed, len(zero_cost),
        )
        return {
            'adjustments': changed, 'unmapped_skus': unmapped,
            'zero_cost_products': zero_cost, 'snapshot_at': snapshot_at,
        }

    def action_open_opening_balance_wizard(self):
        self.ensure_one()
        self._check_opening_balance_access()
        wizard = self.env['amazon.opening.balance.wizard'].create({'instance_id': self.id})
        return {
            'type': 'ir.actions.act_window', 'res_model': wizard._name,
            'res_id': wizard.id, 'view_mode': 'form', 'target': 'new',
            'name': _('FBA Opening Balance'),
        }
