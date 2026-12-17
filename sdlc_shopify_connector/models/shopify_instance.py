import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .shopify_api import ShopifyAPIError, graphql_request, request_access_token

_logger = logging.getLogger(__name__)

# Refresh the token once we're within this many seconds of the expiry
# Shopify actually returned, rather than waiting until it has already
# lapsed -- so an in-flight job never hits a 401 mid-request.
TOKEN_RENEWAL_MARGIN_SECONDS = 300

# Hard ceiling on _recover_missed_orders' pagination loop. At 50 orders/page
# this covers 5,000 orders per sweep -- far more than one interruption gap
# should ever produce. Without this, a malformed or unexpected response
# shape (anything whose pageInfo.hasNextPage keeps evaluating truthy) would
# page forever instead of failing loudly.
MAX_RECOVERY_PAGES = 100

SHOP_QUERY = """
    query ShopifyConnectionTest {
        shop {
            name
            myshopifyDomain
        }
    }
"""

ORDERS_LIST_QUERY = """
    query ListOrdersForRecovery($queryString: String!, $after: String) {
        orders(first: 50, query: $queryString, after: $after, sortKey: CREATED_AT) {
            pageInfo { hasNextPage endCursor }
            nodes { id legacyResourceId name createdAt }
        }
    }
"""


class ShopifyInstance(models.Model):
    _name = 'shopify.instance'
    _description = 'Shopify Store Connection'
    _check_company_auto = True

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        default=lambda self: self.env.company,
        required=True,
    )

    shop_domain = fields.Char(
        'Shop Domain', required=True,
        help="The store's myshopify.com domain, e.g. ag31fb-wh.myshopify.com. "
             "Used both to resolve which connection a webhook belongs to "
             "(from the X-Shopify-Shop-Domain header) and as the host for "
             "outbound API calls.",
    )
    api_version = fields.Char(
        'API Version', required=True, default='2026-10',
        help="Admin GraphQL API version. All GraphQL operations in this "
             "module were verified against this version; changing it "
             "without re-verifying field names against shopify.dev may "
             "break order import silently.",
    )
    client_id = fields.Char(
        'Client ID', groups='base.group_system',
        help="Client ID of the Shopify app (Client Credentials Grant). "
             "PROD-003: field-level restricted like access_token below -- "
             "model ACL alone only gates whole-record read/write, not which "
             "fields a reader can see.",
    )
    client_secret = fields.Char(
        'Client Secret', groups='base.group_system',
        help="Client secret of the Shopify app. Used both to obtain an "
             "access token via the Client Credentials Grant and to verify "
             "the HMAC signature of inbound webhooks -- Shopify uses the "
             "same app client secret for both purposes. PROD-003: "
             "field-level restricted for the same reason as access_token.",
    )

    access_token = fields.Char(
        'Access Token', readonly=True, copy=False, groups='base.group_system',
        help="Cached token obtained via the Client Credentials Grant. Never "
             "shown outside the Technical Administrator group and never "
             "logged.",
    )
    token_expires_at = fields.Datetime(readonly=True, copy=False)
    granted_scope = fields.Char(
        'Granted Scopes', readonly=True, copy=False,
        help="The access scopes Shopify reports as granted to this app "
             "installation, as returned by the token endpoint. This is the "
             "authoritative answer to 'does this app have permission to do "
             "X' -- populated by Test Connection.",
    )

    order_import_enabled = fields.Boolean(
        'Enable Order Import',
        default=False,
        help="Explicit gate for processing inbound Shopify order-creation "
             "webhooks for this connection. Disabled by default so nothing "
             "is imported until explicitly turned on.",
    )

    default_warehouse_id = fields.Many2one(
        'stock.warehouse',
        string='Default Warehouse',
        check_company=True,
        domain="[('active', '=', True), ('company_id', '=', company_id)]",
        help="Warehouse used for sale orders created from this Shopify "
             "connection. Required before order import is enabled.",
    )
    default_pricelist_id = fields.Many2one(
        'product.pricelist',
        string='Default Pricelist',
        check_company=True,
        domain="[('company_id', 'in', [company_id, False])]",
    )
    default_fiscal_position_id = fields.Many2one(
        'account.fiscal.position',
        string='Default Fiscal Position',
        check_company=True,
        domain="[('company_id', 'in', [company_id, False])]",
    )
    default_sales_team_id = fields.Many2one(
        'crm.team',
        string='Default Sales Team',
        check_company=True,
        domain="[('company_id', 'in', [company_id, False])]",
    )
    default_carrier_id = fields.Many2one(
        'delivery.carrier',
        string='Default Delivery Method',
        check_company=True,
        domain="[('company_id', 'in', [company_id, False])]",
        help="Delivery method set on every sale order imported from this "
             "Shopify connection. Left empty by default during this phase: "
             "a Bosta-type carrier here would make the existing Bosta "
             "connector's own reservation hook eligible to queue a real "
             "shipment the moment a Shopify order is confirmed and its "
             "delivery reserved. Leave unset until Bosta integration for "
             "Shopify orders is explicitly authorized.",
    )

    sales_tax_id = fields.Many2one(
        'account.tax', string='Sales Tax',
        domain="[('company_id', '=', company_id), ('type_tax_use', '=', 'sale'),"
               " ('active', '=', True)]",
        help="Tax applied to imported Shopify order lines. Leave empty to "
             "carry Shopify's own prices with no tax, which keeps the Odoo "
             "total equal to the Shopify total. Shopify's own totalTaxSet is "
             "still used to verify the order total either way.",
    )
    shipping_product_id = fields.Many2one(
        'product.product', string='Shipping Product',
        domain="['|', ('company_id', '=', company_id), ('company_id', '=', False)]",
        help="Service product used for the shipping Shopify charged the "
             "customer. Resolved or created automatically when left empty.",
    )
    discount_product_id = fields.Many2one(
        'product.product', string='Discount Product',
        domain="['|', ('company_id', '=', company_id), ('company_id', '=', False)]",
        help="Service product used for order-level Shopify discounts not "
             "already absorbed into a line's discounted unit price. "
             "Resolved or created automatically when left empty.",
    )
    total_mismatch_policy = fields.Selection([
        ('flag', 'Import and flag for review'),
        ('fail', 'Refuse the import'),
    ], string='On Total Mismatch', default='flag', required=True,
        help="What to do when the Odoo order total does not match the total "
             "Shopify reported. A mismatch means the money in Odoo is wrong, "
             "so it is never passed over silently.",
    )
    total_mismatch_tolerance = fields.Float(
        'Mismatch Tolerance', default=0.02,
        help="Absolute difference tolerated between the Odoo and Shopify "
             "totals, to absorb rounding.",
    )

    last_recovery_checkpoint_at = fields.Datetime(
        'Recovery Checkpoint', readonly=True, copy=False,
        help="Newest Shopify order creation time already covered by the "
             "missed-order recovery sweep. Advances only after a sweep "
             "successfully completes, so an interrupted sweep is retried "
             "from the same point rather than silently skipping a gap.",
    )

    # PROD-005B: cross-database cutover ownership boundary. Unset by
    # default -- an instance with no value configured here is completely
    # unaffected by any ownership check anywhere in this module (see
    # ``shopify.order.import.job._resolve_ownership``), preserving every
    # existing instance's current behavior exactly.
    #
    # Precedence (corrected): an explicit record under
    # ``shopify.order.ownership.exclusion`` is checked FIRST and always
    # wins, regardless of this timestamp -- including when this field is
    # left unset entirely. Only once an order id is confirmed NOT
    # excluded does this boundary apply: INCLUSIVE on this timestamp, an
    # order whose Shopify ``createdAt`` is >= this value is this
    # connection's own production order and is processed normally;
    # strictly before it, with no exclusion recorded, it is held
    # unimported for manual review rather than silently skipped or
    # silently imported. Always stored and compared in UTC, matching
    # every other Datetime field on this model (Odoo's own convention).
    production_cutover_at = fields.Datetime(
        'Production Cutover (UTC)', groups='sdlc_shopify_connector.group_shopify_manager',
        copy=False,
        help="Leave empty for an instance with no cross-database ownership "
             "boundary (the default -- existing behavior is unchanged). "
             "An order id explicitly recorded under Order Ownership "
             "Exclusions is always excluded, with or without this field "
             "set. Otherwise, once this is set, an order created on or "
             "after this UTC timestamp is imported normally; one created "
             "strictly before it, with no exclusion recorded, is held "
             "unimported for manual review.",
    )

    # ------------------------------------------------------------------
    # Token lifecycle
    # ------------------------------------------------------------------

    def _get_access_token(self, force_refresh=False):
        """Return a valid access token, refreshing it if needed.

        Refreshes proactively, within ``TOKEN_RENEWAL_MARGIN_SECONDS`` of
        the expiry Shopify actually returned -- never a hardcoded 24h -- so
        a long-running job never starts a call with a token that expires
        mid-flight.
        """
        self.ensure_one()
        secure = self.sudo()
        now = fields.Datetime.now()
        if (
            not force_refresh
            and secure.access_token
            and secure.token_expires_at
            and secure.token_expires_at - timedelta(seconds=TOKEN_RENEWAL_MARGIN_SECONDS) > now
        ):
            return secure.access_token
        return secure._refresh_access_token()

    def _refresh_access_token(self):
        self.ensure_one()
        secure = self.sudo()
        access_token, scope, expires_in = request_access_token(
            secure.shop_domain, secure.client_id, secure.client_secret,
        )
        secure.write({
            'access_token': access_token,
            'granted_scope': scope,
            'token_expires_at': fields.Datetime.now() + timedelta(seconds=expires_in),
        })
        return access_token

    # ------------------------------------------------------------------
    # GraphQL
    # ------------------------------------------------------------------

    def _graphql(self, query, variables=None, _retried=False):
        """Run one GraphQL Admin API call against this connection.

        A 401 (expired/invalid token slipping past the proactive refresh
        margin, e.g. after a manual revoke) triggers exactly one forced
        token refresh and retry -- never an unbounded loop.
        """
        self.ensure_one()
        token = self._get_access_token()
        try:
            return graphql_request(self.shop_domain, self.api_version, token, query, variables)
        except ShopifyAPIError as exc:
            if not _retried and exc.status_code == 401:
                self._get_access_token(force_refresh=True)
                return self._graphql(query, variables, _retried=True)
            raise

    def action_test_connection(self):
        """Obtain a token and run one read-only query, read-only end to end.

        This is also how the app's actually-granted scopes are discovered:
        the token response's ``scope`` field is authoritative, and is
        recorded on ``granted_scope`` -- never assumed from documentation.
        """
        self.ensure_one()
        try:
            self._get_access_token(force_refresh=True)
            data = self._graphql(SHOP_QUERY)
        except ShopifyAPIError as exc:
            raise UserError(_("Shopify connection test failed: %s", str(exc))) from exc

        shop = (data or {}).get('shop') or {}
        message = _(
            "Connected to %(shop)s. Granted scopes: %(scope)s.",
            shop=shop.get('name') or self.shop_domain,
            scope=self.granted_scope or '(none reported)',
        )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'title': _("Shopify Connection Test"), 'message': message, 'type': 'success'},
        }

    # ------------------------------------------------------------------
    # Missed-order recovery
    # ------------------------------------------------------------------

    def _recover_missed_orders(self, lookback_hours, page_size):
        """Sweep ``orders(query:)`` from this connection's checkpoint forward,
        queueing a job for any order not already queued. See
        ``shopify.order.import.job.cron_recover_missed_orders`` for the
        resumability rationale.
        """
        self.ensure_one()
        Job = self.env['shopify.order.import.job']
        log = self.env['shopify.sync.log'].log_start(self, 'missed_order_recovery', source=self)

        start_at = self.last_recovery_checkpoint_at or (
            fields.Datetime.now() - timedelta(hours=lookback_hours)
        )
        query_string = f"created_at:>='{start_at.strftime('%Y-%m-%dT%H:%M:%SZ')}'"

        newest_created_at_str = None  # orders() is sorted ascending by CREATED_AT,
        # so the last node of the last page is simply the newest one seen.
        queued_count = 0
        after = None
        try:
            for _page in range(MAX_RECOVERY_PAGES):
                data = self._graphql(ORDERS_LIST_QUERY, {'queryString': query_string, 'after': after})
                connection = (data or {}).get('orders') or {}
                if not isinstance(connection, dict):
                    raise ValueError(_(
                        "Unexpected response shape from Shopify's orders query "
                        "(expected an object, got %(type)s).", type=type(connection).__name__,
                    ))
                nodes = connection.get('nodes') or []
                for node in nodes:
                    job = Job._queue_job(
                        self,
                        str(node.get('legacyResourceId') or ''),
                        node.get('id'),
                        False,
                        node,
                    )
                    if job:
                        queued_count += 1
                    if node.get('createdAt'):
                        newest_created_at_str = node['createdAt']

                page_info = connection.get('pageInfo') or {}
                # Guard against a malformed/unexpected response (e.g. a
                # truthy-everything stub) being mistaken for "keep paging":
                # only a real dict whose hasNextPage is explicitly true, with
                # a real cursor string, continues the loop.
                if not isinstance(page_info, dict) or not page_info.get('hasNextPage'):
                    break
                after = page_info.get('endCursor')
                if not after or not isinstance(after, str):
                    break
            else:
                raise ValueError(_(
                    "Missed-order recovery did not finish within %(max)s pages; "
                    "aborting rather than paging indefinitely.", max=MAX_RECOVERY_PAGES,
                ))
        except Exception as exc:  # noqa: BLE001 - recorded on the log, checkpoint not advanced
            # Deliberately not re-raised: this method already runs inside the
            # caller's savepoint, and re-raising here would roll back this
            # very log_fail write along with it, destroying the only record
            # that the sweep failed. Returning instead lets the failure
            # record commit normally; the checkpoint simply isn't reached,
            # so the next sweep resumes from the same, unadvanced point.
            log.log_fail(str(exc), error_category='api')
            return

        if newest_created_at_str:
            # e.g. '2026-12-08T15:06:24Z' -> a naive UTC datetime, as Odoo stores.
            newest = fields.Datetime.from_string(
                newest_created_at_str.replace('T', ' ').replace('Z', '')
            )
            if not self.last_recovery_checkpoint_at or newest > self.last_recovery_checkpoint_at:
                self.sudo().write({'last_recovery_checkpoint_at': newest})
        log.log_success(_("Recovery sweep queued %(count)s order(s).", count=queued_count))

    # ------------------------------------------------------------------
    # Constraints
    # ------------------------------------------------------------------

    @api.constrains('company_id', 'sales_tax_id')
    def _check_sales_tax_company(self):
        for instance in self:
            tax = instance.sales_tax_id
            if tax and tax.company_id != instance.company_id:
                raise ValidationError(_(
                    "The Sales Tax must belong to the Shopify connection company."
                ))

    @api.constrains('order_import_enabled', 'default_warehouse_id')
    def _check_order_import_requires_warehouse(self):
        for instance in self:
            if instance.order_import_enabled and not instance.default_warehouse_id:
                raise ValidationError(_(
                    "Set a Default Warehouse before enabling order import for %s.",
                    instance.name,
                ))

    @api.constrains('company_id', 'default_warehouse_id')
    def _check_default_warehouse_company(self):
        for instance in self:
            if (
                instance.default_warehouse_id
                and instance.default_warehouse_id.company_id != instance.company_id
            ):
                raise ValidationError(_(
                    "The Default Warehouse must belong to the Shopify connection company."
                ))

    # ------------------------------------------------------------------
    # Service products (mirrors wix.instance's pattern exactly)
    # ------------------------------------------------------------------

    def _get_service_product(self, config_field, default_code, name):
        self.ensure_one()
        configured = self[config_field]
        if configured:
            return configured
        company = self.company_id or self.env.company
        Product = self.env['product.product'].sudo()
        product = Product.search([
            ('default_code', '=', default_code),
            ('company_id', 'in', (company.id, False)),
        ], limit=1)
        if not product:
            product = Product.create({
                'name': name,
                'default_code': default_code,
                'type': 'service',
                'sale_ok': True,
                'purchase_ok': False,
                'list_price': 0.0,
                'taxes_id': [(6, 0, [])],
            })
        return product

    def _get_shipping_product(self):
        return self._get_service_product(
            'shipping_product_id', 'SHOPIFY-SHIPPING', 'Shopify Shipping')

    def _get_discount_product(self):
        return self._get_service_product(
            'discount_product_id', 'SHOPIFY-DISCOUNT', 'Shopify Discount')
