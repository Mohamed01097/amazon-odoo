from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


class AmazonInstanceFeeInvoice(models.Model):
    _inherit = 'amazon.instance'

    amazon_recoverable_input_tax_account_id = fields.Many2one(
        'account.account', string='Recoverable Input VAT Account',
        check_company=True, ondelete='restrict',
        domain="[('company_ids', 'in', [company_id])]",
        help='Where fee VAT moves once Amazon\'s electronic fee invoice has '
             'arrived and been validated. Until then the VAT sits in the '
             'Pending Input VAT account, because it is not yet supported by '
             'a document the tax authority would accept.\n\n'
             'Leave empty to disable the transfer entirely.',
    )
    amazon_fee_invoice_clearing_account_id = fields.Many2one(
        'account.account', string='Amazon Fee Invoice Clearing Account',
        check_company=True, ondelete='restrict',
        domain="[('company_ids', 'in', [company_id])]",
        help='The intermediate account (201102 in the Egyptian chart) that an '
             'Amazon electronic fee invoice is booked to INSTEAD of the fee '
             'expense, because the expense was already recognised from the '
             'settlement report. Closing the invoice returns this account to '
             'zero.',
    )
    amazon_fee_supplier_partner_id = fields.Many2one(
        'res.partner', string='Amazon Fee Supplier',
        help='The Amazon entity that issues electronic fee invoices. Used to '
             'recognise an incoming vendor document as an Amazon fee invoice.',
    )

    def _check_fee_invoice_ready(self):
        self.ensure_one()
        if not self.amazon_pending_input_tax_account_id:
            raise UserError(_(
                'Configure the Pending Input VAT account before processing '
                'Amazon fee e-invoices.'
            ))
        if not self.amazon_recoverable_input_tax_account_id:
            raise UserError(_(
                'Configure the Recoverable Input VAT account on %(instance)s '
                'before transferring fee VAT. Without it there is nowhere for '
                'the VAT to go, and guessing an account would misstate the '
                'VAT return.', instance=self.display_name,
            ))


class AccountMoveFeeInvoice(models.Model):
    _inherit = 'account.move'

    amazon_fee_invoice_instance_id = fields.Many2one(
        'amazon.instance', string='Amazon Fee Invoice For',
        ondelete='restrict', copy=False,
        help='Set when this vendor bill or credit note is an Amazon '
             'electronic fee invoice.',
    )
    amazon_einvoice_uuid = fields.Char(
        string='Electronic Invoice UUID', copy=False, index=True,
        help='The UUID Amazon assigns to the electronic document. Recorded as '
             'received -- never generated here, because a fabricated UUID '
             'would be worse than a missing one.',
    )
    amazon_einvoice_reference = fields.Char(
        string='Electronic Invoice Reference', copy=False, index=True,
        help='Amazon\'s own document reference, for example the NBPA-style '
             'invoice number printed on the document.',
    )
    amazon_fee_tax_line_ids = fields.Many2many(
        'amazon.settlement.report.line',
        relation='amazon_fee_invoice_tax_line_rel',
        column1='move_id', column2='line_id',
        string='Settlement Fee Tax Evidence', copy=False,
        help='The settlement "Tax on fee" rows this electronic invoice '
             'documents. This link is what makes the VAT transfer traceable '
             'back to the fee it belongs to.',
    )
    amazon_fee_vat_transferred = fields.Boolean(
        string='Fee VAT Transferred', default=False, copy=False, readonly=True,
        help='Set once this document\'s fee VAT has moved from Pending to '
             'Recoverable Input VAT. It is what stops the same VAT being '
             'recovered twice.',
    )
    amazon_fee_vat_move_id = fields.Many2one(
        'account.move', string='Fee VAT Transfer Entry',
        ondelete='set null', copy=False, readonly=True,
    )
    amazon_fee_close_move_id = fields.Many2one(
        'account.move', string='Fee Invoice Closing Entry',
        ondelete='set null', copy=False, readonly=True,
        help='The entry that settles this fee invoice against the fees the '
             'settlement already deducted.',
    )
    amazon_fee_close_source_id = fields.Many2one(
        'account.move', string='Closes Fee Invoice',
        ondelete='set null', copy=False, readonly=True,
        help='On a closing entry: the Amazon fee invoice it settles.',
    )

    def init(self):
        super().init()
        # A partial unique index rather than a plain constraint: only
        # documents that actually carry a UUID are constrained, so the vast
        # majority of non-Amazon bills are unaffected. Processing the same
        # electronic document twice is the duplicate this prevents.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            account_move_amazon_einvoice_uuid_uniq
            ON account_move (company_id, amazon_einvoice_uuid)
            WHERE amazon_einvoice_uuid IS NOT NULL
              AND amazon_einvoice_uuid <> ''
        """)

    @api.constrains('amazon_fee_invoice_instance_id', 'move_type')
    def _check_fee_invoice_type(self):
        for move in self:
            if not move.amazon_fee_invoice_instance_id:
                continue
            if move.move_type not in ('in_invoice', 'in_refund'):
                raise UserError(_(
                    'Only a vendor bill or a vendor credit note can be an '
                    'Amazon electronic fee invoice.'
                ))
            if move.company_id != move.amazon_fee_invoice_instance_id.company_id:
                raise UserError(_(
                    'The document and the Amazon instance must belong to the '
                    'same company.'
                ))

    def _amazon_fee_vat_amount(self):
        """VAT this document documents, taken from the settlement evidence.

        Deliberately read from the linked settlement "Tax on fee" rows rather
        than from the bill's own tax lines: the pending balance was created
        from those rows, so transferring anything else would leave a residue
        in the pending account that nobody could explain.
        """
        self.ensure_one()
        amount = sum(abs(line.amount) for line in self.amazon_fee_tax_line_ids)
        return self.company_id.currency_id.round(amount)

    def action_transfer_fee_vat(self):
        """Move documented fee VAT from Pending to Recoverable Input VAT.

        AMAZON-V9 Sec 5. The transfer is a reclassification between two
        accounts the instance already configures for this purpose; it does
        not re-recognise VAT, create fee expense, or create a supplier
        liability, all of which the settlement import already did.
        """
        self.ensure_one()
        instance = self.amazon_fee_invoice_instance_id
        if not instance:
            raise UserError(_('This document is not an Amazon fee e-invoice.'))
        instance._check_amazon_manager_access()
        if not (
            self.env.su
            or self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        ):
            raise AccessError(_(
                'Transferring VAT also requires accounting rights.'))
        instance._check_fee_invoice_ready()
        if self.state != 'posted':
            raise UserError(_(
                'Validate the electronic invoice before transferring its VAT. '
                'VAT recovered against an unvalidated document is a VAT return '
                'that cannot be defended.'
            ))
        if self.amazon_fee_vat_transferred:
            raise UserError(_(
                'This document\'s fee VAT has already been transferred'
                '%(entry)s. Transferring it again would recover the same VAT '
                'twice.',
                entry=_(' by entry %s', self.amazon_fee_vat_move_id.name)
                if self.amazon_fee_vat_move_id else '',
            ))
        if not self.amazon_fee_tax_line_ids:
            raise UserError(_(
                'Link this document to the settlement "Tax on fee" rows it '
                'documents first. Without that evidence there is nothing to '
                'prove which pending VAT this invoice releases.'
            ))
        foreign = self.amazon_fee_tax_line_ids.filtered(
            lambda line: line.report_id.instance_id != instance)
        if foreign:
            raise UserError(_(
                'All linked settlement rows must belong to %(instance)s.',
                instance=instance.display_name,
            ))
        non_tax = self.amazon_fee_tax_line_ids.filtered(
            lambda line: not line.is_fee_tax)
        if non_tax:
            raise UserError(_(
                '%(count)s linked row(s) are not "Tax on fee" rows. Only '
                'Amazon\'s own explicit VAT rows may be released this way.',
                count=len(non_tax),
            ))
        reused = self.env['account.move'].sudo().search([
            ('id', '!=', self.id),
            ('amazon_fee_vat_transferred', '=', True),
            ('amazon_fee_tax_line_ids', 'in', self.amazon_fee_tax_line_ids.ids),
        ], limit=1)
        if reused:
            raise UserError(_(
                'Entry %(name)s already released VAT for at least one of these '
                'settlement rows.', name=reused.name,
            ))

        amount = self._amazon_fee_vat_amount()
        if not amount:
            raise UserError(_('The linked evidence carries no VAT amount.'))

        journal = instance.settlement_journal_id
        if not journal:
            raise UserError(_('Configure the Amazon journal on %(instance)s.',
                              instance=instance.display_name))
        # A credit note releases VAT in the opposite direction: it reduces
        # recoverable VAT and puts the pending balance back.
        sign = -1.0 if self.move_type == 'in_refund' else 1.0
        recoverable = instance.amazon_recoverable_input_tax_account_id
        pending = instance.amazon_pending_input_tax_account_id
        move = self.env['account.move'].sudo().create({
            'move_type': 'entry',
            'journal_id': journal.id,
            'company_id': self.company_id.id,
            'date': self.date,
            'ref': _('Amazon fee VAT released by %(doc)s', doc=self.name),
            'line_ids': [
                (0, 0, {
                    'name': _('Recoverable fee VAT -- %s', self.name),
                    'account_id': recoverable.id,
                    'partner_id': self.partner_id.id,
                    'debit': amount if sign > 0 else 0.0,
                    'credit': 0.0 if sign > 0 else amount,
                }),
                (0, 0, {
                    'name': _('Pending fee VAT released -- %s', self.name),
                    'account_id': pending.id,
                    'partner_id': self.partner_id.id,
                    'debit': 0.0 if sign > 0 else amount,
                    'credit': amount if sign > 0 else 0.0,
                }),
            ],
        })
        # Left in Draft, consistent with every other entry this module
        # creates: a person posts it after looking at it.
        self.sudo().write({
            'amazon_fee_vat_transferred': True,
            'amazon_fee_vat_move_id': move.id,
        })
        self.message_post(body=_(
            'Amazon fee VAT of %(amount)s released from Pending to Recoverable '
            'Input VAT by %(user)s. Draft entry %(entry)s created.',
            amount=amount, user=self.env.user.display_name, entry=move.name,
        ))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Fee VAT Transfer'),
            'res_model': 'account.move',
            'res_id': move.id,
            'view_mode': 'form',
        }

    def action_close_fee_invoice(self):
        """Close an Amazon electronic fee invoice against the settlement.

        AMAZON-V9.5 (spec item 5, example 6). The fees were already deducted
        from Amazon's payout and recognised as expense (with their VAT in
        Pending Input VAT) when the settlement entry was created. The invoice
        that arrives weeks later is therefore only a document: it is booked
        to the clearing account instead of an expense, and this entry then

            Dr Vendor payable        invoice total      (the bill is paid)
            Cr Fee invoice clearing  amount before VAT  (returns to zero)
            Cr Pending Input VAT     VAT                (leaves the pending)

        A credit note posts the mirror image. The entry is left in Draft; once
        it is posted the payable lines of the invoice and of this entry are
        reconciled automatically.
        """
        self.ensure_one()
        instance = self.amazon_fee_invoice_instance_id
        if not instance:
            raise UserError(_('This document is not an Amazon fee e-invoice.'))
        instance._check_amazon_manager_access()
        if not (
            self.env.su
            or self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        ):
            raise AccessError(_('Closing a fee invoice requires accounting rights.'))
        if self.state != 'posted':
            raise UserError(_('Validate the electronic invoice before closing it.'))
        if self.amazon_fee_close_move_id or self.amazon_fee_vat_transferred:
            raise UserError(_(
                'This fee invoice has already been closed or its VAT already '
                'released. Closing it again would release the same pending VAT '
                'twice.'))
        clearing = instance.amazon_fee_invoice_clearing_account_id
        pending = instance.amazon_pending_input_tax_account_id
        if not clearing or not pending:
            raise UserError(_(
                'Configure the Fee Invoice Clearing account and the Pending '
                'Input VAT account on %(instance)s first.',
                instance=instance.display_name))
        currency = self.company_id.currency_id
        if self.currency_id != currency:
            raise UserError(_(
                'Fee invoices in a foreign currency are not supported here.'))
        # Guard against the duplicate the spec warns about: booking the
        # invoice to an expense account recognises the fee a second time.
        expense_lines = self.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product'
            and l.account_id.account_type in (
                'expense', 'expense_direct_cost', 'expense_depreciation'))
        if expense_lines:
            raise UserError(_(
                'This invoice is booked to expense account %(account)s. The fee '
                'was already expensed from the settlement report, so book the '
                'invoice lines to the clearing account %(clearing)s instead, '
                'otherwise the expense is recorded twice.',
                account=expense_lines[:1].account_id.display_name,
                clearing=clearing.display_name))
        payable_lines = self.line_ids.filtered(
            lambda l: l.account_id.account_type == 'liability_payable')
        if not payable_lines:
            raise UserError(_('The invoice has no payable line.'))
        payable_account = payable_lines[:1].account_id
        total = currency.round(abs(sum(payable_lines.mapped('balance'))))
        vat = currency.round(abs(sum(
            self.line_ids.filtered('tax_line_id').mapped('balance'))))
        base = currency.round(total - vat)
        if not total:
            raise UserError(_('The invoice total is zero; there is nothing to close.'))
        sign = 1.0 if self.move_type == 'in_invoice' else -1.0
        journal = instance.settlement_journal_id
        if not journal:
            raise UserError(_('Configure the Amazon journal on %(instance)s.',
                              instance=instance.display_name))

        def side(amount, debit):
            amount = amount * sign
            positive = amount >= 0
            amount = abs(amount)
            return {'debit': amount if positive == debit else 0.0,
                    'credit': amount if positive != debit else 0.0}

        lines = [
            (0, 0, dict(side(total, True), **{
                'name': _('Fee invoice settled -- %s', self.name),
                'account_id': payable_account.id,
                'partner_id': self.partner_id.id})),
            (0, 0, dict(side(base, False), **{
                'name': _('Fee invoice clearing -- %s', self.name),
                'account_id': clearing.id,
                'partner_id': self.partner_id.id})),
        ]
        if vat:
            lines.append((0, 0, dict(side(vat, False), **{
                'name': _('Pending fee VAT released -- %s', self.name),
                'account_id': pending.id,
                'partner_id': self.partner_id.id})))
        move = self.env['account.move'].sudo().create({
            'move_type': 'entry',
            'journal_id': journal.id,
            'company_id': self.company_id.id,
            'date': self.invoice_date or self.date,
            'ref': _('Amazon fee invoice closed: %(doc)s', doc=self.name),
            'amazon_fee_close_source_id': self.id,
            'line_ids': lines,
        })
        self.sudo().write({
            'amazon_fee_close_move_id': move.id,
            # Blocks the older Pending -> Recoverable transfer: both release
            # the same pending VAT.
            'amazon_fee_vat_transferred': True,
            'amazon_fee_vat_move_id': move.id,
        })
        self.message_post(body=_(
            'Amazon fee invoice closed by %(user)s: payable %(total)s, clearing '
            '%(base)s, pending VAT %(vat)s. Draft entry %(entry)s created.',
            user=self.env.user.display_name, total=total, base=base, vat=vat,
            entry=move.name))
        return {
            'type': 'ir.actions.act_window', 'name': _('Fee Invoice Closing'),
            'res_model': 'account.move', 'res_id': move.id, 'view_mode': 'form',
        }

    def _post(self, soft=True):
        posted = super()._post(soft=soft)
        for move in posted.filtered('amazon_fee_close_source_id'):
            source = move.amazon_fee_close_source_id
            for account in (move.line_ids | source.line_ids).mapped('account_id'):
                if not account.reconcile:
                    continue
                pair = (move.line_ids | source.line_ids).filtered(
                    lambda l, a=account: l.account_id == a
                    and l.parent_state == 'posted' and not l.reconciled)
                if len(pair.mapped('move_id')) == 2 and sum(pair.mapped('balance')) == 0.0:
                    pair.reconcile()
        return posted

