from odoo import fields, models


class ShopifySyncLog(models.Model):
    _inherit = 'shopify.sync.log'

    operation = fields.Selection(selection_add=[
        ('inventory_mapping_resolve', 'Inventory Mapping Resolution'),
        ('inventory_preview', 'Inventory Sync Preview'),
        ('inventory_publish', 'Inventory Publish'),
        ('inventory_reconcile', 'Inventory Reconciliation'),
    ], ondelete={
        'inventory_mapping_resolve': 'cascade',
        'inventory_preview': 'cascade',
        'inventory_publish': 'cascade',
        'inventory_reconcile': 'cascade',
    })
