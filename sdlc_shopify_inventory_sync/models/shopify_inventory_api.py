"""GraphQL constants and small helpers specific to inventory synchronization.

Kept in this module, not in ``sdlc_shopify_connector/models/shopify_api.py``,
since that file belongs to the base connector and is not to be modified.
Everything here imports the base connector's stateless helpers and is
always called through ``shopify.instance._graphql()``, never
``graphql_request`` directly -- the same cross-import convention
``sdlc_shopify_bosta_bridge`` already uses for a different connector pair.

Verification status of each operation (SHOPIFY-INV-004: every item below
was re-checked with LIVE, read-only ``__type``/``__schema`` introspection
and, where safe, a real read-only query against the ``shopify_dev`` store
itself -- not just documentation or reasoning from convention):

- ``INVENTORY_SET_QUANTITIES_MUTATION``: the ``inventorySetQuantities``
  mutation field, its ``input: InventorySetQuantitiesInput!`` argument,
  and the ``@idempotent(key: String!)`` directive (``locations: [FIELD]``)
  are all confirmed live. ``InventorySetQuantitiesInput``'s own input
  fields (``name``, ``reason``, ``referenceDocumentUri``, ``quantities``)
  and ``InventoryQuantityInput``'s fields (``inventoryItemId``,
  ``locationId``, ``quantity``, ``changeFromQuantity``) are confirmed to
  match this module's mutation input exactly. ``InventoryAdjustmentGroup``
  (``reason``, ``referenceDocumentUri``, ``changes``) and ``InventoryChange``
  (``name``, ``delta``, ``quantityAfterChange``) are confirmed. The
  ``InventorySetQuantitiesUserErrorCode`` enum was read live in full --
  ``CHANGE_FROM_QUANTITY_STALE`` is confirmed, and three additional,
  previously-undocumented-here codes were discovered this way:
  ``IDEMPOTENCY_CONCURRENT_REQUEST``, ``IDEMPOTENCY_KEY_PARAMETER_MISMATCH``,
  ``IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED`` -- all three are now handled
  explicitly (see their constants below and ``_send_and_resolve`` in
  ``shopify_inventory_mapping.py``) instead of falling through to a
  generic non-retryable failure. No mutation call was ever actually
  executed against the live store -- only its full input/output/error
  shape was introspected.
- ``INVENTORY_LOCATIONS_QUERY``: executed live (read-only) against
  ``shopify_dev``. ``locations(first, after)`` and ``id``/``name``/
  ``isActive``/``fulfillsOnlineOrders`` all returned real data
  (``isActive``/``fulfillsOnlineOrders`` were flagged as unconfirmed in
  SHOPIFY-INV-003 -- now fully confirmed, both via introspection and a
  live query).
- ``PRODUCT_VARIANT_BY_SKU_QUERY`` / ``PRODUCT_VARIANT_BY_BARCODE_QUERY``:
  **one real incompatibility found and fixed here.** ``ProductVariant``
  has NO scalar ``barcode`` field in the live 2026-10 schema -- it was
  removed in favor of ``barcodes(first: Int!) { nodes { value } }``, a
  connection (this module's SHOPIFY-INV-003 version still queried the
  removed scalar field, which would have failed with a live
  "doesn't exist on type" error the first time it ran against a real
  store). The ``sku:'value'``/``barcode:'value'`` SEARCH FILTER syntax on
  ``productVariants(query:)`` is unaffected by that removal and was
  confirmed live with real SKU/barcode values pulled from the store's own
  catalogue. ``InventoryItem.tracked`` and ``.sku`` confirmed via
  introspection and live data.
- ``INVENTORY_LEVEL_QUERY``: executed live against a real inventory item
  and the store's real location. ``InventoryItem.inventoryLevel
  (locationId: ID!)``, ``InventoryLevel.isActive``, and
  ``quantities(names: [String!]!): [InventoryQuantity!]!`` all returned
  real data; ``InventoryQuantity.name``/``.quantity`` (flagged
  unconfirmed in SHOPIFY-INV-003) are now fully confirmed, both via
  introspection and the live response shape.

Nothing above required a live schema check that could not be done
read-only; no mutation, product, or inventory-activation call was ever
made against the live store.
"""
import logging

from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError

_logger = logging.getLogger(__name__)

# -- Confirmed: locations() arguments/fields; isActive/fulfillsOnlineOrders
# on Location itself still need live introspection, see module docstring.
INVENTORY_LOCATIONS_QUERY = """
    query ListShopifyLocationsForInventorySync($after: String) {
        locations(first: 50, after: $after) {
            pageInfo { hasNextPage endCursor }
            nodes { id name isActive fulfillsOnlineOrders }
        }
    }
"""

# -- Confirmed: productVariants() + "sku:" search syntax + InventoryItem
# .tracked/.sku. Location-activation check added below (SHOPIFY-INV-003
# requirement: an inventory item not activated at the destination location
# must be blocked at resolution time, not discovered only at publish time).
PRODUCT_VARIANT_BY_SKU_QUERY = """
    query FindVariantBySkuForInventorySync($query: String!, $locationId: ID!) {
        productVariants(first: 5, query: $query) {
            nodes {
                id
                sku
                barcodes(first: 1) { nodes { value } }
                inventoryItem {
                    id
                    tracked
                    inventoryLevel(locationId: $locationId) { isActive }
                }
            }
        }
    }
"""

# -- Confirmed: "barcode:" search syntax (see module docstring).
PRODUCT_VARIANT_BY_BARCODE_QUERY = """
    query FindVariantByBarcodeForInventorySync($query: String!, $locationId: ID!) {
        productVariants(first: 5, query: $query) {
            nodes {
                id
                sku
                barcodes(first: 1) { nodes { value } }
                inventoryItem {
                    id
                    tracked
                    inventoryLevel(locationId: $locationId) { isActive }
                }
            }
        }
    }
"""

# -- Confirmed: inventoryLevel(locationId:) nullability + InventoryLevel
# .isActive/.quantities(names:). InventoryQuantity's own field names still
# need live introspection, see module docstring.
INVENTORY_LEVEL_QUERY = """
    query ReadInventoryLevelForSync($inventoryItemId: ID!, $locationId: ID!) {
        inventoryItem(id: $inventoryItemId) {
            tracked
            inventoryLevel(locationId: $locationId) {
                isActive
                quantities(names: ["available"]) {
                    name
                    quantity
                }
            }
        }
    }
"""

# -- Verified directly against shopify.dev (SHOPIFY-INV-002). The exact
# example quoted by the mutation's own reference page:
#
#   mutation inventorySetQuantities(
#       $input: InventorySetQuantitiesInput!, $idempotencyKey: String!
#   ) {
#       inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
#           inventoryAdjustmentGroup { reason referenceDocumentUri
#               changes { name delta quantityAfterChange } }
#           userErrors { code field message }
#       }
#   }
#
# ``changeFromQuantity`` is the compare-and-swap field as of the 2026-04
# contract. SHOPIFY-INV-003: this module now ALWAYS reads Shopify's actual
# current quantity immediately before every publish (first-ever push
# included) and passes that observed value as ``changeFromQuantity`` --
# ``null`` is never sent to a live mutation any more; see
# ``shopify.inventory.mapping._process_one``.
INVENTORY_SET_QUANTITIES_MUTATION = """
    mutation InventorySetQuantitiesForSync($input: InventorySetQuantitiesInput!, $idempotencyKey: String!) {
        inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
            inventoryAdjustmentGroup {
                reason
                referenceDocumentUri
                changes { name delta quantityAfterChange }
            }
            userErrors { code field message }
        }
    }
"""

CHANGE_FROM_QUANTITY_STALE = 'CHANGE_FROM_QUANTITY_STALE'

# Discovered via live SHOPIFY-INV-004 enum introspection of
# InventorySetQuantitiesUserErrorCode -- not previously documented here.
# IDEMPOTENCY_CONCURRENT_REQUEST: another request with the SAME key is
# genuinely in flight right now -- this mutation's own outcome is still
# uncertain, never a definite rejection, so it must be retried (keeping
# idempotency_pending/the original key+payload exactly as they are), not
# treated as a terminal failure.
IDEMPOTENCY_CONCURRENT_REQUEST = 'IDEMPOTENCY_CONCURRENT_REQUEST'
# IDEMPOTENCY_KEY_PARAMETER_MISMATCH: the same key was sent with a
# DIFFERENT payload than it was first used with. This should never happen
# given this module's own key-generation rule (a changed payload always
# gets a new key) -- if it ever does, it indicates an internal-consistency
# bug on this side, not a transient condition, so it is a definite,
# terminal failure that clears idempotency_pending (the key is burned) and
# surfaces for admin attention rather than silently retrying.
IDEMPOTENCY_KEY_PARAMETER_MISMATCH = 'IDEMPOTENCY_KEY_PARAMETER_MISMATCH'
# IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED: Shopify has a definite, resolved
# "failed" outcome on record for this exact key already. This is a
# certain result (unlike a network/5xx uncertainty) -- it clears
# idempotency_pending and requeues for a fresh recompute, which will
# naturally mint a new key, exactly like the CHANGE_FROM_QUANTITY_STALE
# path already does.
IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED = 'IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED'


def raise_for_user_errors(payload, allow_codes=()):
    """Raise unless ``userErrors`` is empty or contains only ``allow_codes``.

    Unlike the base connector's ``check_user_errors`` (which always raises
    non-retryable on any userError), inventory publishing needs to treat
    ``CHANGE_FROM_QUANTITY_STALE`` specially -- it is a signal to reconcile
    and retry with a fresh comparison value, not a terminal failure. Callers
    that need that distinction pass ``allow_codes=(CHANGE_FROM_QUANTITY_STALE,)``
    and inspect the returned list themselves; everything else still raises
    here exactly like the base helper would.
    """
    errors = (payload or {}).get('userErrors') or []
    blocking = [e for e in errors if e.get('code') not in allow_codes]
    if blocking:
        raise ShopifyAPIError(
            f"Shopify inventorySetQuantities returned userErrors: {blocking}",
            retryable=False, payload=blocking,
        )
    return errors
