{
    'name': 'SDLC Ionic Accounting Tools',
    'version': '19.0.1.1.0',
    'category': 'Accounting',
    'summary': 'Opening-entry import (draft, once) and vendor e-invoice flag for purchase tax',
    'license': 'OPL-1',
    'author': 'SDLC',
    'depends': ['account'],
    'data': [
        'security/ir.model.access.csv',
        'views/res_partner_view.xml',
        'wizard/opening_import_view.xml',
    ],
    'installable': True,
    'application': False,
}
