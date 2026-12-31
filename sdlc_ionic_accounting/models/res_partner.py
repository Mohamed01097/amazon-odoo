from odoo import fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    sdlc_issues_einvoice = fields.Boolean(
        string='Issues E-Invoice',
        company_dependent=True,
        tracking=False,
        help="Initial choice only (spec v7 item 16). If ticked, vendor bill lines "
             "default to the 14% purchase tax; if not, the full price is cost with "
             "no tax. The accountant can change the tax on any single bill without "
             "changing the vendor.",
    )
