from collections import defaultdict

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError


class AccountMoveVatClosing(models.Model):
    _inherit = 'account.move'

    amazon_vat_closing_from = fields.Date(string='VAT Closing From', copy=False, readonly=True)
    amazon_vat_closing_to = fields.Date(string='VAT Closing To', copy=False, readonly=True)


class AmazonVatClosingWizard(models.TransientModel):
    """Draft VAT closing entry for a period (spec item 35, test 2).

    Odoo 19 Community has no tax-closing entry (that lives in Enterprise's
    account_reports). This wizard creates it as a DRAFT:

        Dr output VAT accounts   (their credit balance for the period)
        Cr input VAT accounts    (their debit balance for the period)
        Cr VAT payable           (the difference, with the tax authority as
                                  partner) -- or Dr when a refund is due

    Pending-input accounts (104043/104044) are never touched: pending VAT is
    not in the return until the electronic invoice releases it.
    Nothing is posted: the accountant reviews and posts it.
    """

    _name = 'amazon.vat.closing.wizard'
    _description = 'Create VAT Closing Entry'

    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company)
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    journal_id = fields.Many2one(
        'account.journal', required=True,
        domain="[('company_id', '=', company_id), ('type', '=', 'general')]")
    payable_account_id = fields.Many2one(
        'account.account', string='VAT Payable Account', required=True,
        domain="[('company_ids', 'in', [company_id]), ('reconcile', '=', True)]",
        help='202003 in the Egyptian chart. Must be reconcilable: the payment '
             'to the tax authority is reconciled against this account.')
    partner_id = fields.Many2one(
        'res.partner', string='Tax Authority', required=True,
        help='The partner carried on the payable line, so that the closing '
             'entry and the payment match each other.')
    result_note = fields.Text(readonly=True)

    def _check_access(self):
        if not (
            self.env.su
            or self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        ):
            raise AccessError(_('VAT closing requires accounting rights.'))

    def _tax_accounts(self):
        """(output_accounts, input_accounts) of the company's taxes."""
        taxes = self.env['account.tax'].sudo().with_context(active_test=False).search([
            ('company_id', '=', self.company_id.id)])
        output, vat_input = self.env['account.account'], self.env['account.account']
        for tax in taxes:
            accounts = (tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids).filtered(
                lambda l: l.repartition_type == 'tax').mapped('account_id')
            if tax.type_tax_use == 'sale':
                output |= accounts
            elif tax.type_tax_use == 'purchase':
                vat_input |= accounts
        return output - self.payable_account_id, vat_input - self.payable_account_id

    def action_create_closing_entry(self):
        self.ensure_one()
        self._check_access()
        if self.date_from > self.date_to:
            raise UserError(_('The period start must not be after its end.'))
        overlap = self.env['account.move'].sudo().search([
            ('company_id', '=', self.company_id.id),
            ('amazon_vat_closing_from', '!=', False),
            ('state', '!=', 'cancel'),
            ('amazon_vat_closing_from', '<=', self.date_to),
            ('amazon_vat_closing_to', '>=', self.date_from),
        ], limit=1)
        if overlap:
            raise UserError(_(
                'The period overlaps VAT closing entry %(name)s. Closing the '
                'same VAT twice would double the liability. Cancel or delete '
                'that entry first.', name=overlap.name))
        output, vat_input = self._tax_accounts()
        if not (output | vat_input):
            raise UserError(_('No VAT accounts are configured on the taxes.'))
        groups = self.env['account.move.line'].sudo().read_group(
            [('company_id', '=', self.company_id.id), ('parent_state', '=', 'posted'),
             ('date', '>=', self.date_from), ('date', '<=', self.date_to),
             ('account_id', 'in', (output | vat_input).ids)],
            ['balance:sum'], ['account_id'], lazy=False)
        balances = defaultdict(float)
        for group in groups:
            balances[group['account_id'][0]] = group['balance']
        currency = self.company_id.currency_id
        lines, net = [], 0.0   # net > 0 means VAT payable
        for account in output | vat_input:
            balance = currency.round(balances.get(account.id, 0.0))
            if not balance:
                continue
            # Zero the account: a credit balance (output VAT) is debited.
            lines.append(Command.create({
                'name': _('VAT closing %(a)s - %(b)s', a=self.date_from, b=self.date_to),
                'account_id': account.id,
                'debit': -balance if balance < 0 else 0.0,
                'credit': balance if balance > 0 else 0.0,
            }))
            net += -balance
        net = currency.round(net)
        if not lines:
            raise UserError(_('There is no posted VAT movement in the period.'))
        lines.append(Command.create({
            'name': _('VAT payable %(a)s - %(b)s', a=self.date_from, b=self.date_to)
            if net >= 0 else _('VAT refundable %(a)s - %(b)s', a=self.date_from, b=self.date_to),
            'account_id': self.payable_account_id.id,
            'partner_id': self.partner_id.id,
            'debit': -net if net < 0 else 0.0,
            'credit': net if net > 0 else 0.0,
        }))
        move = self.env['account.move'].sudo().create({
            'move_type': 'entry', 'journal_id': self.journal_id.id,
            'company_id': self.company_id.id, 'date': self.date_to,
            'ref': _('VAT closing %(a)s - %(b)s', a=self.date_from, b=self.date_to),
            'amazon_vat_closing_from': self.date_from,
            'amazon_vat_closing_to': self.date_to,
            'line_ids': lines,
        })
        return {
            'type': 'ir.actions.act_window', 'name': _('VAT Closing'),
            'res_model': 'account.move', 'res_id': move.id, 'view_mode': 'form',
        }
