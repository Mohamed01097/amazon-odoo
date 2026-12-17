"""Durable queue applying verified Shopify order-creation webhooks to Odoo.

The webhook controller only verifies the HMAC signature and stores the
identifying fields of the order; all business work happens here, driven by
cron, so a slow or failing import can never delay or lose an inbound Shopify
delivery.

Unlike the Wix connector, the webhook payload itself is treated only as a
trigger carrying the order's identifiers (``id`` and ``admin_graphql_api_id``)
-- the webhook body is Shopify's older REST-shaped JSON, whose exact field
names were not re-verified for this project. The actual order data this
module relies on is fetched fresh via one GraphQL ``order(id:)`` query per
job, against fields verified directly against the 2026-10 schema, so the
connector only ever depends on one, already-verified, data shape.
"""

import json
import logging
from datetime import timedelta, timezone

from dateutil import parser as date_parser

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from .shopify_api import sanitize_for_log

_logger = logging.getLogger(__name__)

MAX_RETRY_COUNT = 5
RETRY_BACKOFF_BASE_MINUTES = 2

ORDER_QUERY = """
    query GetOrderForImport($id: ID!) {
        order(id: $id) {
            id
            legacyResourceId
            name
            createdAt
            cancelledAt
            note
            currencyCode
            displayFinancialStatus
            displayFulfillmentStatus
            paymentGatewayNames
            tags
            customer {
                firstName
                lastName
                email
                phone
            }
            billingAddress {
                firstName
                lastName
                name
                address1
                address2
                city
                provinceCode
                countryCodeV2
                zip
                phone
                company
            }
            shippingAddress {
                firstName
                lastName
                name
                address1
                address2
                city
                provinceCode
                countryCodeV2
                zip
                phone
                company
            }
            totalPriceSet { shopMoney { amount currencyCode } }
            subtotalPriceSet { shopMoney { amount currencyCode } }
            totalTaxSet { shopMoney { amount currencyCode } }
            totalDiscountsSet { shopMoney { amount currencyCode } }
            totalShippingPriceSet { shopMoney { amount currencyCode } }
            lineItems(first: 250) {
                pageInfo { hasNextPage }
                nodes {
                    id
                    name
                    quantity
                    sku
                    variant {
                        id
                        sku
                        barcodes(first: 1) { nodes { value } }
                    }
                    originalUnitPriceSet { shopMoney { amount currencyCode } }
                    discountedUnitPriceSet { shopMoney { amount currencyCode } }
                }
            }
        }
    }
"""


class ShopifyOrderImportJob(models.Model):
    _name = 'shopify.order.import.job'
    _description = 'Shopify Order Import Job'
    _order = 'create_date desc, id desc'

    instance_id = fields.Many2one(
        'shopify.instance', string='Connection', required=True, index=True, ondelete='cascade',
    )
    company_id = fields.Many2one(related='instance_id.company_id', store=True, index=True)

    state = fields.Selection([
        ('draft', 'Queued'),
        ('done', 'Done'),
        ('ignored', 'Ignored'),
        ('failed', 'Failed'),
        # PROD-005B: a pre-cutover order with no recorded owner -- held,
        # unimported, pending a human decision. Never auto-retried (the
        # cron's claim loop only ever picks up 'draft'), and never
        # silently discarded.
        ('needs_review', 'Needs Review (Pre-Cutover)'),
    ], default='draft', required=True, index=True)

    shopify_order_id = fields.Char(
        string='Shopify Order ID', index=True,
        help="Shopify's numeric order id, from the webhook's 'id' field. "
             "Unique per connection -- this is what makes a duplicate "
             "delivery of the same order's creation event a no-op.",
    )
    shopify_order_gid = fields.Char(
        string='Shopify Order GID',
        help="GraphQL global id (gid://shopify/Order/...), used to fetch the "
             "authoritative order data via the Admin GraphQL API.",
    )
    shopify_webhook_id = fields.Char(
        string='Shopify Webhook ID', index=True,
        help="The X-Shopify-Webhook-Id header of the delivery that created "
             "this job, if any. Shopify documents this as the value to "
             "deduplicate webhook deliveries on. Empty for a job created by "
             "the missed-order recovery sweep rather than a live webhook.",
    )
    raw_webhook_json = fields.Text(
        string='Raw Webhook Payload',
        help="The verified webhook body, stored verbatim for audit. Not used "
             "as the source of order data -- see the module docstring.",
    )

    sale_order_id = fields.Many2one('sale.order', string='Sale Order', readonly=True)
    sync_log_id = fields.Many2one('shopify.sync.log', string='Sync Log', readonly=True)

    next_run_at = fields.Datetime(index=True)
    retry_count = fields.Integer(default=0)
    last_error_message = fields.Text(readonly=True)

    # Two independent uniqueness guarantees, deliberately not collapsed into
    # one: a webhook id dedupes *deliveries*; an order id dedupes *orders*.
    # A recovery-sourced job has no webhook id (NULL, and Postgres allows
    # multiple NULLs in a UNIQUE constraint), so it still relies on the order
    # id constraint to merge safely with anything a webhook already queued.
    _shopify_webhook_unique_per_instance = models.Constraint(
        'UNIQUE (instance_id, shopify_webhook_id)',
        'This Shopify webhook delivery has already been recorded for this connection.',
    )
    _shopify_order_unique_per_instance = models.Constraint(
        'UNIQUE (instance_id, shopify_order_id)',
        'This Shopify order has already been imported for this connection.',
    )

    # ------------------------------------------------------------------
    # Shared queueing (webhook controller and missed-order recovery)
    # ------------------------------------------------------------------

    @api.model
    def _queue_job(self, instance, shopify_order_id, shopify_order_gid, shopify_webhook_id, raw_payload=None):
        """Create a job, tolerating a concurrent duplicate delivery.

        Deduplication is on the webhook id when one is available (the
        webhook controller's path); a recovery-sourced job has none, so it
        relies on the order-id constraint instead. Either way, a concurrent
        duplicate create raises on the unique constraint, which is treated
        as the desired idempotent "someone else already queued it" outcome,
        not an error.
        """
        Job = self.sudo()
        dedupe_domain = [('instance_id', '=', instance.id)]
        if shopify_webhook_id:
            dedupe_domain.append(('shopify_webhook_id', '=', shopify_webhook_id))
        else:
            dedupe_domain.append(('shopify_order_id', '=', shopify_order_id))
        if Job.search(dedupe_domain, limit=1):
            return False

        try:
            with self.env.cr.savepoint():
                return Job.create({
                    'instance_id': instance.id,
                    'shopify_order_id': shopify_order_id,
                    'shopify_order_gid': shopify_order_gid,
                    'shopify_webhook_id': shopify_webhook_id or False,
                    'raw_webhook_json': (
                        json.dumps(sanitize_for_log(raw_payload)) if raw_payload else False
                    ),
                })
        except Exception:
            if Job.search_count([
                ('instance_id', '=', instance.id), ('shopify_order_id', '=', shopify_order_id),
            ]):
                return False
            raise

    # ------------------------------------------------------------------
    # Cron entry point
    # ------------------------------------------------------------------

    @api.model
    def cron_process_order_import_jobs(self, limit=20):
        """Claim and process queued jobs.

        ``FOR UPDATE SKIP LOCKED`` lets several cron workers drain the queue
        concurrently without two of them claiming the same row.
        ``flush_all()`` is required immediately before the raw-SQL claim:
        because the claim bypasses the ORM, a job just written by the ORM in
        this same transaction would otherwise be invisible to this SELECT
        until flushed.
        """
        now = fields.Datetime.now()
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT id
              FROM shopify_order_import_job
             WHERE state = 'draft'
               AND (next_run_at IS NULL OR next_run_at <= %s)
             ORDER BY COALESCE(next_run_at, create_date), id
             FOR UPDATE SKIP LOCKED
             LIMIT %s
        """, [now, limit])
        job_ids = [row[0] for row in self.env.cr.fetchall()]
        if not job_ids:
            return False

        for job in self.browse(job_ids):
            try:
                with self.env.cr.savepoint():
                    job._process_job()
            except Exception as exc:  # noqa: BLE001 - recorded on the job
                _logger.exception("Shopify order import job %s failed", job.id)
                job._mark_failed(str(exc))
        return True

    # ------------------------------------------------------------------
    # Processing
    # ------------------------------------------------------------------

    def _process_job(self):
        self.ensure_one()
        instance = self.instance_id

        if not instance.order_import_enabled:
            self._defer(_("Order import is disabled for this connection."))
            return

        log = self.env['shopify.sync.log'].log_start(instance, 'order_import', source=self)
        self.sudo().write({'sync_log_id': log.id})

        existing = self._find_sale_order()
        if existing:
            # A redelivery, or a recovery sweep re-finding an order a
            # webhook already imported.
            self.sudo().write({'state': 'done', 'sale_order_id': existing.id, 'next_run_at': False})
            log.log_success(_("Order already imported as %s.", existing.name))
            return

        data = self._fetch_order_data()

        # PROD-005B: ownership must be resolved before any cancellation
        # check or sale-order creation -- this is the one authoritative
        # choke point every path (live webhook, delayed/duplicate
        # delivery, recovery sweep, manual retry) converges on, per the
        # module docstring. Uses Shopify's own authoritative createdAt
        # (just fetched above), never a webhook receipt time.
        outcome, detail = self._resolve_ownership(instance, data)
        if outcome == 'fail_closed':
            raise ValueError(detail)
        if outcome == 'excluded':
            self._mark_ignored_excluded(detail)
            log.log_success(_(
                "Shopify order %(name)s is excluded on this connection "
                "(owned by another database); no sale order was created.",
                name=data.get('order_name') or self.shopify_order_id,
            ))
            return
        if outcome == 'needs_review':
            self._mark_needs_review(detail)
            log.log_success(_(
                "Shopify order %(name)s predates this connection's "
                "production cutover and is not recorded as owned "
                "elsewhere; held for manual review, no sale order was "
                "created.",
                name=data.get('order_name') or self.shopify_order_id,
            ))
            return

        # QA-012: the authoritative fetch above already carries Shopify's own
        # cancellation flag. An order cancelled before this, its first-ever
        # import attempt, must never become a confirmed sale.order -- no
        # delivery, no stock reservation, no invoice/payment path should ever
        # open for it. This check must run before any line is built or any
        # order is created, for every path that reaches _process_job(): a
        # live webhook, a missed-order recovery sweep, a manual retry, or a
        # delayed cron run -- there is only this one creation choke point, so
        # placing the check here covers all of them by construction.
        if data.get('cancelled_at'):
            self._mark_ignored_cancelled(data)
            log.log_success(_(
                "Shopify order %(name)s was already cancelled "
                "(cancelled_at=%(cancelled_at)s) before import; no sale "
                "order was created.",
                name=data.get('order_name') or self.shopify_order_id,
                cancelled_at=data['cancelled_at'],
            ))
            return

        order = self._create_sale_order(data)
        self._write_status_fields(order, data)
        self.sudo().write({
            'state': 'done',
            'sale_order_id': order.id,
            'next_run_at': False,
            'last_error_message': False,
        })
        log.log_success(_("Created sale order %s.", order.name))

    def _mark_ignored_cancelled(self, data):
        """Terminal, non-retried outcome for a Shopify order that was already
        cancelled before this, its first-ever import attempt (QA-012).

        No sale order, delivery, stock reservation, invoice, or payment is
        ever created for it. Setting a terminal ``state`` (not ``draft``)
        means the cron claim loop's ``WHERE state = 'draft'`` can never pick
        this job up again, so it is not retried indefinitely; a later
        duplicate webhook or recovery sweep for the same order id finds this
        same job row via ``_queue_job``'s existing dedupe check and is a
        no-op, so the cancelled order can never be queued a second time
        either. The Shopify order id/gid and (for a webhook-sourced job) the
        raw webhook payload remain on this row, already stored before this
        method ever runs -- the full audit trail for a cancelled order is
        this one row.

        Residual race, by design not closed here: Shopify could cancel the
        order *after* this authoritative fetch but before this write
        commits. Ongoing cancellation sync for an order already past this
        point is explicitly out of scope (QA-011/QA-012).
        """
        self.ensure_one()
        self.sudo().write({
            'state': 'ignored',
            'next_run_at': False,
            'last_error_message': _(
                "Shopify order %(name)s was already cancelled on Shopify "
                "(cancelled_at=%(cancelled_at)s) before this import job's "
                "authoritative fetch; no sale order, delivery, or stock "
                "reservation was created for it.",
                name=data.get('order_name') or self.shopify_order_id,
                cancelled_at=data.get('cancelled_at'),
            ),
        })

    # ------------------------------------------------------------------
    # PROD-005B: cross-database cutover ownership
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_shopify_datetime(value):
        """Parse an ISO-8601 Shopify timestamp (any offset, or 'Z') into a
        naive UTC datetime -- Odoo's own Datetime convention, and directly
        comparable to ``shopify.instance.production_cutover_at``. Returns
        None, never a guess, for anything missing or unparseable; callers
        must fail closed on None when an ownership boundary is configured.
        """
        if not value:
            return None
        try:
            parsed = date_parser.isoparse(value)
        except (ValueError, TypeError):
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    def _resolve_ownership(self, instance, data):
        """Decide whether this connection may import this order.

        Precedence, checked in this exact order (correction: explicit
        exclusions were previously only consulted for a pre-cutover
        order, which let a post-cutover timestamp silently override a
        deliberate exclusion decision -- an explicit "this order belongs
        to another database" record must never be overridden by a
        timestamp, in either direction):

        1. ``('excluded', reason)``: the order id is recorded under
           ``shopify.order.ownership.exclusion`` for this connection --
           checked FIRST, unconditionally, regardless of any cutover
           timestamp and even when ``production_cutover_at`` is unset
           entirely. An explicit exclusion is never removed or
           disregarded automatically.
        2. ``('allowed', None)``: not excluded, and no boundary is
           configured on this connection (the default) -- this is the
           *only* outcome for every instance that never sets
           ``production_cutover_at``, so existing behavior for
           unrestricted instances is completely unchanged.
        3. ``('fail_closed', detail)``: not excluded, a boundary IS
           configured, and Shopify's authoritative ``createdAt`` could
           not be parsed -- never guessed.
        4. ``('needs_review', detail)``: not excluded, a boundary is
           configured, and the order's authoritative creation time is
           strictly before it.
        5. ``('allowed', None)``: not excluded, a boundary is
           configured, and the order's creation time is on or after it
           (inclusive) -- this connection's own production order.
        """
        self.ensure_one()
        exclusion = self.env['shopify.order.ownership.exclusion'].sudo().search([
            ('instance_id', '=', instance.id),
            ('shopify_order_id', '=', self.shopify_order_id),
        ], limit=1)
        if exclusion:
            return ('excluded', exclusion.reason)

        cutover_at = instance.sudo().production_cutover_at
        if not cutover_at:
            return ('allowed', None)

        created_at_utc = self._parse_shopify_datetime(data.get('created_at'))
        if created_at_utc is None:
            return ('fail_closed', _(
                "Ownership boundary is configured for this connection "
                "(production cutover %(cutover)s UTC) but Shopify's "
                "authoritative createdAt (%(raw)r) for order %(name)s could "
                "not be parsed. Failing closed: not imported.",
                cutover=cutover_at, raw=data.get('created_at'),
                name=data.get('order_name') or self.shopify_order_id,
            ))

        # Inclusive lower bound: on or after cutover is this connection's
        # own production order.
        if created_at_utc >= cutover_at:
            return ('allowed', None)

        return ('needs_review', _(
            "Order %(name)s was created %(created)s UTC, before this "
            "connection's production cutover (%(cutover)s UTC), and is "
            "not recorded as owned by another database. Held for manual "
            "review -- not auto-imported.",
            name=data.get('order_name') or self.shopify_order_id,
            created=created_at_utc, cutover=cutover_at,
        ))

    def _mark_ignored_excluded(self, reason):
        """Terminal outcome for a pre-cutover order explicitly recorded as
        owned by another database. Mirrors ``_mark_ignored_cancelled``'s
        reasoning exactly: a terminal state means the cron's own
        ``WHERE state = 'draft'`` claim can never re-pick this job up,
        and a later duplicate delivery or recovery-sweep re-find is
        already a no-op via ``_queue_job``'s own dedupe check finding
        this same row.
        """
        self.ensure_one()
        self.sudo().write({
            'state': 'ignored',
            'next_run_at': False,
            'last_error_message': _(
                "Excluded: this order belongs to another database. %(reason)s",
                reason=reason,
            ),
        })

    def _mark_needs_review(self, detail):
        """Held, unimported, pending a human decision -- see
        ``_resolve_ownership``'s ``needs_review`` outcome.
        """
        self.ensure_one()
        self.sudo().write({
            'state': 'needs_review',
            'next_run_at': False,
            'last_error_message': detail,
        })

    def _find_sale_order(self):
        self.ensure_one()
        return self.env['sale.order'].sudo().search([
            ('shopify_instance_id', '=', self.instance_id.id),
            ('shopify_order_id', '=', self.shopify_order_id),
        ], limit=1)

    # ------------------------------------------------------------------
    # Fetch + extraction
    # ------------------------------------------------------------------

    def _fetch_order_data(self):
        """Pull the authoritative order data from the Admin GraphQL API."""
        self.ensure_one()
        if not self.shopify_order_gid:
            raise ValueError(_("This job has no Shopify order GID to fetch."))

        result = self.instance_id._graphql(ORDER_QUERY, {'id': self.shopify_order_gid})
        order = (result or {}).get('order')
        if not order:
            raise ValueError(_(
                "Shopify order %(gid)s could not be retrieved. It may have been "
                "deleted, or this connection's access token may lack the "
                "read_orders scope.",
                gid=self.shopify_order_gid,
            ))

        line_items_conn = order.get('lineItems') or {}
        if (line_items_conn.get('pageInfo') or {}).get('hasNextPage'):
            raise ValueError(_(
                "Shopify order %(name)s has more than 250 line items; this "
                "exceeds what this connector currently fetches in one page.",
                name=order.get('name'),
            ))

        customer = order.get('customer') or {}
        shipping_address = order.get('shippingAddress') or {}
        billing_address = order.get('billingAddress') or {}

        return {
            'order_gid': order.get('id'),
            'shopify_order_id': str(order.get('legacyResourceId') or ''),
            'order_name': order.get('name'),
            'created_at': order.get('createdAt'),
            'cancelled_at': order.get('cancelledAt'),
            'note': order.get('note'),
            'currency_code': order.get('currencyCode'),
            'financial_status': order.get('displayFinancialStatus'),
            'fulfillment_status': order.get('displayFulfillmentStatus'),
            'payment_gateway_names': order.get('paymentGatewayNames') or [],
            'customer': customer,
            'shipping_address': shipping_address,
            'billing_address': billing_address,
            'line_items': (line_items_conn.get('nodes') or []),
            'total_amount': self._money(order.get('totalPriceSet')),
            'subtotal_amount': self._money(order.get('subtotalPriceSet')),
            'tax_amount': self._money(order.get('totalTaxSet')),
            'discount_amount': self._money(order.get('totalDiscountsSet')),
            'shipping_amount': self._money(order.get('totalShippingPriceSet')),
        }

    @staticmethod
    def _money(money_bag):
        """Read a Shopify ``MoneyBag``'s shop-currency amount (a string)."""
        if not isinstance(money_bag, dict):
            return 0.0
        shop_money = money_bag.get('shopMoney') or {}
        try:
            return float(shop_money.get('amount') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    # ------------------------------------------------------------------
    # Partner resolution
    # ------------------------------------------------------------------

    def _resolve_partner(self, data):
        """Find or create the customer for this order.

        Protected customer data (name, email, phone, address) can come back
        from Shopify as ``null`` with an otherwise-successful HTTP 200 if
        this app's install is not approved for that field -- Shopify does
        not fail the request, it just omits the data. Silently creating a
        partner with no name, email, phone or address in that situation
        would hide a real access-scope problem behind a technically
        "successful" import, so it is treated as a hard failure instead.
        """
        self.ensure_one()
        Partner = self.env['res.partner']
        customer = data.get('customer') or {}
        address = data.get('shipping_address') or data.get('billing_address') or {}

        email = (customer.get('email') or '').strip()
        name = ' '.join(
            part for part in (customer.get('firstName'), customer.get('lastName')) if part
        ).strip() or (address.get('name') or '').strip()
        phone = (customer.get('phone') or address.get('phone') or '').strip()
        address_vals = self._build_partner_address_vals(address)

        if not email and not name and not phone and not address_vals:
            raise ValueError(_(
                "Shopify returned no customer name, email, phone or address for "
                "order %(name)s. This usually means the app's access to "
                "protected customer data has not been approved for this store "
                "-- verify the granted scopes and protected-data access level "
                "before retrying.",
                name=data.get('order_name'),
            ))

        if email:
            partner = Partner.search([('email', '=ilike', email)], limit=1)
            if partner:
                fill_vals = {
                    field: value for field, value in address_vals.items()
                    if not partner[field]
                }
                if phone and not partner.phone:
                    fill_vals['phone'] = phone
                if fill_vals:
                    partner.sudo().write(fill_vals)
                self._maybe_resolve_bosta_location(partner)
                return partner

        partner = Partner.create({
            'name': name or email or phone,
            'email': email or False,
            'phone': phone or False,
            'company_id': False,
            **address_vals,
        })
        self._maybe_resolve_bosta_location(partner)
        return partner

    def _maybe_resolve_bosta_location(self, partner):
        """Resolve Bosta City/Zone/District on import, if Bosta is installed.

        Exact port of the Wix connector's own ``_maybe_resolve_bosta_location``
        (SHOPIFY-008: reuse, not redesign, the established pattern). This
        module has no manifest dependency on any carrier module, so the call
        is duck-typed: if ``sdlc_bosta_connector`` is not installed,
        ``bosta.instance`` is not a registered model and this is a silent
        no-op.

        Resolving here, at import time, rather than lazily inside a Bosta
        shipment job's own savepoint, means a failed booking attempt still
        leaves the resolved (or correctly left-unresolved) City/Zone/District
        visible on the contact for a human to see and correct -- exactly the
        reasoning already documented in the Wix connector for this choice.

        Known, inherited limitation (not introduced here): for an existing
        contact matched by email, address fields are filled only where
        blank (see ``_resolve_partner``), so a repeat customer whose new
        order ships to a genuinely different address will not get that new
        address's Bosta location -- the contact's first-ever resolution
        persists. This is the same trade-off the Wix connector already
        makes for the same reason (never overwrite a manually-curated
        contact); fixing it is a redesign question for a future phase, not
        something to special-case here.
        """
        self.ensure_one()
        if 'bosta.instance' not in self.env:
            return
        instance = self.env['bosta.instance'].sudo().search(
            [('active', '=', True)], limit=1,
        )
        if not instance:
            return
        try:
            partner._resolve_bosta_location(instance)
        except Exception:  # noqa: BLE001 - must never block order import
            _logger.exception(
                "Could not resolve Bosta location for partner %s", partner.id,
            )

    def _build_partner_address_vals(self, address):
        """Map a Shopify ``MailingAddress`` onto ``res.partner`` address fields."""
        if not isinstance(address, dict):
            return {}
        vals = {}
        if address.get('address1'):
            vals['street'] = address['address1']
        if address.get('address2'):
            vals['street2'] = address['address2']
        if address.get('city'):
            vals['city'] = address['city']
        if address.get('zip'):
            vals['zip'] = address['zip']
        country_code = address.get('countryCodeV2')
        if country_code:
            country = self.env['res.country'].search(
                [('code', '=ilike', country_code)], limit=1,
            )
            if country:
                vals['country_id'] = country.id
        province_code = address.get('provinceCode')
        if province_code and vals.get('country_id'):
            state = self.env['res.country.state'].search([
                ('country_id', '=', vals['country_id']),
                ('code', '=ilike', province_code),
            ], limit=1)
            if state:
                vals['state_id'] = state.id
        return vals

    # ------------------------------------------------------------------
    # Product resolution: SKU and/or barcode, never auto-created, never guessed
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_identifier(value):
        """Normalize a SKU/barcode for comparison without ever altering its
        content -- no numeric cast, so leading zeros are never dropped."""
        if value is None:
            return ''
        return str(value).strip()

    @staticmethod
    def _extract_barcode(variant):
        """Read the first barcode from a variant's ``barcodes`` connection.

        ``ProductVariant.barcode`` (singular) is deprecated as of this
        project's verified 2026-10 schema check; ``barcodes`` is the
        supported replacement, a connection of up to 20 per variant. Each
        node's actual value field is named ``value`` -- confirmed by live
        schema introspection (``__type(name: "ProductVariantBarcode")``)
        during this change, after an initial assumption of a ``barcode``
        field name on the node was rejected by the real API with
        ``undefinedField``. Odoo has exactly one ``barcode`` field per
        product, so only the connection's first entry is used.
        """
        nodes = ((variant or {}).get('barcodes') or {}).get('nodes') or []
        for node in nodes:
            barcode = (node or {}).get('value')
            if barcode:
                return barcode
        return ''

    def _find_products_by_identifier(self, field_name, value):
        """Search ``product.product`` by exactly one field, or return an
        empty recordset for an empty identifier -- never matched against
        anything, per the "never match empty identifiers" rule. Scoped to
        the connection's company and to products eligible for sale.
        """
        self.ensure_one()
        if not value:
            return self.env['product.product']
        instance = self.instance_id
        return self.env['product.product'].search([
            (field_name, '=', value),
            ('company_id', 'in', (instance.company_id.id, False)),
            ('sale_ok', '=', True),
        ])

    def _resolve_product(self, line):
        """Map one Shopify line item to an Odoo product by SKU and/or barcode.

        Never auto-creates, never modifies an existing product's identifiers,
        never guesses on an ambiguous or conflicting match -- all three fail
        the import loudly, with both identifiers named in the error where
        available, rather than risk mismapping a sale.

        Resolution order:
        - Both identifiers present, both resolve, and they share exactly one
          common product -> that product (this covers both "they fully
          agree" and "each alone was ambiguous but together aren't").
        - Both present, both resolve to disjoint products, and the SKU
          uniquely matches a product with NO barcode configured ->
          owner-approved SKU fallback (UNIFIED-005): the SKU match is
          trusted and the unrelated barcode-matched product is ignored.
        - Both present, both resolve to disjoint products, and the
          SKU-matched product DOES have a (disagreeing) barcode ->
          identifier conflict, fails.
        - One identifier present but unmatched (or missing) while the other
          uniquely matches, with no other identifier contradicting it ->
          the unique match, per the documented SKU/barcode fallback rules.
        - Anything left over (nothing matches either identifier; an
          identifier that matches more than one product with nothing to
          disambiguate it) -> fails, loudly, naming what was tried.
        """
        self.ensure_one()
        variant = line.get('variant') or {}
        sku = self._clean_identifier(line.get('sku') or variant.get('sku'))
        barcode = self._clean_identifier(self._extract_barcode(variant))
        name = line.get('name') or '?'

        if not sku and not barcode:
            raise ValueError(_(
                "A Shopify line item (%(name)s) has no SKU and no barcode, so "
                "it cannot be mapped to an Odoo product.",
                name=name,
            ))

        sku_matches = self._find_products_by_identifier('default_code', sku)
        barcode_matches = self._find_products_by_identifier('barcode', barcode)

        def _conflict():
            return ValueError(_(
                "SKU %(sku)s and barcode %(barcode)s for line item %(name)s "
                "resolve to different Odoo products. This identifier conflict "
                "must be resolved before import.",
                sku=sku or '(none)', barcode=barcode or '(none)', name=name,
            ))

        def _ambiguous(detail):
            return ValueError(_(
                "Could not uniquely match line item %(name)s (SKU %(sku)s, "
                "barcode %(barcode)s) to one Odoo product: %(detail)s.",
                name=name, sku=sku or '(none)', barcode=barcode or '(none)', detail=detail,
            ))

        def _no_match():
            return ValueError(_(
                "No Odoo product matches SKU %(sku)s or barcode %(barcode)s "
                "used by line item %(name)s. Create or correct the product "
                "mapping, then retry.",
                sku=sku or '(none)', barcode=barcode or '(none)', name=name,
            ))

        if sku and barcode:
            if sku_matches and barcode_matches:
                common = sku_matches & barcode_matches
                if len(common) == 1:
                    return common
                if not common:
                    # Owner-approved fallback (UNIFIED-005): a SKU that
                    # uniquely identifies a product with NO barcode of its
                    # own is trusted over an incoming barcode that happens
                    # to belong to a different, unrelated product -- that
                    # other product's barcode was never a claim about this
                    # one. A SKU match whose product DOES have a barcode
                    # (and it disagrees) still falls through to _conflict().
                    if len(sku_matches) == 1 and not sku_matches.barcode:
                        _logger.info(
                            "Shopify line %s: SKU %s uniquely matches Odoo "
                            "product id %s which has no barcode configured; "
                            "accepting the SKU match even though the "
                            "incoming barcode %s resolves to a different "
                            "product (owner-approved SKU fallback rule, "
                            "UNIFIED-005).",
                            name, sku, sku_matches.id, barcode,
                        )
                        return sku_matches
                    raise _conflict()
                raise _ambiguous(_(
                    "both identifiers still match more than one common product"
                ))
            if sku_matches and not barcode_matches:
                if len(sku_matches) == 1:
                    return sku_matches
                raise _ambiguous(_(
                    "the SKU alone matches more than one product, and the "
                    "barcode matched none"
                ))
            if barcode_matches and not sku_matches:
                if len(barcode_matches) == 1:
                    return barcode_matches
                raise _ambiguous(_(
                    "the barcode alone matches more than one product, and "
                    "the SKU matched none"
                ))
            raise _no_match()

        if sku:
            if len(sku_matches) == 1:
                return sku_matches
            if not sku_matches:
                raise _no_match()
            raise _ambiguous(_(
                "the SKU matches more than one product and no barcode was "
                "available to disambiguate"
            ))

        if len(barcode_matches) == 1:
            return barcode_matches
        if not barcode_matches:
            raise _no_match()
        raise _ambiguous(_(
            "the barcode matches more than one product and no SKU was "
            "available to disambiguate"
        ))

    def _build_order_line_vals(self, line):
        product = self._resolve_product(line)
        quantity = line.get('quantity')
        try:
            quantity = float(quantity)
        except (TypeError, ValueError):
            quantity = 0.0
        if quantity <= 0:
            raise ValueError(_("A Shopify line item has a non-positive quantity."))

        # The discounted unit price already nets out line-level discounts,
        # so no separate negative line is needed for those -- only the
        # order-level remainder (see _build_discount_line) is still unpriced.
        price_unit = self._money(line.get('discountedUnitPriceSet'))
        if not price_unit:
            price_unit = self._money(line.get('originalUnitPriceSet'))

        return {
            'product_id': product.id,
            'product_uom_qty': quantity,
            'price_unit': price_unit,
            'tax_ids': self._line_taxes(),
        }

    def _line_taxes(self):
        """Taxes to put on an imported line.

        Odoo would otherwise apply each product's own default tax on top of
        the price Shopify already quoted. The tax is therefore explicit: the
        one configured on the connection, or none at all -- Shopify's own
        totalTaxSet is used only to verify the total (see _verify_total),
        never to auto-derive a tax line, since Egyptian VAT treatment for
        this store has not been confirmed.
        """
        self.ensure_one()
        tax = self.instance_id.sales_tax_id
        return [(6, 0, tax.ids if tax else [])]

    def _build_shipping_line(self, data):
        self.ensure_one()
        amount = data.get('shipping_amount') or 0.0
        if not amount:
            return None
        product = self.instance_id._get_shipping_product()
        return {
            'product_id': product.id,
            'name': product.name,
            'product_uom_qty': 1,
            'price_unit': amount,
            'tax_ids': self._line_taxes(),
        }

    def _build_discount_line(self, data):
        """Order-level discount remainder, as a single negative line.

        Shopify's ``totalDiscountsSet`` is the sum of every discount on the
        order, including line-level ones already absorbed into each line's
        discounted unit price. Subtracting the line-level portion here
        avoids double-counting; ``_verify_total`` is the final safety net if
        this arithmetic and Shopify's own total still disagree.
        """
        self.ensure_one()
        line_level_discount = 0.0
        for line in data.get('line_items') or []:
            try:
                qty = float(line.get('quantity') or 0)
            except (TypeError, ValueError):
                qty = 0.0
            original = self._money(line.get('originalUnitPriceSet'))
            discounted = self._money(line.get('discountedUnitPriceSet'))
            line_level_discount += max(0.0, original - discounted) * qty

        remainder = (data.get('discount_amount') or 0.0) - line_level_discount
        if remainder <= 0.0:
            return None
        product = self.instance_id._get_discount_product()
        return {
            'product_id': product.id,
            'name': _("Shopify discount"),
            'product_uom_qty': 1,
            'price_unit': -abs(remainder),
            'tax_ids': self._line_taxes(),
        }

    # ------------------------------------------------------------------
    # Order creation
    # ------------------------------------------------------------------

    def _create_sale_order(self, data):
        """Create and confirm the sale order for a Shopify order.

        Confirmation is the standard ``action_confirm()``, the same pattern
        the Wix connector uses: Odoo creates the delivery from the order's
        own warehouse, and nothing here touches stock directly. Leaving
        ``carrier_id`` unset (the default, see ``shopify.instance.
        default_carrier_id``) means the existing Bosta connector has no
        trigger to act on at all this phase.
        """
        self.ensure_one()
        instance = self.instance_id
        if not data.get('line_items'):
            raise ValueError(_("The Shopify order has no line items."))

        partner = self._resolve_partner(data)
        line_vals = [self._build_order_line_vals(line) for line in data['line_items']]

        shipping_line = self._build_shipping_line(data)
        if shipping_line:
            line_vals.append(shipping_line)
        discount_line = self._build_discount_line(data)
        if discount_line:
            line_vals.append(discount_line)

        order_vals = {
            'partner_id': partner.id,
            'company_id': instance.company_id.id,
            'origin': _("Shopify %s", data.get('order_name') or data['shopify_order_id']),
            'order_line': [(0, 0, vals) for vals in line_vals],
            'shopify_instance_id': instance.id,
            'shopify_order_id': data['shopify_order_id'],
            'shopify_order_gid': data.get('order_gid'),
        }
        if instance.default_warehouse_id:
            order_vals['warehouse_id'] = instance.default_warehouse_id.id
        if instance.default_pricelist_id:
            order_vals['pricelist_id'] = instance.default_pricelist_id.id
        if instance.default_fiscal_position_id:
            order_vals['fiscal_position_id'] = instance.default_fiscal_position_id.id
        if instance.default_sales_team_id:
            order_vals['team_id'] = instance.default_sales_team_id.id
        if instance.default_carrier_id:
            order_vals['carrier_id'] = instance.default_carrier_id.id

        currency_code = data.get('currency_code')
        if currency_code:
            currency = self.env['res.currency'].search([('name', '=', currency_code)], limit=1)
            if currency:
                order_vals['currency_id'] = currency.id

        order = self.env['sale.order'].create(order_vals)
        self._verify_total(order, data)
        order.action_confirm()
        return order

    def _verify_total(self, order, data):
        """Compare the Odoo total against the total Shopify reported."""
        self.ensure_one()
        reported = data.get('total_amount') or 0.0
        if not reported:
            order.sudo().write({'shopify_review_needed': True})
            order.message_post(body=_(
                "Shopify sent no order total, so the Odoo total could not be "
                "verified against it. Please check the amounts."
            ))
            return

        instance = self.instance_id
        difference = order.amount_total - reported
        if abs(difference) <= (instance.total_mismatch_tolerance or 0.0):
            return

        message = _(
            "The Odoo total (%(odoo)s) does not match the total Shopify reported "
            "(%(shopify)s); difference %(diff)s. This usually means a tax is "
            "applied in Odoo that Shopify did not charge, or a discount was not "
            "fully accounted for.",
            odoo=round(order.amount_total, 2),
            shopify=round(reported, 2),
            diff=round(difference, 2),
        )
        if instance.total_mismatch_policy == 'fail':
            raise ValueError(message)

        order.sudo().write({'shopify_review_needed': True})
        order.message_post(body=message)

    def _write_status_fields(self, order, data):
        """Store what Shopify reported. These fields never drive accounting."""
        self.ensure_one()
        vals = {
            'shopify_instance_id': self.instance_id.id,
            'shopify_order_id': data.get('shopify_order_id'),
            'shopify_order_gid': data.get('order_gid'),
            'shopify_last_event_at': fields.Datetime.now(),
        }
        if data.get('order_name'):
            vals['shopify_order_number'] = data['order_name']
        if data.get('financial_status'):
            vals['shopify_payment_status'] = str(data['financial_status'])
        if data.get('fulfillment_status'):
            vals['shopify_fulfillment_status'] = str(data['fulfillment_status'])
        gateways = data.get('payment_gateway_names') or []
        if gateways:
            vals['shopify_payment_gateway'] = ', '.join(str(g) for g in gateways)
        order.sudo().write(vals)

    # ------------------------------------------------------------------
    # Failure handling
    # ------------------------------------------------------------------

    def _defer(self, reason):
        """Leave the job queued and try again later, without consuming a retry."""
        self.ensure_one()
        self.sudo().write({
            'next_run_at': fields.Datetime.now() + timedelta(minutes=15),
            'last_error_message': reason,
        })

    def _mark_failed(self, error_message):
        """Record a failure, backing off until the bounded retry cap is hit."""
        self.ensure_one()
        retry_count = self.retry_count + 1
        vals = {'retry_count': retry_count, 'last_error_message': error_message}
        if retry_count >= MAX_RETRY_COUNT:
            vals.update(state='failed', next_run_at=False)
        else:
            delay = RETRY_BACKOFF_BASE_MINUTES ** retry_count
            vals['next_run_at'] = fields.Datetime.now() + timedelta(minutes=delay)
        self.sudo().write(vals)

        if self.sync_log_id:
            self.sync_log_id.log_fail(error_message, error_category='payload')

    def action_retry(self):
        """Re-queue a failed job for one more attempt.

        PROD-003: the model's own ACL deliberately denies write to
        ``group_shopify_user`` (only manager/technical-admin may mutate job
        state) -- this check must run before the ``sudo()`` below, or that
        intent is defeated: sudo() bypasses the ACL entirely, and the button
        carries no ``groups=`` restriction of its own, so without this check
        any user able to see a failed job (company-scoped, not manager-
        scoped) could force it back to 'draft' via the button or a direct
        RPC call despite having no write permission on the model.
        """
        if not (
            self.env.su
            or self.env.user.has_group('sdlc_shopify_connector.group_shopify_manager')
            or self.env.user.has_group('base.group_system')
        ):
            raise AccessError(_(
                "Only a Shopify Connector Manager or Technical Administrator "
                "can retry an order-import job."
            ))
        for job in self:
            if job.state != 'failed':
                continue
            job.sudo().write({
                'state': 'draft',
                'retry_count': 0,
                'next_run_at': False,
                'last_error_message': False,
            })
        return True

    # ------------------------------------------------------------------
    # Missed-order recovery
    # ------------------------------------------------------------------

    @api.model
    def cron_recover_missed_orders(self, lookback_hours=24, page_size=50):
        """Catch up on order-creation events that never reached the webhook
        endpoint (connection interruption, a dropped delivery Shopify gave
        up retrying, etc.).

        Walks ``orders(query: "created_at:>=...")`` from each connection's
        persisted checkpoint (or ``lookback_hours`` ago if none yet),
        oldest first, paginating with the cursor. A job is created for any
        order not already present, using the exact same dedupe path a
        webhook delivery uses -- so this is always a safe, idempotent
        no-op for orders a webhook already queued. The checkpoint only
        advances after a page is fully committed, so an interrupted sweep
        resumes from the same point rather than silently skipping orders.
        """
        instances = self.env['shopify.instance'].search([('order_import_enabled', '=', True)])
        for instance in instances:
            try:
                with self.env.cr.savepoint():
                    instance._recover_missed_orders(lookback_hours, page_size)
            except Exception:  # noqa: BLE001 - one connection must not block others
                _logger.exception("Missed-order recovery failed for %s", instance.name)
        return True
