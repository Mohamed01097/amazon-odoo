{
    'name': 'Shopify Inventory Synchronization',
    'version': '19.0.1.0.0',
    'summary': 'Unidirectional Odoo -> Shopify available-inventory synchronization',
    'description': """
        Shopify Inventory Synchronization
        ==================================
        Publishes Odoo's Free to Use quantity (On Hand - Reserved) to Shopify
        for an explicit, admin-configured set of internal stock locations, so
        Shopify never oversells against what is actually available in Odoo --
        regardless of which business operation (Amazon, Bosta delivery,
        manual adjustment, purchase receipt, ...) changed the stock.

        Strictly one-way: Odoo -> Shopify. Shopify never writes back to Odoo
        inventory. Disabled by default, with an independent dry-run flag that
        must also be explicitly turned off before any real publish happens.

        Kept as a separate module, not an addition to `sdlc_shopify_connector`,
        because that module explicitly scopes itself to order-import only
        ("Phase 01... No inventory synchronization"). This module extends it
        via `_inherit` only -- zero lines of the base connector are changed.

        Has no dependency on, and no code path referencing, the Amazon, Wix,
        or Bosta connectors: the stock-change hook is generic Odoo stock.quant
        logic, and the explicit source-location list is what keeps Amazon FBA
        or any other non-sellable location out of the published quantity, with
        no connector-specific exclusion logic required.
    """,
    'author': 'SDLC Corp',
    'maintainer': 'SDLC Corp',
    'category': 'Sales',
    'license': 'OPL-1',
    'depends': [
        'sdlc_shopify_connector',
        'stock',
    ],
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'views/shopify_inventory_mapping_views.xml',
        'views/shopify_inventory_location_views.xml',
        'views/shopify_instance_views.xml',
        'views/menu.xml',
        'data/cron.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}
