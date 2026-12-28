from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


class AmazonAdvertisingReconcileWizard(models.TransientModel):
    """Match a settlement's advertising payable items against the Amazon
    advertising vendor bills they pay.

    AMAZON-V9 Sec 4. Under the Vendor Bill Clearing policy the settlement
    deduction already lands on the advertising vendor's payable, so the
    deduction and the bill are two sides of the same liability and belong
    together. This wizard shows the candidates and reconciles the ones a
    person chooses, through standard Odoo reconciliation.

    It deliberately does NOT reconcile automatically on matching amounts.
    Two advertising charges of the same size in the same month are ordinary,
    and silently pairing the wrong two would leave both the bill and the
    deduction looking settled while the real pair stayed open.
    """

    _name = 'amazon.advertising.reconcile.wizard'
    _description = 'Reconcile Amazon Advertising Payable'

    instance_id = fields.Many2one(
        'amazon.instance', string='Amazon Instance', required=True,
        default=lambda self: self.env.context.get('default_instance_id'),
    )
    company_id = fields.Many2one(
        related='instance_id.company_id', readonly=True,
    )
    partner_id = fields.Many2one(
        related='instance_id.amazon_advertising_partner_id', readonly=True,
        string='Advertising Vendor',
    )
    currency_id = fields.Many2one(
        related='company_id.currency_id', readonly=True,
    )
    settlement_line_ids = fields.Many2many(
        'account.move.line', relation='amazon_adv_rec_settlement_rel',
        column1='wizard_id', column2='line_id',
        string='Settlement Advertising Items',
        domain="[('id', 'in', available_settlement_line_ids)]",
    )
    bill_line_ids = fields.Many2many(
        'account.move.line', relation='amazon_adv_rec_bill_rel',
        column1='wizard_id', column2='line_id',
        string='Vendor Bill / Credit Note Items',
        domain="[('id', 'in', available_bill_line_ids)]",
    )
    available_settlement_line_ids = fields.Many2many(
        'account.move.line', relation='amazon_adv_rec_avail_settlement_rel',
        column1='wizard_id', column2='line_id',
        compute='_compute_available_lines',
    )
    available_bill_line_ids = fields.Many2many(
        'account.move.line', relation='amazon_adv_rec_avail_bill_rel',
        column1='wizard_id', column2='line_id',
        compute='_compute_available_lines',
    )
    settlement_total = fields.Monetary(
        compute='_compute_totals', currency_field='currency_id',
        string='Selected Settlement Total',
    )
    bill_total = fields.Monetary(
        compute='_compute_totals', currency_field='currency_id',
        string='Selected Bill Total',
    )
    difference = fields.Monetary(
        compute='_compute_totals', currency_field='currency_id',
        help='What would remain open after reconciling the current selection. '
             'A non-zero difference is allowed -- Odoo reconciles partially -- '
             'but it is shown so it is a decision rather than a surprise.',
    )

    def _payable_account(self):
        self.ensure_one()
        partner = self.instance_id.amazon_advertising_partner_id
        if not partner:
            return self.env['account.account']
        return partner.with_company(self.company_id).property_account_payable_id

    @api.depends('instance_id')
    def _compute_available_lines(self):
        """Open items on the advertising vendor's payable, split by origin.

        Scoped by company, partner, account, and posting state, because each
        of those being wrong is a way to reconcile two things that have
        nothing to do with each other.
        """
        for wizard in self:
            account = wizard._payable_account()
            if not account or not wizard.instance_id:
                wizard.available_settlement_line_ids = False
                wizard.available_bill_line_ids = False
                continue
            domain = [
                ('account_id', '=', account.id),
                ('partner_id', '=', wizard.instance_id.amazon_advertising_partner_id.id),
                ('company_id', '=', wizard.company_id.id),
                ('parent_state', '=', 'posted'),
                ('reconciled', '=', False),
            ]
            lines = self.env['account.move.line'].search(domain)
            wizard.available_settlement_line_ids = lines.filtered(
                lambda line: line.move_id.amazon_settlement_id
            )
            wizard.available_bill_line_ids = lines.filtered(
                lambda line: line.move_id.move_type in ('in_invoice', 'in_refund')
            )

    @api.depends('settlement_line_ids', 'bill_line_ids')
    def _compute_totals(self):
        for wizard in self:
            settlement = sum(wizard.settlement_line_ids.mapped('amount_residual'))
            bill = sum(wizard.bill_line_ids.mapped('amount_residual'))
            wizard.settlement_total = settlement
            wizard.bill_total = bill
            wizard.difference = settlement + bill

    def _check_access_rights(self):
        self.ensure_one()
        self.instance_id._check_amazon_manager_access()
        if not (
            self.env.su
            or self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        ):
            raise AccessError(_(
                'Reconciling a payable also requires accounting rights.'
            ))

    def action_reconcile(self):
        """Reconcile the chosen items through standard Odoo reconciliation."""
        self.ensure_one()
        self._check_access_rights()
        lines = self.settlement_line_ids | self.bill_line_ids
        if not self.settlement_line_ids or not self.bill_line_ids:
            raise UserError(_(
                'Choose at least one settlement item and at least one vendor '
                'bill or credit note item. Reconciling one side against itself '
                'would clear the balance without matching anything.'
            ))
        account = self._payable_account()
        wrong_account = lines.filtered(lambda line: line.account_id != account)
        if wrong_account:
            raise UserError(_(
                "Every item must be on the advertising vendor's payable account %(account)s.",
                account=account.display_name,
            ))
        wrong_company = lines.filtered(lambda line: line.company_id != self.company_id)
        if wrong_company:
            raise UserError(_('Every item must belong to %(company)s.',
                              company=self.company_id.display_name))
        wrong_partner = lines.filtered(
            lambda line: line.partner_id != self.partner_id)
        if wrong_partner:
            raise UserError(_(
                'Every item must belong to the advertising vendor %(partner)s.',
                partner=self.partner_id.display_name,
            ))
        wrong_currency = lines.filtered(
            lambda line: line.currency_id != lines[0].currency_id)
        if wrong_currency:
            raise UserError(_(
                'All selected items must share one currency; reconciling across '
                'currencies here would hide an exchange difference.'
            ))
        draft = lines.filtered(lambda line: line.move_id.state != 'posted')
        if draft:
            raise UserError(_(
                'Only posted documents can be reconciled. %(count)s selected '
                'item(s) are still draft.', count=len(draft),
            ))
        already = lines.filtered(lambda line: line.reconciled)
        if already:
            raise UserError(_('%(count)s selected item(s) are already reconciled.',
                              count=len(already)))

        lines.reconcile()
        body = _(
            'Amazon advertising payable reconciled by %(user)s: %(settlements)s '
            'settlement item(s) against %(bills)s vendor document item(s).',
            user=self.env.user.display_name,
            settlements=len(self.settlement_line_ids), bills=len(self.bill_line_ids),
        )
        for settlement in self.settlement_line_ids.move_id.amazon_settlement_id:
            if hasattr(settlement, 'message_post'):
                settlement.sudo().message_post(body=body)
        return {'type': 'ir.actions.act_window_close'}


class AmazonInstanceAdvertisingReconcile(models.Model):
    _inherit = 'amazon.instance'

    amazon_advertising_overdue_days = fields.Integer(
        string='Advertising Invoice Overdue (days)', default=0,
        help='Raise a warning when an advertising charge has gone this many '
             'days without a matching vendor bill. Zero disables the warning, '
             'which is the default.',
    )

    def _advertising_unreconciled_lines(self):
        """Open advertising payable items generated from settlements."""
        self.ensure_one()
        partner = self.amazon_advertising_partner_id
        if not partner:
            return self.env['account.move.line']
        account = partner.with_company(self.company_id).property_account_payable_id
        if not account:
            return self.env['account.move.line']
        return self.env['account.move.line'].search([
            ('account_id', '=', account.id),
            ('partner_id', '=', partner.id),
            ('company_id', '=', self.company_id.id),
            ('parent_state', '=', 'posted'),
            ('reconciled', '=', False),
        ]).filtered(lambda line: line.move_id.amazon_settlement_id)

    def action_open_advertising_reconcile(self):
        self.ensure_one()
        self._check_amazon_manager_access()
        if self.amazon_advertising_policy != 'vendor_bill_clearing':
            raise UserError(_(
                'Advertising reconciliation applies to the Vendor Bill Clearing '
                'policy. This instance books advertising as a direct expense, so '
                'there is no payable to clear.'
            ))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Reconcile Amazon Advertising'),
            'res_model': 'amazon.advertising.reconcile.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_instance_id': self.id},
        }

    def action_view_unreconciled_advertising(self):
        self.ensure_one()
        lines = self._advertising_unreconciled_lines()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Unreconciled Amazon Advertising'),
            'res_model': 'account.move.line',
            'view_mode': 'list,form',
            'domain': [('id', 'in', lines.ids)],
        }

    def _cron_check_advertising_overdue(self):
        """Warn once per overdue advertising item, never repeatedly.

        The activity is keyed to the journal item, and an existing open
        activity on the same item suppresses a second one -- a daily cron
        that re-alerted every morning would train everybody to ignore it.
        """
        today = fields.Date.context_today(self)
        activity_type = self.env.ref('mail.mail_activity_data_todo', raise_if_not_found=False)
        for instance in self.search([('amazon_advertising_overdue_days', '>', 0)]):
            limit = instance.amazon_advertising_overdue_days
            for line in instance._advertising_unreconciled_lines():
                age = (today - line.date).days if line.date else 0
                if age < limit:
                    continue
                existing = self.env['mail.activity'].search_count([
                    ('res_model', '=', 'account.move'),
                    ('res_id', '=', line.move_id.id),
                    ('summary', '=', 'Amazon advertising invoice missing'),
                ])
                if existing:
                    continue
                self.env['mail.activity'].create({
                    'res_model_id': self.env['ir.model']._get_id('account.move'),
                    'res_id': line.move_id.id,
                    'activity_type_id': activity_type.id if activity_type else False,
                    'summary': 'Amazon advertising invoice missing',
                    'note': _(
                        'Advertising charge of %(amount)s has been open for '
                        '%(age)s days with no matching vendor bill.',
                        amount=abs(line.amount_residual), age=age,
                    ),
                    'user_id': self.env.user.id,
                })
        return True
