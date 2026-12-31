from odoo import api, models


class AccountMoveLine(models.Model):
    _inherit = 'account.move.line'

    @api.depends('product_id', 'product_uom_id', 'move_id.partner_id')
    def _compute_tax_ids(self):
        super()._compute_tax_ids()
        for line in self:
            move = line.move_id
            if line.display_type != 'product' or move.move_type not in ('in_invoice', 'in_refund'):
                continue
            partner = move.partner_id.commercial_partner_id
            if not partner:
                continue
            if partner.with_company(move.company_id).sdlc_issues_einvoice:
                if not line.tax_ids:
                    tax = self.env['account.tax'].search([
                        ('type_tax_use', '=', 'purchase'), ('amount_type', '=', 'percent'),
                        ('amount', '=', 14.0), ('price_include', '=', False),
                        ('company_id', '=', move.company_id.id),
                    ], limit=1)
                    if tax:
                        line.tax_ids = tax
            else:
                line.tax_ids = False
