{
    'name': 'Shopify Connector',
    'version': '19.0.1.0.0',
    'summary': 'Import Shopify storefront orders into Odoo as standard sale orders',
    'description': """
        Shopify Connector
        ==================
        Receives Shopify order-creation webhooks and creates confirmed Odoo
        sale orders from them, following the same architecture established by
        the Wix connector (webhook -> durable job queue -> cron -> sale.order).

        Phase 01 scope only: automatic order import. No inventory
        synchronization, no invoicing/payment registration, no accounting
        entries, no cancellation/return/refund/fulfillment synchronization,
        and no Bosta shipment booking are implemented by this module. Shipping
        carrier assignment is done through Odoo's normal delivery-method
        selection on the sale order, exactly like the Wix connector; this
        module has no dependency on any specific carrier module.
    """,
    'author': 'SDLC Corp',
    'maintainer': 'SDLC Corp',
    'category': 'Sales',
    'license': 'OPL-1',
    'depends': [
        'sale_management',
        'stock',
        'delivery',
        'contacts',
        'mail',
    ],
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'views/shopify_instance_views.xml',
        'views/shopify_order_import_job_views.xml',
        'views/shopify_order_ownership_exclusion_views.xml',
        'views/shopify_sync_log_views.xml',
        'views/sale_order_views.xml',
        'views/menu.xml',
        'data/cron.xml',
    ],
    'external_dependencies': {
        'python': ['requests'],
    },
    'installable': True,
    'application': True,
    'auto_install': False,
}
