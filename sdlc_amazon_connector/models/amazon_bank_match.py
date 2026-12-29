from odoo import _, models
from odoo.exceptions import AccessError, UserError


class AccountBankStatementLineMatch(models.Model):
    """Bank matching on Odoo 19 Community (spec item 35, test 3).

    Community has no bank-reconciliation widget (it belongs to Enterprise's
    account_accountant). Its documented mechanism is what this method does
    explicitly and audibly: a bank statement line first sits in the journal's
    suspense account (201001); matching it to an outstanding payment means
    moving that line onto the payment's outstanding account (101003 /
    101002 / the platform account) and reconciling the two items.

    Nothing is guessed: the amount and journal must match exactly, one
    statement line is matched to one payment, and it only happens when the
    accountant presses the action. Unmatched statement lines simply stay in
    the suspense account, which must be zero at month end.
    """

    _inherit = 'account.bank.statement.line'

    def action_match_outstanding_payment(self, payment):
        self.ensure_one()
        if not (
            self.env.su
            or self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        ):
            raise AccessError(_('Bank matching requires accounting rights.'))
        if self.is_reconciled:
            raise UserError(_('This statement line is already reconciled.'))
        payment.ensure_one()
        if payment.state not in ('in_process', 'paid'):
            raise UserError(_('Only a posted payment can be matched to a statement line.'))
        if payment.journal_id != self.journal_id:
            raise UserError(_('The payment and the statement line belong to different journals.'))
        liquidity, _counterpart, _writeoff = payment._seek_for_lines()
        stmt_liquidity, suspense, _other = self._seek_for_lines()
        if len(liquidity) != 1 or len(suspense) != 1:
            raise UserError(_('Cannot match: the payment or the statement line has an unexpected shape.'))
        if liquidity.reconciled:
            raise UserError(_('This payment is already matched to a bank statement line.'))
        currency = self.company_id.currency_id
        if currency.compare_amounts(liquidity.balance + suspense.balance, 0.0) != 0:
            raise UserError(_(
                'The amounts differ: payment %(payment)s, statement line '
                '%(line)s. Match only exact amounts; handle a difference with a '
                'manual entry.', payment=liquidity.balance, line=-suspense.balance))
        suspense.sudo().with_context(skip_account_move_synchronization=True).write({
            'account_id': liquidity.account_id.id,
            'partner_id': payment.partner_id.id,
        })
        (suspense | liquidity).sudo().reconcile()
        return True
