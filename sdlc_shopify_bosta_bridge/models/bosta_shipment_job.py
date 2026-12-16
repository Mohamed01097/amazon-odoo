"""Shopify-aware COD safety override for Bosta shipment booking.

``bosta.shipment.job._compute_cod()`` (sdlc_bosta_connector) decides how much
Bosta should collect on delivery by looking only at posted Odoo invoices on
the sale order, falling back to the full order total when there are none.
Shopify orders never get an invoice in this phase (no accounting
integration), so every Shopify order would be COD'd for its full amount even
when Shopify's own gateway already collected it electronically -- the exact
risk documented in SHOPIFY-008.

This override only changes behaviour for pickings whose sale order actually
came from Shopify (``order.shopify_order_gid`` set). Every other picking --
Wix, any other channel, a plain manually-created Odoo order -- falls straight
through to the original method via ``super()``, unchanged.

SHOPIFY-009's first version classified an order by ``displayFinancialStatus``
plus a simple "does any gateway name mention COD" check. SHOPIFY-010 found
that unsound on the first real order (#11001): Shopify had recorded BOTH a
failed Kashier attempt and a live Cash-on-Delivery transaction under the same
``PENDING`` financial status and the same ``paymentGatewayNames`` list -- the
mere presence of a COD-looking name proves nothing about which gateway the
customer actually ended up using. This version instead reads the order's
actual ``transactions`` (kind/status/gateway/amount) and its own
``totalOutstandingSet``/``currentTotalPriceSet`` -- the fields Shopify itself
uses to track what is genuinely still owed -- and only concludes "verified
COD" when exactly one gateway is still live and that gateway is COD; every
other shape (multiple live gateways, a settled non-COD gateway alongside
money still owed, no live gateway at all) is treated as unresolved and
blocks the booking rather than guessing.

The amount is never guessed from data captured at order-import time: a live
GraphQL call re-reads the order's current state every time this runs, on
every dispatch path (manual "Send to Bosta", automatic ``action_assign``,
cron, and every retry), because ``_compute_cod`` is the one choke point
``_build_payload`` always calls right before building the create-delivery
request -- there is no separate "fast path" for any of them to bypass.

When the collectible amount cannot be determined safely, this raises
``BostaError`` instead of returning a guessed number -- the same exception
``_build_payload`` itself already uses for an unresolved city or a missing
phone number, so ``_process_job``'s existing "defer or fail with a clear
reason" handling is reused as-is.
"""
import logging

from odoo import models

from odoo.addons.sdlc_bosta_connector.models.bosta_api import BostaError
from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError

_logger = logging.getLogger(__name__)

PAYMENT_STATUS_QUERY = """
    query GetOrderPaymentDetailsForBostaCOD($id: ID!) {
        order(id: $id) {
            cancelledAt
            currentTotalPriceSet { shopMoney { amount currencyCode } }
            totalOutstandingSet { shopMoney { amount currencyCode } }
            transactions(first: 25) {
                kind
                status
                gateway
                amountSet { shopMoney { amount currencyCode } }
            }
        }
    }
"""

# A sale/capture transaction in one of these statuses settled real money.
_SETTLED_STATUSES = {'SUCCESS'}
# A transaction still in flight: not yet resolved either way.
_LIVE_STATUSES = {'PENDING', 'AWAITING_RESPONSE', 'UNKNOWN'}
# A transaction that is a dead end: this gateway's attempt did not happen.
_DEAD_STATUSES = {'FAILURE', 'ERROR'}

_AMOUNT_TOLERANCE = 0.01


def _is_cod_gateway(name):
    """True if a single gateway name identifies a cash-on-delivery method.

    Only ever applied to the one gateway this module has already determined
    is "live" (section below) -- never used on its own to conclude a
    payment succeeded, and never used merely because a COD-looking name
    appears somewhere in a list alongside other gateways.
    """
    normalized = (name or '').strip().lower()
    if not normalized:
        return False
    return normalized == 'cod' or 'cash on delivery' in normalized or 'cash_on_delivery' in normalized


def _classify_gateways(transactions):
    """Group transactions by gateway and classify each as settled/live/dead.

    Only SALE, CAPTURE and AUTHORIZATION transactions represent an attempt
    to actually move money for this order (VOID/REFUND/CHANGE adjust an
    earlier one and are reflected in ``totalOutstandingSet`` already, not
    used here to decide which gateway is "the" payment method).

    Returns ``(settled_gateways, live_gateways)``, each a set of gateway
    names. A gateway absent from both had every attempt end in a dead end
    (failed/errored) and is not considered further: an abandoned attempt
    does not get a vote in what the customer is actually using.
    """
    by_gateway = {}
    for txn in transactions or []:
        kind = (txn.get('kind') or '').strip().upper()
        if kind not in ('SALE', 'CAPTURE', 'AUTHORIZATION'):
            continue
        gateway = txn.get('gateway') or ''
        status = (txn.get('status') or '').strip().upper()
        verdicts = by_gateway.setdefault(gateway, set())
        if status in _SETTLED_STATUSES and kind in ('SALE', 'CAPTURE'):
            verdicts.add('settled')
        elif status in _SETTLED_STATUSES and kind == 'AUTHORIZATION':
            verdicts.add('live')  # authorized, not yet captured: not dead, not settled
        elif status in _LIVE_STATUSES:
            verdicts.add('live')
        elif status in _DEAD_STATUSES:
            verdicts.add('dead')

    settled = {gw for gw, v in by_gateway.items() if 'settled' in v}
    live = {gw for gw, v in by_gateway.items() if 'settled' not in v and 'live' in v}
    return settled, live


class BostaShipmentJob(models.Model):
    _inherit = 'bosta.shipment.job'

    def _compute_cod(self):
        self.ensure_one()
        order = self.picking_id.sale_id
        if not order or not order.shopify_order_gid:
            return super()._compute_cod()
        return self._compute_shopify_cod(order)

    def _compute_shopify_cod(self, order):
        """COD amount for a Shopify-originated order, verified live against
        the order's actual payment transactions -- never against a gateway
        name list alone, and never against the status captured at import.
        """
        self.ensure_one()
        if not self.instance_id.default_cod_enabled:
            return 0

        instance = order.shopify_instance_id
        if not instance:
            raise BostaError(
                f"Shopify order {order.name} has no Shopify connection "
                f"recorded; its COD amount cannot be verified safely.",
                retryable=False,
            )

        try:
            data = instance._graphql(
                PAYMENT_STATUS_QUERY, {'id': order.shopify_order_gid},
            )
        except ShopifyAPIError as exc:
            raise BostaError(
                f"Could not verify Shopify's current payment status for "
                f"order {order.name}: {exc}",
                retryable=True,
            ) from exc

        shopify_order = (data or {}).get('order') or {}

        # QA-012B: checked first, before any amount/transaction logic. A
        # cancelled order's totalOutstandingSet is typically zeroed by
        # Shopify itself, which would otherwise satisfy the plain
        # "outstanding <= 0: nothing to collect" branch below and let a real
        # courier dispatch go out for an order nobody wants delivered. This
        # is a dispatch-time safety gate only -- it never touches the Odoo
        # sale order itself (no auto-cancellation, no ongoing cancellation
        # sync; see QA-011/QA-012).
        if shopify_order.get('cancelledAt'):
            raise BostaError(
                f"Shopify order {order.name} was cancelled on Shopify "
                f"(cancelledAt={shopify_order['cancelledAt']}); it must not "
                f"be dispatched to Bosta.",
                retryable=False,
            )

        current_total_money = (shopify_order.get('currentTotalPriceSet') or {}).get('shopMoney') or {}
        outstanding_money = (shopify_order.get('totalOutstandingSet') or {}).get('shopMoney') or {}
        transactions = shopify_order.get('transactions') or []

        if not current_total_money or not outstanding_money:
            raise BostaError(
                f"Shopify did not report totals for order {order.name}; "
                f"its COD amount cannot be verified safely.",
                retryable=True,
            )

        try:
            current_total = float(current_total_money.get('amount'))
            outstanding = float(outstanding_money.get('amount'))
        except (TypeError, ValueError):
            raise BostaError(
                f"Shopify returned non-numeric totals for order {order.name}; "
                f"its COD amount cannot be verified safely.",
                retryable=True,
            )

        if abs(current_total - round(order.amount_total, 2)) > _AMOUNT_TOLERANCE:
            raise BostaError(
                f"Shopify's current total for order {order.name} "
                f"({current_total} {current_total_money.get('currencyCode')}) "
                f"does not match the imported Odoo total "
                f"({round(order.amount_total, 2)} {order.currency_id.name}); "
                f"the mismatch must be reviewed before booking.",
                retryable=False,
            )

        if outstanding <= 0:
            # Shopify itself says nothing is left to collect -- its own
            # ledger is the authority on money actually settled, whatever
            # the transaction history looked like getting there.
            return 0

        settled_gateways, live_gateways = _classify_gateways(transactions)

        if settled_gateways:
            # Money was actually settled electronically, yet Shopify still
            # shows an outstanding balance: a partial payment. Needs a human
            # decision, not an automatic guess at the remainder.
            raise BostaError(
                f"Shopify order {order.name} has a settled electronic "
                f"payment ({', '.join(sorted(settled_gateways))}) but still "
                f"shows {outstanding} {outstanding_money.get('currencyCode')} "
                f"outstanding; this looks like a partial payment or refund "
                f"and needs a manual review before booking.",
                retryable=False,
            )

        if len(live_gateways) > 1:
            raise BostaError(
                f"Shopify order {order.name} has multiple payment gateways "
                f"still unresolved ({', '.join(sorted(live_gateways))}); "
                f"the actual payment method cannot be established "
                f"confidently.",
                retryable=False,
            )

        if not live_gateways:
            # Every attempt on every gateway is a dead end, yet money is
            # still owed: a failed payment with no COD fallback in evidence.
            raise BostaError(
                f"Shopify order {order.name} has no successful or pending "
                f"payment on any gateway, but still shows "
                f"{outstanding} {outstanding_money.get('currencyCode')} "
                f"outstanding; this needs a manual decision (retry the "
                f"payment or convert to COD) before booking.",
                retryable=False,
            )

        (only_live_gateway,) = live_gateways
        if _is_cod_gateway(only_live_gateway):
            return round(outstanding, 2)

        raise BostaError(
            f"Shopify order {order.name} has an electronic payment "
            f"('{only_live_gateway}') still pending or authorized; it must "
            f"not be booked as COD until that payment succeeds or fails.",
            retryable=True,
        )
