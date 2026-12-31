{
    'name': 'SDLC Stock Guards',
    'version': '19.0.1.0.0',
    'category': 'Inventory',
    'summary': 'Block negative stock in internal locations and zero-cost issues (per company)',
    'description': """
Spec v7 items 3 and 27 (ionic Live):
 * no negative stock in any internal location,
 * no zero-cost sale / consumption / scrap / manufacturing issue,
   unless a written approval is recorded on the product.
Both options are off by default and switched on per company.
""",
    'author': 'SDLC',
    'license': 'OPL-1',
    'depends': ['stock', 'stock_account'],
    'data': ['views/res_company_view.xml', 'views/product_template_view.xml'],
    'installable': True,
    'application': False,
}
