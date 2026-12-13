{
    'name': 'Shopify-Bosta COD Safety Bridge',
    'version': '19.0.1.0.0',
    'summary': 'Prevents Bosta from double-collecting COD on Shopify orders settled online',
    'description': """
        Shopify-Bosta COD Safety Bridge
        ================================
        SHOPIFY-009: `bosta.shipment.job._compute_cod()` only ever looks at
        Odoo invoices to decide how much Bosta should collect on delivery.
        Since this phase creates no invoices for Shopify orders, that method
        falls back to the full order total for every Shopify order
        regardless of whether Shopify's own payment gateway already
        collected it electronically -- a prepaid order would be COD'd again
        in cash (documented in SHOPIFY-008).

        This module overrides `_compute_cod()` for Shopify-originated
        pickings only: it re-verifies the order's payment status live
        against Shopify (never trusting the status captured at import time,
        since it can change afterward), and either returns a safe amount or
        blocks the booking with a clear, retryable reason when the amount
        cannot be determined safely. Wix orders and plain Odoo orders are
        untouched -- the override defers to the original method for them.

        Kept as a separate module, rather than a change to either connector,
        because `sdlc_shopify_connector` has no dependency on Bosta (it must
        install and import orders with no carrier module present at all) and
        `sdlc_bosta_connector`'s own source is not to be modified. A bridge
        that depends on both is the only place this logic can live without
        breaking that optionality.

        No invoices, payments, or accounting records are created by this
        module. No change to the existing Bosta shipment lifecycle, carrier
        assignment, or address resolution.
    """,
    'author': 'SDLC Corp',
    'maintainer': 'SDLC Corp',
    'category': 'Sales',
    'license': 'OPL-1',
    'depends': [
        'sdlc_shopify_connector',
        'sdlc_bosta_connector',
    ],
    'data': [],
    'installable': True,
    'application': False,
    'auto_install': False,
}
