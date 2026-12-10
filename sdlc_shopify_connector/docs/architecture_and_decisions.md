# Shopify Connector — Architecture and Decisions

Last updated: 2026-12-08. Covers `sdlc_shopify_connector` 19.0.1.0.0, Phase 01
scope only: automatic order import. No inventory sync, no payments/invoicing,
no cancellations/returns/refunds, no fulfillment sync, no Bosta booking.

## What this module does

Receives a Shopify `orders/create` webhook, verifies its HMAC-SHA256
signature, and turns it into a confirmed Odoo `sale.order`. Delivery,
invoicing and payment all run through Odoo's standard sale/stock/account flow,
unmodified. Shipping carrier assignment is a normal `sale.order.carrier_id`
selection, left unset by default this phase specifically so the existing
Bosta connector has no trigger to act on. This module depends on core
`delivery` for that field but has no dependency on any specific carrier
module.

## Why the webhook payload is only a trigger, not the data source

Shopify's webhook body is the older REST-shaped JSON. Rather than mapping
that shape (whose exact field names for this project were not independently
re-verified), the controller only reads two identifiers out of it -- `id`
and `admin_graphql_api_id` -- and the import job then fetches the
authoritative order data with one GraphQL `order(id:)` query, built entirely
from fields verified directly against the 2026-10 Admin GraphQL schema during
analysis (`Order`, `OrderTransaction`-adjacent fields were deliberately not
used this phase, `LineItem`, `MailingAddress`). This means the connector only
ever depends on one data shape, not two, and that shape is the one this
project actually checked.

## Authentication: Client Credentials Grant, real `expires_in`

`shopify.instance._get_access_token()` caches the token and proactively
refreshes 300 seconds before the expiry Shopify actually returned in the
token response -- never a hardcoded 24h. Verified directly against
shopify.dev: `POST https://{shop}/admin/oauth/access_token` with
`grant_type=client_credentials`, and the response's `expires_in` is
documented as always `86399`, but the code reads the real value rather than
assuming that number stays constant. A `scope` parameter is never sent in the
request -- Shopify documents it as ignored, the token always carries every
scope granted to the app at install time. That granted scope is read back
from the response and stored on `granted_scope`, which is how "does this app
actually have permission to do X" gets answered from evidence rather than
assumption -- see `action_test_connection`.

The client secret is reused for two purposes, intentionally not split into
two config fields: it is both the OAuth client secret and the webhook HMAC
key, because Shopify documents both as the same value.

## Webhook verification: HMAC-SHA256 over the raw body, shop-domain-first

Unlike the Wix connector (which has no pre-verification identifier and must
try every active connection's key against a payload before it is accepted),
Shopify's `X-Shopify-Shop-Domain` header lets the connection be resolved
*before* verification. Only that one connection's client secret is ever
tried, which is both simpler and avoids the try-every-key pattern Wix needs.
Verification itself: HMAC-SHA256 of the exact raw request bytes, base64, the
app's client secret, `hmac.compare_digest`. The body is never re-serialized
before verifying -- `request.httprequest.get_data()` is read once as bytes.

## Deduplication: two independent keys, deliberately not collapsed

`shopify.order.import.job` carries two separate `UNIQUE` constraints:
`(instance_id, shopify_webhook_id)` dedupes webhook *deliveries* (Shopify's
own documented recommendation); `(instance_id, shopify_order_id)` dedupes
*orders*. A job created by the missed-order recovery sweep has no webhook id
(`NULL`, and Postgres permits multiple `NULL`s in a `UNIQUE` constraint), so
it still merges safely with anything a webhook already queued via the order
id constraint. This mirrors the reasoning in the Wix connector's own
`wix.order.import.job` (event id vs order id) applied to Shopify's simpler,
single-event-type phase scope.

## Product resolution: SKU and/or barcode (SHOPIFY-004)

Originally an exact port of the Wix connector's SKU-only `_resolve_product`.
Extended, Shopify-side only (Wix's own `_resolve_product` is untouched), once
the client clarified the catalogue carries both identifiers and not every
product has a barcode.

`ProductVariant.barcode` (singular) is **deprecated** as of the 2026-10
schema -- confirmed directly against shopify.dev during this change, not
assumed. The replacement, `barcodes(first: N) { nodes { barcode } }` (a
connection supporting up to 20 per variant), is what `ORDER_QUERY` now reads;
only the first entry is used, since Odoo has exactly one `barcode` field per
product.

Resolution logic (`_resolve_product`, `_find_products_by_identifier`):
search by `default_code` and by `barcode` independently (company-scoped,
`sale_ok=True`), then reconcile:
- Both identifiers present and both searches agree on exactly one common
  product -> use it. This single rule covers both "they fully agree" and
  "each was ambiguous alone but the intersection isn't" (SHOPIFY-004's
  ambiguity-resolution requirement) with no special-cased branch.
- Both present, both resolve, zero overlap -> a real conflict, fails loudly
  naming both identifiers.
- One identifier missing, or present but matching nothing, while the other
  uniquely resolves -> the unique match (the documented SKU<->barcode
  fallback pair).
- Anything else (no match at all; an identifier ambiguous with nothing to
  disambiguate it) -> fails, loudly, naming whatever was tried.

Zero matches, multiple matches, and conflicts all raise rather than guess.
Nothing is ever auto-created, and no existing product's `default_code` or
`barcode` is ever written to force a match. Identifiers are never cast to a
number anywhere in this path, so a leading zero survives comparison exactly.

## Protected customer data: a null result is a hard failure, not a blank contact

Shopify's protected-customer-data policy (name, email, phone, address) can
return `null` for those fields with an otherwise-successful HTTP 200 if the
app's install is not approved for that data -- it does not fail the request.
`_resolve_partner` treats a totally empty result (no email, no name, no
phone, no address) as a hard, loud failure with a distinct error pointing at
the access-scope question, rather than silently creating a blank contact that
would make a later Bosta booking fail with a much more confusing error far
downstream.

## Discounts: line-level absorbed into price, order-level as a remainder line

Each line's `price_unit` comes from `discountedUnitPriceSet`, which already
nets out that line's own discounts. Shopify's `totalDiscountsSet` is the sum
of *every* discount, line-level included, so a single extra "Shopify
discount" line only carries the *remainder* (`totalDiscountsSet` minus the
sum of each line's own discount) -- never the full amount, which would
double-count. `_verify_total` remains the final safety net if this
arithmetic and Shopify's own reported total still disagree beyond tolerance.

## No tax line applied by default; Shopify's total is still verified

Mirrors the Wix connector's own default exactly, and for the same reason:
Odoo would otherwise apply each product's own default tax on top of a price
Shopify already quoted, inflating the total. The tax on a line is explicit --
the one configured on the connection (`sales_tax_id`), or none. Egyptian VAT
treatment for Shopify prices has not been confirmed as part of this phase, so
no tax is assumed either way; `totalTaxSet` is still read and factored into
`_verify_total`'s comparison.

## Missed-order recovery: a persisted checkpoint, not a lookback window alone

`cron_recover_missed_orders` walks `orders(query: "created_at:>=...")` from
`shopify.instance.last_recovery_checkpoint_at` (or `lookback_hours` ago if
unset), oldest first, via cursor pagination. The checkpoint only advances
after a sweep's `orders()` loop completes without error; a failure logs and
returns without advancing it, so the next sweep retries the same window
rather than silently skipping a gap. Every order found is queued through the
exact same `_queue_job` path a live webhook uses, so this is always a safe,
idempotent no-op for anything a webhook already imported.

## Deliberately out of scope this phase (see the client-facing requirements)

No invoice, no payment registration, no accounting entries -- Shopify's
payment/financial status is stored as opaque, informational `Char` fields on
`sale.order` (`shopify_payment_status`, `shopify_payment_gateway`), following
the exact same "evidence to look at, never an instruction to post anything"
pattern as `sale_order.wix_payment_status`. No cancellation/return/refund
sync. No fulfillment/tracking sync. No inventory sync. No Bosta booking --
`shopify.instance.default_carrier_id` is left unset by default specifically
so the existing Bosta connector's `action_assign` hook has nothing to trigger
on; setting it is a decision for a later, explicitly authorized phase.

## Known limitations (as of 2026-12-08)

- Line items beyond the first 250 on one order are not fetched; the job
  fails loudly (`ValueError`) rather than silently importing a partial order.
- No live verification has been performed against the real Shopify store --
  every GraphQL field name and the token endpoint's exact shape were verified
  against shopify.dev documentation, not against an observed live response,
  because real credentials were never provided during this phase's
  development. The first real call should be `action_test_connection`.
- The exact relationship between `subtotalPriceSet` and line-level discounts
  was not independently confirmed; the connector does not rely on it for any
  calculation (it is stored for reference only), so this does not affect
  correctness, only what that one field means if read directly from the UI.
- Kashier-specific gateway identification is not implemented -- payment
  gateway name is stored verbatim and uninterpreted, consistent with "payment
  method and payment status as informational fields only" for this phase.
