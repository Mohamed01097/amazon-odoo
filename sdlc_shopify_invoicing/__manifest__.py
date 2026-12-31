{
    'name': 'SDLC Shopify Draft Invoicing',
    'version': '19.0.1.0.0',
    'category': 'Sales',
    'summary': 'Draft customer invoice for Shopify orders on delivery date (never posted)',
    'description': """
Spec v7 item 24: the sale is recorded when the customer receives the order,
not when the courier takes the shipment.

When a Shopify order's delivery is confirmed (the delivered timestamp written on
its delivery order by the Bosta connector, or the manual button), a DRAFT
customer invoice is created, dated on the delivery day (Cairo time). The
invoice is never posted and no payment is registered: both stay with the
accountant. Disabled by default, per Shopify connection.
""",
    'license': 'OPL-1',
    'author': 'SDLC',
    'depends': ['sdlc_shopify_connector'],
    'data': [
        'views/shopify_instance_view.xml',
        'views/sale_order_view.xml',
    ],
    'installable': True,
    'application': False,
}
