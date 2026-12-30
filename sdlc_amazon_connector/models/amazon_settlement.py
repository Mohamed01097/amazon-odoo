import csv
import hashlib
import io
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from dateutil import parser as date_parser

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


_logger = logging.getLogger(__name__)


SETTLEMENT_HEADER_FIELDS = (
    'settlement-id', 'settlement-start-date', 'settlement-end-date',
    'deposit-date', 'total-amount', 'currency',
)
SETTLEMENT_LINE_DIMENSIONS = (
    'transaction-type', 'order-id', 'merchant-order-id', 'adjustment-id',
    'shipment-id', 'marketplace-name', 'amount-type', 'amount-description',
    'fulfillment-id', 'posted-date', 'posted-date-time', 'order-item-code',
    'merchant-order-item-id', 'merchant-adjustment-item-id', 'sku',
    'promotion-id',
)
ACCOUNT_FIELD_BY_CATEGORY = {
    'sale': 'amazon_sales_account_id',
    'amazon_fee': 'amazon_fee_account_id',
    'fba_fee': 'amazon_fba_fee_account_id',
    'refund': 'amazon_refund_account_id',
    'promotion': 'amazon_promotion_account_id',
    'reimbursement': 'amazon_reimbursement_account_id',
    'adjustment': 'amazon_adjustment_account_id',
    'tax': 'amazon_tax_account_id',
    'shipping': 'amazon_shipping_account_id',
    'other_credit': 'amazon_other_credit_account_id',
    'other_debit': 'amazon_other_debit_account_id',
    # Deliberately no fallback to another Amazon account (contrast with the
    # fee_category fallback below): the correct destination is an unresolved
    # accountant decision (AMAZON-DEV-001/AMAZON-AUDIT-003 §5, §11). An empty
    # amazon_cod_refund_account_id makes _account_for_line return no account
    # at all, which the existing "No account mapping is configured" check in
    # action_create_accounting_entry already blocks on -- never silently
    # posted to sales, other-credit, or suspense.
    'cod_refund': 'amazon_cod_refund_account_id',
}
# Optional, more specific account per fee_category. When the specific field is
# empty the line falls back to the coarse category mapping above, so existing
# instances keep working unchanged.
FEE_ACCOUNT_FIELD_BY_FEE_CATEGORY = {
    'referral_commission': 'amazon_referral_fee_account_id',
    'fba_fulfillment': 'amazon_fba_fee_account_id',
    'storage': 'amazon_storage_fee_account_id',
    'advertising': 'amazon_advertising_account_id',
    'refund_administration': 'amazon_refund_fee_account_id',
    'shipping_service': 'amazon_shipping_service_fee_account_id',
    # AMAZON-V8 §2: the COD collection fee and the shipping chargeback are
    # both fulfillment charges Amazon bills the merchant, so the accountant
    # approved routing them to the FBA fee account rather than the generic
    # Amazon fee account. Mapped through the configured field, never a
    # hardcoded account code, so each company keeps its own destination.
    'cod_fee': 'amazon_fba_fee_account_id',
    'shipping_chargeback': 'amazon_fba_fee_account_id',
    # AMAZON-V8 §3: a removal fee is the same kind of inventory-handling
    # charge as storage and shares its account, but keeps its own
    # fee_category so removal stays separable from storage in reporting.
    'removal': 'amazon_storage_fee_account_id',
}
INVOICE_FINANCIAL_CATEGORIES = {'sale', 'refund', 'promotion', 'tax', 'shipping'}
# Categories whose amounts already contain VAT when the instance is flagged
# "Amazon Prices Include VAT". Amazon fees, FBA fees and reimbursements are
# deliberately excluded -- see FEE_VAT_INCLUSIVE_CATEGORIES below for the
# separate, narrower fee-side split.
TAX_INCLUSIVE_CATEGORIES = {'sale', 'refund', 'promotion', 'shipping'}
# Fee categories whose Amazon-reported amount already includes VAT, split
# when the instance is flagged "Amazon Fees Include VAT". Deliberately
# excludes 'storage' (storage/removal fees carry their own explicit "Tax on
# fee" row -- see is_fee_tax -- so splitting the base amount again would
# double-count that VAT) and 'advertising' (invoiced separately). A line
# whose own is_fee_tax is True is also never split here regardless of its
# fee_category, as an additional per-line guard against double extraction.
FEE_VAT_INCLUSIVE_CATEGORIES = {
    'referral_commission', 'fba_fulfillment', 'refund_administration', 'shipping_service',
    # AMAZON-V8 §2: approved inclusive VAT treatment for both merchant-billed
    # fulfillment charges. 'shipping_chargeback' was previously classified as
    # 'shipping_service' and so was already split; listing it here keeps that
    # treatment unchanged now that it has its own fee_category.
    'cod_fee', 'shipping_chargeback',
    # 'removal' is deliberately absent, for the same reason 'storage' is:
    # Amazon sends a separate explicit "Tax on fee" row for these, so
    # splitting the principal again would count that VAT twice.
}
# Amazon Egypt's V2 flat file reports dates as DD.MM.YYYY (optionally with a
# time part), never ISO. dateutil.parse with no hint reads that as MM.DD and
# dayfirst=True would instead corrupt the ISO timestamps used elsewhere
# (settlement-start-date/settlement-end-date arrive as ISO 8601), so this
# format is matched explicitly and everything else is left to dateutil.
SETTLEMENT_DMY_DATE_RE = re.compile(
    r'^(?P<day>\d{2})\.(?P<month>\d{2})\.(?P<year>\d{4})'
    r'(?:[ T](?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})'
    r'\s*(?:Z|UTC)?)?$',
    re.IGNORECASE,
)


class AmazonSettlementReport(models.Model):
    _name = 'amazon.settlement.report'
    _description = 'Amazon Settlement Report'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'settlement_end_date desc, id desc'
    _check_company_auto = True

    name = fields.Char(required=True, default='New', readonly=True, copy=False)
    instance_id = fields.Many2one(
        'amazon.instance', required=True, ondelete='cascade', index=True,
        check_company=True, readonly=True,
    )
    company_id = fields.Many2one(
        related='instance_id.company_id', store=True, readonly=True, index=True,
    )
    marketplace_id = fields.Char(
        related='instance_id.marketplace_id', store=True, readonly=True, index=True,
    )
    marketplace_ids = fields.Char(
        string='Amazon Marketplace IDs', readonly=True,
        help='Marketplace IDs returned in the Reports API metadata.',
    )
    settlement_id = fields.Char('Settlement ID', index=True, readonly=True, tracking=True)
    settlement_start_date = fields.Datetime(readonly=True, index=True)
    settlement_end_date = fields.Datetime(readonly=True, index=True)
    deposit_date = fields.Datetime(readonly=True, index=True)
    # Legacy date fields are retained for existing integrations and views.
    start_date = fields.Date('Start Date', readonly=True)
    end_date = fields.Date('End Date', readonly=True)

    currency_id = fields.Many2one('res.currency', readonly=True, ondelete='restrict')
    currency_code = fields.Char(readonly=True, index=True)
    reported_net_amount = fields.Monetary(
        currency_field='currency_id', readonly=True,
        help='Exact total-amount reported by Amazon. It is never derived locally.',
    )
    total_amount = fields.Monetary(
        related='reported_net_amount', currency_field='currency_id',
        store=True, readonly=True, string='Amazon Reported Payout',
    )
    calculated_net_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    reconciliation_difference = fields.Monetary(
        compute='_compute_reconciliation_difference', store=True,
        currency_field='currency_id',
    )

    gross_sales_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    refund_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    amazon_fee_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    reimbursement_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    promotion_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    adjustment_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    tax_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    other_credit_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )
    other_debit_amount = fields.Monetary(
        compute='_compute_financial_totals', store=True, currency_field='currency_id',
    )

    state = fields.Selection([
        ('draft', 'Draft'), ('downloaded', 'Downloaded'),
        ('processed', 'Processed'), ('reconciled', 'Reconciled'),
        ('imported', 'Imported'), ('incomplete', 'Incomplete'), ('error', 'Error'),
    ], default='draft', required=True, readonly=True, index=True, tracking=True)
    reconciliation_state = fields.Selection([
        ('pending', 'Pending'), ('matched', 'Matched'), ('mismatch', 'Mismatch'),
        ('incomplete', 'Incomplete'), ('error', 'Error'),
        ('manual_review', 'Manual Review'),
    ], default='pending', required=True, readonly=True, index=True, tracking=True)
    currency_mismatch = fields.Boolean(readonly=True, index=True)
    parsing_error_count = fields.Integer(readonly=True)
    parsing_error_log = fields.Text(readonly=True)
    raw_row_count = fields.Integer(
        readonly=True,
        help='Raw data rows for this settlement-id found in the flat file, '
             'before excluding the header summary row and per-order '
             'TransactionTotalAmount control rows. Compare against line_count '
             '+ control_row_count to spot unexpected drops.',
    )
    control_row_count = fields.Integer(
        readonly=True,
        help='Raw rows excluded as non-financial control rows (settlement '
             'summary echo, TransactionTotalAmount), not counted in line_count.',
    )

    report_id = fields.Char('Amazon Report ID', readonly=True, copy=False, index=True)
    report_document_id = fields.Char(readonly=True, copy=False, index=True)
    report_type = fields.Char(readonly=True)
    processing_status = fields.Char('Amazon Status', readonly=True)
    created_time = fields.Datetime(readonly=True)
    processing_start_time = fields.Datetime(readonly=True)
    processing_end_time = fields.Datetime(readonly=True)
    imported_at = fields.Datetime(readonly=True)
    last_synced_at = fields.Datetime(readonly=True)
    raw_header_source = fields.Text(
        readonly=True, groups='sdlc_amazon_connector.group_amazon_technical_admin',
    )

    line_ids = fields.One2many(
        'amazon.settlement.report.line', 'report_id', string='Financial Lines',
        readonly=True,
    )
    line_count = fields.Integer(compute='_compute_link_counts')
    order_count = fields.Integer(compute='_compute_link_counts')
    reimbursement_count = fields.Integer(compute='_compute_link_counts')
    sync_log_count = fields.Integer(compute='_compute_link_counts')

    account_move_id = fields.Many2one(
        'account.move', string='Accounting Entry', readonly=True, copy=False,
        ondelete='restrict', check_company=True, tracking=True,
    )
    account_move_ids = fields.One2many(
        'account.move', 'amazon_settlement_id', string='Accounting Entries', readonly=True,
        help='Every accounting entry generated for this settlement. With "Split Entries '
             'by Month" there is one per Cairo calendar month; account_move_id is always '
             'the latest month\'s entry, the one holding the single Amazon Clearing line. '
             'Without that option this holds exactly account_move_id itself.',
    )
    accounting_state = fields.Selection([
        ('not_ready', 'Not Ready'), ('ready', 'Ready'),
        ('draft_entry', 'Draft Entry'), ('posted', 'Posted'), ('error', 'Error'),
    ], compute='_compute_accounting_status', string='Accounting State')
    accounting_date = fields.Date(compute='_compute_accounting_status')
    accounting_mapping_errors = fields.Text(
        compute='_compute_accounting_status', string='Accounting Mapping Errors',
        groups='account.group_account_user,account.group_account_manager',
    )

    # Legacy links are retained read-only for upgrade compatibility.
    reimbursement_invoice_ids = fields.Many2many(
        'account.move', string='Legacy Reimbursement Invoices', readonly=True,
    )

    _settlement_unique = models.Constraint(
        'UNIQUE(instance_id, settlement_id)',
        'Settlement ID must be unique per Amazon instance.',
    )
    _account_move_unique = models.Constraint(
        'UNIQUE(account_move_id)',
        'An accounting entry can only belong to one Amazon settlement.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', 'New') == 'New':
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'amazon.settlement.report'
                ) or 'New'
        return super().create(vals_list)

    @api.depends('line_ids.amount', 'line_ids.normalized_category', 'line_ids.active')
    def _compute_financial_totals(self):
        for settlement in self:
            lines = settlement.line_ids.filtered('active')
            settlement.calculated_net_amount = sum(lines.mapped('amount'))
            settlement.gross_sales_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'sale').mapped('amount')
            )
            settlement.refund_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'refund').mapped('amount')
            )
            settlement.amazon_fee_amount = sum(
                lines.filtered(lambda line: line.normalized_category in ('amazon_fee', 'fba_fee')).mapped('amount')
            )
            settlement.reimbursement_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'reimbursement').mapped('amount')
            )
            settlement.promotion_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'promotion').mapped('amount')
            )
            settlement.adjustment_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'adjustment').mapped('amount')
            )
            settlement.tax_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'tax').mapped('amount')
            )
            settlement.other_credit_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'other_credit').mapped('amount')
            )
            settlement.other_debit_amount = sum(
                lines.filtered(lambda line: line.normalized_category == 'other_debit').mapped('amount')
            )

    @api.depends('reported_net_amount', 'calculated_net_amount')
    def _compute_reconciliation_difference(self):
        for settlement in self:
            settlement.reconciliation_difference = (
                settlement.reported_net_amount - settlement.calculated_net_amount
            )

    def _compute_link_counts(self):
        sync_logs = self.env['amazon.sync.log'].sudo()
        for settlement in self:
            lines = settlement.line_ids.filtered('active')
            settlement.line_count = len(lines)
            settlement.order_count = len(lines.mapped('amazon_order_record_id'))
            settlement.reimbursement_count = len(lines.mapped('reimbursement_id'))
            settlement.sync_log_count = sync_logs.search_count([
                ('source_model', '=', settlement._name),
                ('source_id', '=', settlement.id),
            ])

    @api.depends(
        'account_move_id', 'account_move_id.state', 'account_move_ids.state', 'deposit_date',
        'settlement_end_date', 'state', 'reconciliation_state',
        'parsing_error_count', 'currency_mismatch', 'currency_id',
        'line_ids.active', 'line_ids.normalized_category', 'line_ids.currency_id',
        'line_ids.order_link_state', 'line_ids.reimbursement_id.financial_state',
        'instance_id.settlement_accounting_strategy',
        'instance_id.settlement_accounting_cutoff_date',
        'instance_id.settlement_journal_id',
        'instance_id.amazon_clearing_account_id',
        'instance_id.amazon_sales_account_id',
        'instance_id.amazon_refund_account_id',
        'instance_id.amazon_fee_account_id',
        'instance_id.amazon_fba_fee_account_id',
        'instance_id.amazon_referral_fee_account_id',
        'instance_id.amazon_storage_fee_account_id',
        'instance_id.amazon_advertising_account_id',
        'instance_id.amazon_refund_fee_account_id',
        'instance_id.amazon_shipping_service_fee_account_id',
        'line_ids.fee_category',
        'instance_id.amazon_reimbursement_account_id',
        'instance_id.amazon_promotion_account_id',
        'instance_id.amazon_adjustment_account_id',
        'instance_id.amazon_shipping_account_id',
        'instance_id.amazon_tax_account_id',
        'instance_id.amazon_other_credit_account_id',
        'instance_id.amazon_other_debit_account_id',
        'instance_id.amazon_month_carry_account_id',
        'instance_id.settlement_split_by_month',
    )
    def _compute_accounting_status(self):
        for settlement in self:
            settlement.accounting_date = (
                settlement.account_move_id.date
                if settlement.account_move_id
                else (
                    settlement.deposit_date.date() if settlement.deposit_date
                    else settlement.settlement_end_date.date()
                    if settlement.settlement_end_date else False
                )
            )
            if settlement.account_move_id:
                settlement.accounting_state = (
                    'posted' if settlement._moves_all_posted() else 'draft_entry'
                )
                settlement.accounting_mapping_errors = False
                continue
            errors = settlement.sudo()._accounting_validation_errors()
            settlement.accounting_mapping_errors = '\n'.join(errors) or False
            if settlement.reconciliation_state != 'matched':
                settlement.accounting_state = 'not_ready'
            else:
                settlement.accounting_state = 'error' if errors else 'ready'

    def _open_records(self, title, model_name, records):
        self.ensure_one()
        records = records.exists()
        action = {
            'type': 'ir.actions.act_window', 'name': title,
            'res_model': model_name, 'view_mode': 'list,form',
            'domain': [('id', 'in', records.ids)],
        }
        if len(records) == 1:
            action.update({'view_mode': 'form', 'res_id': records.id})
        return action

    def action_view_orders(self):
        return self._open_records(
            _('Amazon Orders'), 'amazon.sale.order',
            self.line_ids.mapped('amazon_order_record_id'),
        )

    def action_view_reimbursements(self):
        return self._open_records(
            _('FBA Reimbursements'), 'amazon.fba.reimbursement',
            self.line_ids.mapped('reimbursement_id'),
        )

    def action_view_sync_logs(self):
        records = self.env['amazon.sync.log'].search([
            ('source_model', '=', self._name), ('source_id', '=', self.id),
        ])
        return self._open_records(_('Sync Logs'), records._name, records)

    def _all_moves(self):
        self.ensure_one()
        return self.account_move_id | self.account_move_ids

    def _moves_all_posted(self):
        """True only when every accounting entry of this settlement is
        posted -- with "Split Entries by Month" there can be several, and
        payout/reconciliation readiness must never treat a settlement as
        fully posted while any one of its monthly entries is still draft.
        """
        self.ensure_one()
        moves = self._all_moves()
        return bool(moves) and all(move.state == 'posted' for move in moves)

    def _pre_cutoff_lines(self):
        """Active lines whose applicable transaction day (Cairo) is before the
        Settlement Accounting Cut-Off.

        Only meaningful with "Account by Amazon Transaction Date" enabled. Their
        money is treated as already inside the company's opening balance on the
        Clearing account (an explicit, reviewable accounting prerequisite -- this
        never assumes that on its own), so it is not booked again as current-period
        revenue/expense; a separate entry closes exactly this amount against the
        Clearing account instead. The Cut-Off used here is always
        settlement_accounting_cutoff_date -- never order_import_cutover_at,
        fba_sale_stock_cutover_at, or any inventory-audit timestamp.
        """
        self.ensure_one()
        instance = self.instance_id
        empty = self.env['amazon.settlement.report.line']
        cutoff = instance.settlement_accounting_cutoff_date
        if not instance.settlement_use_transaction_date or not cutoff:
            return empty
        tz = ZoneInfo(self.company_id.partner_id.tz or 'Africa/Cairo')

        def is_before(line):
            stamp = line._accounting_stamp()
            if not stamp:
                return False
            return stamp.replace(tzinfo=timezone.utc).astimezone(tz).date() < cutoff
        return self.line_ids.filtered('active').filtered(is_before)

    def _reset_blocking_reasons(self):
        """Every reason this settlement's accounting entries may not be deleted.

        Collected as a list rather than raised one at a time so the whole
        picture is reported at once -- a reset that fails four times in a row,
        each on a different objection, teaches nobody anything.
        """
        self.ensure_one()
        reasons = []
        moves = self._all_moves()
        if not moves:
            reasons.append(_('This settlement has no accounting entry to reset.'))
            return reasons

        posted = moves.filtered(lambda move: move.state != 'draft')
        if posted:
            # Deliberately rejects the WHOLE operation rather than resetting
            # the draft months and leaving the posted ones: a settlement
            # half-reset is neither its old entry nor a regenerable one, and
            # its Clearing would no longer equal its payout.
            reasons.append(_(
                'Entries %(names)s are not draft (%(states)s). A posted entry is '
                'reversed through accounting, never deleted, so the whole reset '
                'is refused rather than leaving this settlement half-reset.',
                names=', '.join(posted.mapped(lambda m: m.name or _('(unnamed)'))),
                states=', '.join(sorted(set(posted.mapped('state')))),
            ))

        foreign = moves.filtered(
            lambda move: move.amazon_settlement_id and move.amazon_settlement_id != self
        )
        if foreign:
            reasons.append(_(
                'Entry %(name)s belongs to another settlement and will not be touched.',
                name=foreign[:1].name or _('(unnamed)'),
            ))
        wrong_company = moves.filtered(lambda move: move.company_id != self.company_id)
        if wrong_company:
            reasons.append(_(
                'Entry %(name)s belongs to another company.',
                name=wrong_company[:1].name or _('(unnamed)'),
            ))

        allocations = self.payout_allocation_ids.filtered(lambda a: a.exists())
        if allocations:
            reasons.append(_(
                'This settlement is allocated to payout(s) %(payouts)s. Remove the '
                'payout allocation first -- deleting the entry underneath a payout '
                'would leave the payout reconciled against nothing.',
                payouts=', '.join(sorted(set(
                    allocations.mapped(lambda a: a.payout_id.display_name or '?')
                ))),
            ))

        reconciled = moves.line_ids.filtered(lambda line: line.reconciled)
        if reconciled:
            reasons.append(_(
                '%(count)s journal item(s) are already reconciled. Undo the '
                'reconciliation before resetting.', count=len(reconciled),
            ))
        partials = moves.line_ids.filtered(
            lambda line: line.matched_debit_ids or line.matched_credit_ids
        )
        if partials:
            reasons.append(_(
                '%(count)s journal item(s) carry partial reconciliations.',
                count=len(partials),
            ))
        return reasons

    def action_reset_accounting_entry(self):
        """Delete this settlement's own DRAFT accounting entries so they can be
        regenerated from corrected source data.

        AMAZON-V9 §3. Needed because a transaction-date or classification
        correction only reaches the books by rebuilding the entry, and the
        entry could not be deleted at all: the settlement's own
        ``clearing_move_line_id`` and ``account_move_id`` both reference it
        with ondelete='restrict', so Odoo refused.

        Scope is every entry the settlement owns -- a legacy single move, a
        V8 month-split set, and the pre-Cut-Off opening-closing move -- and
        nothing else. What it deliberately does NOT touch: the settlement's
        own lines, their transaction dates, their classifications, or any
        imported evidence. Only the generated accounting is removed, so a
        regenerated entry is built from exactly the same source as before
        plus whatever was corrected.
        """
        self.ensure_one()
        # Two authorizations, both server-side so neither can be bypassed by
        # calling the method directly: Amazon manager, because this is an
        # Amazon operation, AND accounting rights, because the thing being
        # deleted is a journal entry. Checking only the first would let an
        # Amazon manager delete accounting records they may not even read.
        self.instance_id._check_amazon_manager_access()
        if not (
            self.env.su
            or self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        ):
            raise AccessError(_(
                'Deleting an accounting entry also requires accounting rights.'
            ))
        # Lock this settlement row for the transaction so a concurrent reset
        # or journal generation cannot interleave with this one. A lock, not
        # a mutation -- the deletion itself goes through the ORM below.
        self.env.cr.execute(
            'SELECT id FROM amazon_settlement_report WHERE id = %s FOR UPDATE NOWAIT',
            (self.id,),
        )
        self.invalidate_recordset()

        reasons = self.sudo()._reset_blocking_reasons()
        if reasons:
            raise UserError(
                _('This accounting entry cannot be reset:\n\n- %s') % '\n- '.join(reasons)
            )

        moves = self.sudo()._all_moves()
        # Verified settlement-owned and draft by _reset_blocking_reasons above;
        # recorded before deletion so the audit note can name them afterwards.
        names = ', '.join(moves.mapped(lambda move: move.name or _('(unnamed)')))
        count = len(moves)

        # Clear the references that restrict the delete, through the ORM.
        # clearing_move_line_id also feeds allocation.settlement_clearing_move_line_id
        # as a stored related field, so clearing it here keeps that in step too.
        self.sudo().write({'clearing_move_line_id': False, 'account_move_id': False})
        self.env.flush_all()
        moves.sudo().unlink()
        self.invalidate_recordset()

        body = _(
            'Accounting reset by %(user)s: %(count)s draft entry/entries deleted '
            '(%(names)s). Settlement lines, transaction dates and classifications '
            'were left unchanged, so the entry can be regenerated.',
            user=self.env.user.display_name, count=count, names=names,
        )
        if hasattr(self, 'message_post'):
            self.sudo().message_post(body=body)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Accounting Entry Reset'),
                'message': _('%(count)s draft entry/entries deleted. The settlement '
                             'can be regenerated.', count=count),
                'type': 'success',
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

    def action_view_accounting_entry(self):
        self.ensure_one()
        if not self.account_move_id:
            raise UserError(_('No accounting entry has been created for this settlement.'))
        moves = self._all_moves()
        if len(moves) > 1:
            return {
                'type': 'ir.actions.act_window',
                'name': _('Amazon Settlement Accounting Entries'),
                'res_model': 'account.move',
                'view_mode': 'list,form',
                'domain': [('id', 'in', moves.ids)],
            }
        return {
            'type': 'ir.actions.act_window',
            'name': _('Amazon Settlement Accounting Entry'),
            'res_model': 'account.move',
            'view_mode': 'form',
            'res_id': self.account_move_id.id,
        }

    @api.model
    def _check_accounting_creation_access(self):
        if self.env.su:
            return
        is_accountant = (
            self.env.user.has_group('account.group_account_user')
            or self.env.user.has_group('account.group_account_manager')
        )
        is_amazon_manager = self.env.user.has_group(
            'sdlc_amazon_connector.group_amazon_manager'
        )
        if not (is_accountant and is_amazon_manager):
            raise AccessError(_(
                'Only an Accounting user who is also an Amazon Manager can create '
                'settlement entries.'
            ))

    def action_reclassify_lines(self):
        """Re-run the line classifier against each line's original raw
        Amazon fields -- for a settlement imported before a classification
        fix/upgrade, so it benefits without a re-import. Blocked once any
        accounting entry exists: an entry's journal lines were built from
        the categories as they stood at creation time, and silently
        reclassifying the source lines afterwards would desynchronize them
        from the posted (or draft) entry with no re-reconciliation path.
        """
        line_model = self.env['amazon.settlement.report.line']
        changed = 0
        for settlement in self:
            if settlement._all_moves():
                raise UserError(_(
                    'Settlement %s already has an accounting entry; reclassification is '
                    'blocked to avoid desynchronizing it from the lines it was created from.',
                    settlement.settlement_id,
                ))
            for line in settlement.line_ids:
                # A line created without its raw Amazon fields (manual or
                # synthetic) cannot be re-derived: keep what it already has
                # rather than downgrading it to unknown.
                if not (line.amazon_transaction_type_raw and line.amazon_amount_type_raw):
                    continue
                category, fee_category = line_model._classify(
                    line.amazon_transaction_type_raw, line.amazon_amount_type_raw,
                    line.amount_description, line.promotion_id, line.amount,
                )
                is_fee_tax = line_model._is_fee_tax_description(line.amount_description)
                if (category, fee_category or False, is_fee_tax) != (
                    line.normalized_category, line.fee_category or False, line.is_fee_tax,
                ):
                    line.write({
                        'normalized_category': category, 'fee_category': fee_category,
                        'is_fee_tax': is_fee_tax,
                    })
                    changed += 1
        return changed

    def _account_for_line(self, line):
        """Return the account for a settlement line (fee_category aware)."""
        self.ensure_one()
        instance = self.instance_id
        if (
            line.is_fee_tax
            and line.normalized_category in ('amazon_fee', 'fba_fee')
            and instance.settlement_fees_include_tax
            and instance.amazon_pending_input_tax_account_id
        ):
            # AMAZON-V8 §3: Amazon's own explicit "Tax on fee" amount is input
            # VAT, not more fee expense, so it takes precedence over the
            # fee_category routing below and lands on the same Pending Input
            # VAT account that fee VAT split out of an inclusive amount uses.
            #
            # Gated on the instance having actually turned fee VAT accounting
            # on AND configured the account, deliberately. An instance that
            # has done neither has not opted into input-VAT accounting at
            # all, and for it the pre-V8 behaviour -- the tax riding along
            # with its fee -- is both what it already does and what it means
            # to do. Routing unconditionally would have changed posting for
            # every installation, which AMAZON-V8 §9 forbids. The account
            # test is redundant today -- a constraint already requires it
            # whenever the flag is on -- but is kept so this never resolves
            # an empty account if that constraint is ever relaxed.
            return instance.amazon_pending_input_tax_account_id
        if (
            line.fee_category == 'advertising'
            and instance.amazon_advertising_policy == 'vendor_bill_clearing'
        ):
            # AMAZON-V8 §4: the advertising vendor bill already recognised
            # this spend as expense and already recognised its VAT, so the
            # settlement deduction is the PAYMENT of that bill, not a second
            # expense. It therefore debits the vendor's payable account and
            # clears against the bill, rather than hitting the advertising
            # expense account again. Advertising is already excluded from
            # inclusive fee-VAT splitting, so no VAT is duplicated either.
            return self._advertising_payable_account()
        if line.normalized_category in ('amazon_fee', 'fba_fee') and line.fee_category:
            specific = FEE_ACCOUNT_FIELD_BY_FEE_CATEGORY.get(line.fee_category)
            if specific and instance[specific]:
                return instance[specific]
        return instance[ACCOUNT_FIELD_BY_CATEGORY.get(
            line.normalized_category, 'amazon_suspense_account_id'
        )]

    def _invoice_receivable_target(self, line):
        """Return (account, partner, error) for already-booked invoice value."""
        self.ensure_one()
        if (
            self.instance_id.settlement_accounting_strategy != 'invoice_aware'
            or line.normalized_category not in INVOICE_FINANCIAL_CATEGORIES
        ):
            return self.env['account.account'], self.env['res.partner'], False

        if not line.amazon_order_id or line.order_link_state != 'linked':
            return self.env['account.account'], self.env['res.partner'], _(
                'Invoice-aware settlement line %(line)s requires one safely linked Amazon order.',
                line=line.display_name,
            )

        documents = self._linked_customer_documents(line)
        refund_transaction = (
            line.normalized_category == 'refund'
            or 'refund' in (line.amazon_transaction_type_raw or '').lower()
        )
        expected_type = 'out_refund' if refund_transaction else 'out_invoice'
        relevant = documents.filtered(lambda move: move.move_type == expected_type)
        if relevant.filtered(lambda move: move.state == 'draft'):
            return self.env['account.account'], self.env['res.partner'], _(
                'Settlement line %(line)s has a draft customer document. Review it before accounting.',
                line=line.display_name,
            )
        posted = relevant.filtered(lambda move: move.state == 'posted')
        if not posted:
            return self.env['account.account'], self.env['res.partner'], _(
                'Invoice-aware settlement line %(line)s requires one posted customer document.',
                line=line.display_name,
            )
        if len(posted) != 1:
            return self.env['account.account'], self.env['res.partner'], _(
                'Invoice-aware settlement line %(line)s has ambiguous posted customer documents.',
                line=line.display_name,
            )
        receivable_lines = posted.line_ids.filtered(
            lambda move_line: move_line.account_id.account_type == 'asset_receivable'
        )
        accounts = receivable_lines.account_id
        partners = receivable_lines.partner_id
        if len(accounts) != 1 or len(partners) > 1:
            return self.env['account.account'], self.env['res.partner'], _(
                'Settlement line %(line)s has ambiguous posted invoice receivable data.',
                line=line.display_name,
            )
        if not accounts:
            return self.env['account.account'], self.env['res.partner'], _(
                'Settlement line %(line)s links a posted customer document without a receivable line.',
                line=line.display_name,
            )
        return accounts, partners[:1], False

    def _linked_customer_documents(self, line):
        """Return customer documents explicitly linked to settlement evidence."""
        self.ensure_one()
        documents = self.env['account.move']
        if line.amazon_order_record_id.invoice_id:
            documents |= line.amazon_order_record_id.invoice_id
        if line.sale_order_id:
            documents |= line.sale_order_id.invoice_ids
        if line.return_line_id.credit_note_id:
            documents |= line.return_line_id.credit_note_id
        return documents.exists().filtered(lambda move: move.state != 'cancel')

    def _accounting_validation_errors(self):
        self.ensure_one()
        errors = []
        instance = self.instance_id
        company = self.company_id
        lines = self.line_ids.filtered('active')
        if self.state != 'reconciled' or self.reconciliation_state != 'matched':
            errors.append(_('The settlement must be complete and payout-matched.'))
        if self.parsing_error_count or self.currency_mismatch or not self.currency_id:
            errors.append(_('The settlement contains import or currency errors.'))
        if not lines:
            errors.append(_('The settlement has no active financial lines.'))
        if not self.deposit_date and not self.settlement_end_date:
            errors.append(_('The settlement has no deposit date or settlement end date.'))
        if not instance.settlement_accounting_cutoff_date:
            errors.append(_('Settlement Accounting Cut-Off is not configured.'))
        elif instance.settlement_use_transaction_date:
            if self.currency_id != company.currency_id:
                errors.append(_(
                    'Accounting by transaction date supports company-currency settlements only.'
                ))
            elif lines and not (lines - self._pre_cutoff_lines()):
                errors.append(_(
                    'Every line of this settlement is dated before the accounting cut-off '
                    '%(cutoff)s; its money is already in the opening balance and there is '
                    'nothing left to book as a current-period entry.',
                    cutoff=instance.settlement_accounting_cutoff_date,
                ))
        elif self.deposit_date and self.deposit_date.date() < instance.settlement_accounting_cutoff_date:
            errors.append(_(
                'Settlement deposit date %(date)s is before the configured accounting cut-off %(cutoff)s.',
                date=self.deposit_date.date(), cutoff=instance.settlement_accounting_cutoff_date,
            ))

        journal = instance.settlement_journal_id
        if not journal:
            errors.append(_('Settlement Journal is not configured.'))
        elif journal.company_id != company or journal.type != 'general':
            errors.append(_('Settlement Journal must be a general journal of the instance company.'))

        clearing = instance.amazon_clearing_account_id
        if not clearing:
            errors.append(_('Amazon Clearing Account is not configured.'))
        elif company not in clearing.company_ids:
            errors.append(_('Amazon Clearing Account does not belong to the instance company.'))
        elif clearing.account_type == 'asset_cash':
            errors.append(_('Amazon Clearing Account cannot be a bank or cash account.'))

        if instance.settlement_use_transaction_date:
            undated = lines.filtered(lambda l: l._needs_transaction_date() and not l.transaction_date)
            if undated:
                errors.append(_(
                    '%(count)s order/refund line(s) have no verified transaction date (e.g. order '
                    '%(order)s). Upload the Date Range report that covers this settlement before '
                    'creating the accounting entry -- this never falls back to the Posted/release date.',
                    count=len(undated), order=undated[:1].amazon_order_id or undated[:1].order_id_ref,
                ))

        if instance.amazon_advertising_policy == 'vendor_bill_clearing' and any(
            line.fee_category == 'advertising' for line in lines
        ):
            if not instance.amazon_advertising_partner_id:
                errors.append(_(
                    'Advertising uses Vendor Bill Clearing, which books the deduction '
                    'against the advertising vendor\'s payable; configure the '
                    'Advertising Vendor first.'
                ))
            elif not self._advertising_payable_account():
                errors.append(_(
                    'Advertising vendor %(partner)s has no payable account in this '
                    'company, so the advertising deduction has no payable to clear.',
                    partner=instance.amazon_advertising_partner_id.display_name,
                ))

        pending_reviews = self.env['amazon.transaction.date.review'].sudo().search_count([
            ('settlement_id', '=', self.id), ('state', '=', 'pending'),
        ])
        if pending_reviews:
            # AMAZON-V9 Sec 1. An event whose transaction date could not be
            # established is exactly an amount whose accounting month is
            # unknown. Generating the entry anyway would silently commit
            # whichever month the unresolved line happens to carry.
            errors.append(_(
                '%(count)s Amazon event(s) still have an unresolved transaction '
                'date. Resolve them under Transaction Date Review before creating '
                'the accounting entry.', count=pending_reviews,
            ))

        pre_lines = self._pre_cutoff_lines()
        if (instance.settlement_split_by_month or pre_lines) and (self.deposit_date or self.settlement_end_date):
            default_day = (self.deposit_date or self.settlement_end_date).date()
            # AMAZON-V8 §5: under the approved monthly-Clearing policy each
            # month's entry balances against its own Amazon Clearing line, so
            # no carry between months exists and the Month Carry Account is
            # only still needed to close a pre-Cut-Off opening-balance
            # portion. Under the pre-V8 policy it is still required for any
            # multi-month settlement, since there the earlier months balance
            # against it.
            needs_carry = bool(pre_lines) or (
                not self._monthly_clearing_applies()
                and len(self._accounting_month_groups(default_day)) > 1
            )
            if needs_carry and not instance.amazon_month_carry_account_id:
                errors.append(_(
                    'This settlement spans more than one calendar month, or has a pre-Cut-Off '
                    'opening-balance portion to close; configure the Month Carry Account first.'
                ))
            if pre_lines and self.currency_id != self.company_id.currency_id:
                # The opening-balance carry is derived from a company-currency
                # figure, so its foreign-currency counterpart cannot be stated
                # correctly here. Refusing is the only safe answer: silently
                # posting a wrong amount_currency would misstate the opening
                # balance in the settlement currency while still appearing to
                # balance in company currency.
                errors.append(_(
                    'This settlement is in %(settlement)s while the company books in '
                    '%(company)s, and it has a pre-Cut-Off opening-balance portion. That '
                    'combination is not supported: the opening-balance amount cannot be '
                    'stated reliably in %(settlement)s. Book this settlement in the '
                    'company currency, or move the Cut-Off so no transaction precedes it.',
                    settlement=self.currency_id.name,
                    company=self.company_id.currency_id.name,
                ))

        for line in lines:
            if line.currency_id != self.currency_id or line.currency_code != self.currency_code:
                errors.append(_(
                    'Settlement line %(line)s has a currency inconsistent with the settlement.',
                    line=line.display_name,
                ))
                continue
            if line.normalized_category == 'unknown':
                errors.append(_(
                    'Unknown Amazon category on %(description)s; configure/classify it before accounting.',
                    description=line.amount_description or line.display_name,
                ))
                continue
            if (
                instance.settlement_accounting_strategy == 'invoice_aware'
                and line.normalized_category in INVOICE_FINANCIAL_CATEGORIES
                and (not line.amazon_order_id or line.order_link_state != 'linked')
            ):
                errors.append(_(
                    '%(category)s line is not safely linked to an Amazon order; invoice double-booking cannot be excluded.',
                    category=line.normalized_category.title(),
                ))
                continue
            if (
                instance.settlement_accounting_strategy == 'settlement_based'
                and line.normalized_category in INVOICE_FINANCIAL_CATEGORIES
            ):
                posted_documents = self._linked_customer_documents(line).filtered(
                    lambda move: move.state == 'posted'
                )
                if posted_documents:
                    errors.append(_(
                        '%(category)s line is linked to posted customer accounting. '
                        'Settlement-based accounting cannot recognize it again; use a controlled '
                        'invoice-aware cut-over instead.',
                        category=line.normalized_category.title(),
                    ))
                    continue
            invoice_account, _partner, invoice_error = self._invoice_receivable_target(line)
            if invoice_error:
                errors.append(invoice_error)
                continue
            account = invoice_account or self._account_for_line(line)
            if not account:
                errors.append(_(
                    'No account mapping is configured for category %(category)s.',
                    category=line.normalized_category,
                ))
            elif company not in account.company_ids:
                errors.append(_(
                    'Mapped account %(account)s is outside the instance company.',
                    account=account.display_name,
                ))
            elif account.account_type == 'asset_cash':
                errors.append(_(
                    'Mapped account %(account)s is a bank/cash account; settlement posting only uses Amazon Clearing.',
                    account=account.display_name,
                ))
            if (
                line.reimbursement_id
                and line.reimbursement_id.financial_state == 'posted_later'
            ):
                errors.append(_(
                    'Reimbursement %(reimbursement)s is already marked as financially posted.',
                    reimbursement=line.reimbursement_id.reimbursement_id,
                ))
            if line.reimbursement_id:
                prior_financial_line = self.env['amazon.settlement.report.line'].sudo().search([
                    ('reimbursement_id', '=', line.reimbursement_id.id),
                    ('report_id', '!=', self.id),
                    ('report_id.account_move_id', '!=', False),
                ], limit=1)
                if prior_financial_line:
                    errors.append(_(
                        'Reimbursement %(reimbursement)s is already owned by settlement %(settlement)s.',
                        reimbursement=line.reimbursement_id.reimbursement_id,
                        settlement=prior_financial_line.report_id.settlement_id,
                    ))
        return list(dict.fromkeys(errors))

    def _accounting_move_line_values(self, line, move_date):
        self.ensure_one()
        instance = self.instance_id
        company_currency = self.company_id.currency_id
        invoice_account, partner, invoice_error = self._invoice_receivable_target(line)
        if invoice_error:
            raise UserError(invoice_error)
        account = invoice_account or self._account_for_line(line)
        if line.fee_category == 'advertising' and instance.amazon_advertising_partner_id:
            partner = instance.amazon_advertising_partner_id
        # Amazon positive values are credits to the financial component and a
        # debit to clearing; negative values reverse that direction.
        balance = self.currency_id._convert(
            -line.amount, company_currency, self.company_id, move_date,
        )
        values = {
            'name': _('Amazon Settlement %(settlement)s | %(category)s | %(description)s',
                      settlement=self.settlement_id,
                      category=line.normalized_category.replace('_', ' ').title(),
                      description=line.amount_description or line.transaction_type or line.line_key[:12]),
            'account_id': account.id,
            'partner_id': partner.id or False,
            'debit': max(balance, 0.0),
            'credit': max(-balance, 0.0),
        }
        if self.currency_id != company_currency:
            values.update({
                'currency_id': self.currency_id.id,
                'amount_currency': -line.amount,
            })
        return values

    def _optional_vat_applies(self, line):
        """Whether an optional, instance-configured VAT policy covers `line`.

        AMAZON-V9 Sec 8. Two amounts are tax-free under the approved temporary
        policy and may each be switched to VAT-inclusive independently:

        * Customer-collected COD -- what the customer handed the courier.
          Kept strictly apart from the merchant CODFee Amazon charges, which
          is a different amount with its own already-approved treatment and
          its own fee_category; nothing here can reach it.
        * Seller Rewards -- recognised from the Amazon transaction type
          rather than the coarse 'other_credit' category, so enabling the
          policy cannot sweep in unrelated other-credit amounts.

        Both default off, so an instance that has not opted in posts exactly
        as it does today.
        """
        self.ensure_one()
        instance = self.instance_id
        if instance.settlement_tax_rate <= 0.0:
            return False
        if (
            instance.settlement_cod_collected_vat
            and line.normalized_category == 'cod_refund'
        ):
            return True
        if instance.settlement_seller_rewards_vat and 'seller reward' in (
            line.amazon_transaction_type_raw or line.transaction_type or ''
        ).strip().lower():
            return True
        return False

    def _tax_inclusive_applies(self, line):
        """Whether `line` should be split into net revenue + VAT.

        Returns (applies, ambiguous) -- ambiguous is True whenever the line
        would otherwise qualify (right category, VAT enabled) but a
        conflicting explicit tax row suppressed the split. This never flips
        a line the OTHER way: the error mode here is always "stayed gross
        when it might not have needed to", never "split when it shouldn't
        have" -- PROD-010 made this count visible (via action_create_
        accounting_entry's chatter note) rather than only silently safe.

        Explicit-tax detection is scoped to the same Amazon order when the
        line carries an order reference (amazon_order_id or order_id_ref) --
        a settlement genuinely mixing orders with and without their own tax
        row must not have the presence of one order's tax row silently
        suppress the VAT split for every other, unrelated order. Lines with
        no order reference at all (e.g. a standalone ServiceFee/other-
        transaction line not tied to any order) fall back to the original,
        more conservative settlement-wide check, since there is no narrower
        scope available to test against -- and that fallback is itself
        counted as ambiguous, since it cannot distinguish a genuinely
        unrelated order's tax row from one that actually applies.
        """
        self.ensure_one()
        instance = self.instance_id
        covered = (
            instance.settlement_prices_include_tax
            and instance.settlement_tax_rate > 0.0
            and instance.settlement_accounting_strategy == 'settlement_based'
            and line.normalized_category in TAX_INCLUSIVE_CATEGORIES
        ) or (
            instance.settlement_accounting_strategy == 'settlement_based'
            and self._optional_vat_applies(line)
        )
        if not covered:
            return False, False
        order_key = line.amazon_order_id or line.order_id_ref
        if order_key:
            conflicting = self.line_ids.filtered(
                lambda l: l.active and l.normalized_category == 'tax'
                and (l.amazon_order_id or l.order_id_ref) == order_key)
        else:
            conflicting = self.line_ids.filtered(
                lambda l: l.active and l.normalized_category == 'tax')
        return not conflicting, bool(conflicting)

    def _fee_vat_applies(self, line):
        """Whether a fee `line`'s reported amount should be split into net
        expense + pending input VAT.

        Deliberately independent of _tax_inclusive_applies()'s per-order
        ambiguity scoping: there is no comparable ambiguity here to detect.
        The one real double-extraction risk is a line whose OWN Amazon
        description already says "Tax on fee" (is_fee_tax) -- that figure is
        Amazon's own explicit VAT amount already, not a VAT-inclusive gross
        to split again, so such a line is excluded unconditionally,
        regardless of its fee_category.
        """
        self.ensure_one()
        instance = self.instance_id
        return bool(
            instance.settlement_fees_include_tax
            and instance.settlement_tax_rate > 0.0
            and instance.settlement_accounting_strategy == 'settlement_based'
            and line.normalized_category in ('amazon_fee', 'fba_fee')
            and line.fee_category in FEE_VAT_INCLUSIVE_CATEGORIES
            and not line.is_fee_tax
        )

    def _line_tax_treatment(self, line):
        """How `line` is taxed, as (treatment, tax_account, ambiguous).

        treatment is 'gross' for an amount posted as reported, 'fee_vat' for
        a VAT-inclusive fee whose VAT belongs in Pending Input VAT, or
        'sales_vat' for a VAT-inclusive sale/refund/shipping/promotion
        amount whose VAT belongs in the Amazon Tax Account.

        Separating the decision from the arithmetic is what lets VAT be
        computed on a whole group's gross (AMAZON-V8 §6) rather than line by
        line: lines can be bucketed by treatment first, and the rounding
        applied once per bucket afterwards.
        """
        self.ensure_one()
        instance = self.instance_id
        if self._fee_vat_applies(line):
            tax_account = instance.amazon_pending_input_tax_account_id
            if not tax_account:
                raise UserError(_(
                    'Pending Input VAT Account is required when Amazon fees include VAT.'
                ))
            return 'fee_vat', tax_account, False
        applies, ambiguous = self._tax_inclusive_applies(line)
        if not applies:
            return 'gross', self.env['account.account'], ambiguous
        tax_account = instance.amazon_tax_account_id
        if not tax_account:
            raise UserError(_(
                'Amazon Tax Account is required when Amazon prices include VAT.'
            ))
        return 'sales_vat', tax_account, ambiguous

    def _group_tax(self, gross):
        """VAT contained in `gross`, by the accountant-approved calculation.

        Tax = ROUND(Gross x rate / (100 + rate)) and Net = Gross - Tax, with
        the rounding applied once to the group's gross total rather than to
        each line (AMAZON-V8 §6). Deriving Net by subtraction is what keeps
        Net + Tax exactly equal to Gross, so a group can never introduce a
        rounding residual that would unbalance the entry or need an
        artificial rounding expense.

        Works unchanged for a negative gross -- a group of refunds yields a
        negative tax of the same magnitude -- because the currency's own
        rounding is symmetric about zero, so signs are preserved rather than
        special-cased.
        """
        self.ensure_one()
        rate = self.instance_id.settlement_tax_rate
        return self.company_id.currency_id.round(gross * rate / (100.0 + rate))

    def _group_move_line_values(self, group_lines, group_date):
        """Journal items for one accounting month, aggregated.

        Returns (values_list, ambiguous_count).

        AMAZON-V8 §6 and §8 are the same grouping seen from two sides, so
        they are done in one pass. Lines are collected into buckets of
        genuinely compatible accounting dimensions -- same account, partner,
        currency and tax treatment -- and each bucket becomes ONE journal
        item instead of one per settlement row. That is what takes an entry
        from thousands of items to a couple of dozen.

        Dimensions are never merged to chase a line count: the bucket key
        carries every dimension that changes an amount's accounting or tax
        meaning, so two amounts only ever combine when posting them together
        is indistinguishable from posting them apart. Tax treatment is part
        of that key, which is what keeps explicit-tax, tax-exempt and
        VAT-inclusive amounts in separate buckets.

        The settlement's own lines are untouched and remain the audit trail;
        each aggregated item names its category and how many rows it covers,
        and every entry still points back to this settlement.
        """
        self.ensure_one()
        instance = self.instance_id
        company_currency = self.company_id.currency_id
        buckets = {}
        order = []
        ambiguous_count = 0
        for line in group_lines:
            values = self._accounting_move_line_values(line, group_date)
            treatment, tax_account, ambiguous = self._line_tax_treatment(line)
            ambiguous_count += int(ambiguous)
            # An invoice-aware line is booked against ONE specific posted
            # customer document's receivable, and has to stay reconcilable
            # against that document. Two lines settling two different
            # invoices of the same partner share an account and a partner,
            # so an account-and-partner key would merge them into a single
            # journal item and destroy the per-invoice reconciliation the
            # invoice-aware strategy exists to provide. Such lines are
            # therefore keyed individually and never aggregated: correct
            # reconciliation outranks a lower line count.
            per_invoice = (
                instance.settlement_accounting_strategy == 'invoice_aware'
                and line.normalized_category in INVOICE_FINANCIAL_CATEGORIES
            )
            analytic = self._analytic_distribution_for(
                self.env['account.account'].browse(values['account_id']))
            # Analytic distribution joins the compatibility key: merging two
            # amounts that belong to different analytic accounts would destroy
            # exactly the split the distribution exists to record.
            key = (
                values['account_id'], values.get('partner_id') or False,
                values.get('currency_id') or False, treatment, tax_account.id,
                line.id if per_invoice else False,
                repr(analytic) if analytic else False,
            )
            if key not in buckets:
                buckets[key] = {
                    'balance': 0.0, 'amount_currency': 0.0, 'count': 0,
                    'categories': set(), 'tax_account': tax_account,
                    'treatment': treatment, 'values': values,
                    'analytic': analytic,
                }
                order.append(key)
            bucket = buckets[key]
            bucket['balance'] += values['debit'] - values['credit']
            bucket['amount_currency'] += values.get('amount_currency', 0.0)
            bucket['count'] += 1
            bucket['categories'].add(line.normalized_category)

        values_list = []
        tax_totals = {}
        rate = self.instance_id.settlement_tax_rate
        grid_base, grid_tax = (
            instance._settlement_sales_tax_grid_tags()
            if instance.settlement_apply_tax_grids else ([], [])
        )
        for key in order:
            bucket = buckets[key]
            foreign = bool(bucket['values'].get('currency_id'))
            gross = company_currency.round(bucket['balance'])
            gross_currency = bucket['amount_currency']
            taxed = bucket['treatment'] != 'gross'
            tax = self._group_tax(gross) if taxed else 0.0
            net = gross - tax
            # The foreign-currency amount is split by the same formula and,
            # like the company-currency one, takes its net by subtraction so
            # the two parts always add back to the reported amount exactly.
            tax_currency = (
                self.currency_id.round(gross_currency * rate / (100.0 + rate))
                if taxed and foreign else 0.0
            )
            net_currency = gross_currency - tax_currency
            if not company_currency.is_zero(tax):
                totals = tax_totals.setdefault(bucket['tax_account'].id, {
                    'balance': 0.0, 'amount_currency': 0.0,
                    'account': bucket['tax_account'], 'foreign': foreign,
                    'currency_id': bucket['values'].get('currency_id'),
                    'partner_id': bucket['values'].get('partner_id') or False,
                })
                totals['balance'] += tax
                totals['amount_currency'] += tax_currency
                if totals['partner_id'] != (bucket['values'].get('partner_id') or False):
                    # Buckets with different partners contribute to the same
                    # VAT account: no single partner describes the combined
                    # line, so it carries none rather than an arbitrary one.
                    totals['partner_id'] = False
            item = dict(
                bucket['values'],
                name=self._aggregated_line_name(bucket),
                debit=max(net, 0.0), credit=max(-net, 0.0),
            )
            if bucket['analytic']:
                item['analytic_distribution'] = bucket['analytic']
            if taxed and bucket['treatment'] == 'sales_vat' and grid_base:
                item['tax_tag_ids'] = [Command.set(grid_base)]
            if foreign:
                item['amount_currency'] = net_currency
            if company_currency.is_zero(net) and (not foreign or self.currency_id.is_zero(net_currency)):
                # A bucket that nets to nothing in every currency it carries
                # has no accounting effect; emitting a 0/0 item would only
                # add noise to the entry.
                continue
            values_list.append(item)

        for totals in tax_totals.values():
            balance = company_currency.round(totals['balance'])
            if company_currency.is_zero(balance):
                continue
            tax_item = {
                'name': _('Amazon Settlement %(settlement)s | VAT %(account)s',
                          settlement=self.settlement_id,
                          account=totals['account'].display_name),
                'account_id': totals['account'].id,
                'partner_id': totals['partner_id'],
                'debit': max(balance, 0.0), 'credit': max(-balance, 0.0),
            }
            if totals['foreign']:
                tax_item.update({
                    'currency_id': totals['currency_id'],
                    'amount_currency': totals['amount_currency'],
                })
            if grid_tax and totals['account'] == instance.amazon_tax_account_id:
                tax_item['tax_tag_ids'] = [Command.set(grid_tax)]
            values_list.append(tax_item)
        return values_list, ambiguous_count

    def _aggregated_line_name(self, bucket):
        """Label for an aggregated journal item.

        Names the settlement and the categories rolled into the item, and how
        many settlement rows it covers, so the item can be traced back to its
        source without opening the settlement.

        A bucket that combined nothing keeps the original line's own label --
        aggregation should not cost descriptive detail where there was
        nothing to combine, which is also what keeps per-invoice lines under
        the invoice-aware strategy as readable as they were before V8.
        """
        self.ensure_one()
        if bucket['count'] == 1:
            return bucket['values']['name']
        categories = ', '.join(sorted(
            category.replace('_', ' ').title() for category in bucket['categories']
        ))
        return _(
            'Amazon Settlement %(settlement)s | %(categories)s | %(count)s line(s)',
            settlement=self.settlement_id, categories=categories, count=bucket['count'],
        )

    def _split_tax_inclusive_values(self, line, values):
        """Split one VAT-inclusive journal line into net amount + VAT lines.

        Handles both directions: sales-side (VAT to the Amazon Tax Account)
        and fee-side (VAT to the Pending Input VAT Account).

        Since AMAZON-V8 §6 the entry builder groups lines and applies the
        rounding once per group, so this single-line path is no longer what
        builds an entry. It is kept because a single line is simply a group
        of one, and it now shares _line_tax_treatment and _group_tax with
        the group path rather than repeating the arithmetic -- two
        independent VAT roundings in one module is exactly how the two
        would silently drift apart.
        """
        self.ensure_one()
        treatment, tax_account, ambiguous = self._line_tax_treatment(line)
        if treatment == 'gross':
            return [values], ambiguous
        company_currency = self.company_id.currency_id
        balance = values['debit'] - values['credit']
        tax = self._group_tax(balance)
        net = balance - tax
        if company_currency.is_zero(tax):
            return [values], False
        net_values = dict(values, debit=max(net, 0.0), credit=max(-net, 0.0))
        tax_values = dict(
            values,
            name=_('Amazon Settlement %(settlement)s | VAT included in %(description)s',
                   settlement=self.settlement_id,
                   description=line.amount_description or line.transaction_type or ''),
            account_id=tax_account.id,
            debit=max(tax, 0.0), credit=max(-tax, 0.0),
        )
        if 'amount_currency' in values:
            rate = self.instance_id.settlement_tax_rate
            tax_ac = self.currency_id.round(
                values['amount_currency'] * rate / (100.0 + rate))
            net_values['amount_currency'] = values['amount_currency'] - tax_ac
            tax_values['amount_currency'] = tax_ac
        return [net_values, tax_values], False

    def _advertising_payable_account(self):
        """The advertising vendor's payable account, or an empty recordset.

        Read from the vendor record itself rather than a separate setting, so
        the settlement deduction lands on exactly the account its vendor bill
        credited -- which is what lets the two reconcile with ordinary Odoo
        reconciliation. Returning empty when the vendor or its payable is
        missing lets the existing "no account mapping" validation block entry
        creation, rather than silently falling back to the expense account
        and double-counting the spend.
        """
        self.ensure_one()
        partner = self.instance_id.amazon_advertising_partner_id
        if not partner:
            return self.env['account.account']
        return partner.with_company(self.company_id).property_account_payable_id

    def _analytic_distribution_for(self, account):
        """Analytic distribution for one aggregated journal item, or False.

        AMAZON-V9 Sec 6. Applied only to amounts that describe how the channel
        performed -- its revenue and its costs. Deliberately NOT applied to:

        * Amazon Clearing, the advertising supplier payable, and any
          receivable or bank position: these are balance-sheet positions and
          how the money moves, not what it cost to earn.
        * Tax-only items: VAT is a liability to the authority, and carrying
          analytic distribution on it would double-count economics the net
          line already records.
        * Opening-balance and opening-closing amounts, whose periods predate
          this channel's analytic history (their accounts are excluded here,
          and those entries carry no revenue/expense item of their own).

        Returns False when the instance has no distribution configured, which
        is every existing instance -- so posting is unchanged until somebody
        deliberately sets one.
        """
        self.ensure_one()
        distribution = self.instance_id.amazon_analytic_distribution
        if not distribution or not account:
            return False
        instance = self.instance_id
        excluded = {
            instance.amazon_clearing_account_id.id,
            instance.amazon_tax_account_id.id,
            instance.amazon_pending_input_tax_account_id.id,
            instance.amazon_month_carry_account_id.id,
            self._advertising_payable_account().id,
        }
        excluded.discard(False)
        if account.id in excluded:
            return False
        if account.account_type in (
            'asset_receivable', 'liability_payable', 'asset_cash',
            'liability_credit_card', 'equity', 'equity_unaffected',
        ):
            return False
        return distribution

    def _clearing_line_values(self, balance, amount_currency, group_date=False):
        """One Amazon Clearing journal item for `balance`.

        `group_date` is set only for a per-month line under the approved
        monthly-Clearing policy, and only labels it -- the entry's own date
        is what decides the accounting period.
        """
        self.ensure_one()
        label = (
            _('Amazon Clearing %(month)s', month=group_date.strftime('%Y-%m'))
            if group_date else _('Amazon Clearing')
        )
        values = {
            'name': _('Amazon Settlement %(settlement)s | %(label)s',
                      settlement=self.settlement_id, label=label),
            'account_id': self.instance_id.amazon_clearing_account_id.id,
            'debit': max(balance, 0.0),
            'credit': max(-balance, 0.0),
        }
        if self.currency_id != self.company_id.currency_id:
            values.update({
                'currency_id': self.currency_id.id,
                'amount_currency': amount_currency,
            })
        return values

    def _monthly_clearing_applies(self):
        """True when this settlement follows the approved monthly-Clearing
        policy: every monthly entry carries its own Amazon Clearing line, so
        the Clearing account reflects the real accounting month of the
        underlying transactions (AMAZON-V8 §5).

        Gated on the two settings that together ARE that policy -- entries
        split by Cairo calendar month, and those months decided by the real
        Amazon transaction date rather than the settlement's payout date.
        An instance using only one of them has not adopted the policy, and
        keeps the previous behaviour where the latest month holds the single
        Clearing line and earlier months balance through the carry account.
        That is what keeps historical settlements, generated under the old
        policy, readable and reconcilable exactly as they were.
        """
        self.ensure_one()
        instance = self.instance_id
        return bool(
            instance.settlement_split_by_month and instance.settlement_use_transaction_date
        )

    def _accounting_month_groups(self, default_date):
        """Return [(entry_date, lines)], ordered by month.

        Without "Split Entries by Month" everything is one group dated like
        before (default_date, every active line). Otherwise lines are
        grouped by their Cairo-local calendar month -- a transaction at
        23:30 UTC on the last day of a month is already the 1st in Cairo --
        and each group is dated by its own last transaction, which is the
        correct VAT period for that group's lines.
        """
        self.ensure_one()
        lines = self.line_ids.filtered('active') - self._pre_cutoff_lines()
        if not self.instance_id.settlement_split_by_month:
            return [(default_date, lines)]
        tz = ZoneInfo(self.company_id.partner_id.tz or 'Africa/Cairo')
        buckets = defaultdict(list)
        for line in lines:
            stamp = line._accounting_stamp()
            local_day = (
                stamp.replace(tzinfo=timezone.utc).astimezone(tz).date() if stamp else default_date
            )
            buckets[(local_day.year, local_day.month)].append((local_day, line))
        groups = []
        for key in sorted(buckets):
            items = buckets[key]
            groups.append((
                max(day for day, _line in items),
                self.env['amazon.settlement.report.line'].concat(*[line for _day, line in items]),
            ))
        return groups

    def action_create_accounting_entry(self):
        self.ensure_one()
        self._check_accounting_creation_access()
        # Serialize creation for this settlement. Combined with the unique
        # account_move_id constraint this prevents double clicks and workers.
        self.flush_recordset(['account_move_id'])
        self.env.cr.execute(
            'SELECT account_move_id FROM amazon_settlement_report WHERE id = %s FOR UPDATE',
            [self.id],
        )
        existing_move_id = self.env.cr.fetchone()[0]
        if existing_move_id:
            self.invalidate_recordset(['account_move_id'])
            return self.action_view_accounting_entry()

        # AMAZON-V9.4: a settlement imported before a classification fix keeps
        # its stale categories until somebody presses Reclassify Lines, and
        # the entry then books e.g. a removal return fee on the commission
        # account. With no entry yet the lines are safe to re-derive from
        # their raw Amazon fields, so do it here rather than relying on a
        # button nobody knows to press.
        if not self._all_moves():
            self.action_reclassify_lines()

        errors = self._accounting_validation_errors()
        if errors:
            raise UserError(_('Accounting entry creation is blocked:\n- %s', '\n- '.join(errors)))

        move_date = (
            self.deposit_date.date() if self.deposit_date
            else self.settlement_end_date.date()
        )
        group_values = []
        ambiguous_tax_suppressions = 0
        for group_date, group_lines in self._accounting_month_groups(move_date):
            values_list, ambiguous = self._group_move_line_values(group_lines, group_date)
            ambiguous_tax_suppressions += ambiguous
            group_values.append((group_date, values_list))
        component_values = [values for _date, values_list in group_values for values in values_list]
        company_currency = self.company_id.currency_id
        component_balance = sum(
            values['debit'] - values['credit'] for values in component_values
        )
        # Money dated before the Cut-Off is treated as already inside the
        # company's opening balance on the Clearing account (an explicit,
        # reviewable prerequisite -- never assumed true on its own; see
        # _pre_cutoff_lines' own docstring). It is excluded from this
        # settlement's current-period Clearing movement and closed separately,
        # below, by its own entry against the Month Carry Account.
        pre_lines = self._pre_cutoff_lines()
        pre_balance = company_currency.round(sum(pre_lines.mapped('amount'))) if pre_lines else 0.0
        clearing_balance = -component_balance + pre_balance
        clearing_values = {
            'name': _('Amazon Settlement %(settlement)s | Amazon Clearing',
                      settlement=self.settlement_id),
            'account_id': self.instance_id.amazon_clearing_account_id.id,
            'debit': max(clearing_balance, 0.0),
            'credit': max(-clearing_balance, 0.0),
        }
        if self.currency_id != company_currency:
            clearing_values.update({
                'currency_id': self.currency_id.id,
                'amount_currency': self.reported_net_amount,
            })

        total_debit = sum(values['debit'] for values in component_values) + clearing_values['debit']
        total_credit = sum(values['credit'] for values in component_values) + clearing_values['credit']
        # The pre-Cut-Off portion of the Clearing line above is offset by the
        # separate opening-closing entry created further down, not by anything
        # in this total -- subtract it here so this balance check (and the
        # payout-match checks right after) still compare against exactly this
        # settlement's own current-period entry, unaffected by the opening-
        # balance treatment.
        total_debit -= max(pre_balance, 0.0)
        total_credit -= max(-pre_balance, 0.0)
        if company_currency.compare_amounts(total_debit, total_credit) != 0:
            raise UserError(_(
                'Settlement entry is not balanced. Debit: %(debit)s; Credit: %(credit)s.',
                debit=total_debit, credit=total_credit,
            ))
        amazon_total = sum(self.line_ids.filtered('active').mapped('amount'))
        if self.currency_id.compare_amounts(amazon_total, self.reported_net_amount) != 0:
            raise UserError(_(
                'Amazon Clearing does not match the payout. Reported: %(reported)s; computed: %(computed)s; difference: %(difference)s.',
                reported=self.reported_net_amount, computed=amazon_total,
                difference=self.reported_net_amount - amazon_total,
            ))
        clearing_currency_impact = (
            self.reported_net_amount
            if self.currency_id != company_currency else clearing_balance
        )
        if self.currency_id.compare_amounts(
            clearing_currency_impact, self.reported_net_amount
        ) != 0:
            raise UserError(_(
                'Amazon Clearing impact differs from the payout by %(difference)s %(currency)s.',
                difference=self.reported_net_amount - clearing_currency_impact,
                currency=self.currency_code,
            ))

        Move = self.env['account.move'].with_company(self.company_id)
        base_vals = {
            'move_type': 'entry',
            'journal_id': self.instance_id.settlement_journal_id.id,
            'company_id': self.company_id.id,
            'amazon_instance_id': self.instance_id.id,
            'amazon_settlement_id': self.id,
        }
        if len(group_values) <= 1 and not pre_balance:
            single_date = group_values[0][0] if group_values else move_date
            move = Move.create(dict(
                base_vals, date=single_date,
                ref=_('Amazon Settlement %s', self.settlement_id),
                line_ids=[
                    *(Command.create(values) for values in component_values),
                    Command.create(clearing_values),
                ],
            ))
            if move.state != 'draft':
                raise UserError(_('Settlement accounting entry was not created in draft.'))
        else:
            # Under the approved monthly-Clearing policy each month carries
            # its own Amazon Clearing line; see _monthly_clearing_applies and
            # the allocation inside the loop below. Otherwise:
            #
            # The latest month carries the single Amazon Clearing line (payout
            # evidence stays exactly one line across the whole settlement);
            # every earlier month balances on its own against the Month Carry
            # Account, which nets to exactly zero across all of this
            # settlement's monthly entries -- verified by the arithmetic
            # below, not merely asserted: each earlier month's carry line is
            # the negative of that month's own balance (so it alone zeroes
            # that entry), and the last month's carry line is the sum of
            # every earlier month's balance (offsetting what their negation
            # removed), so the carry account's total across all entries is
            # always exactly zero.
            carry_account = self.instance_id.amazon_month_carry_account_id
            carry_id = carry_account.id
            foreign = self.currency_id != company_currency
            balances = [
                sum(v['debit'] - v['credit'] for v in values_list) for _d, values_list in group_values
            ]
            currencies = [
                sum(v.get('amount_currency', 0.0) for v in values_list) for _d, values_list in group_values
            ]
            last = len(group_values) - 1
            if self._monthly_clearing_applies():
                # The monthly Clearing lines replace exactly one line, so
                # their total must come to exactly what that single line
                # would have been -- the pre-Cut-Off portion included, since
                # the opening entry subtracts that again afterwards just as
                # it always did. Checked rather than trusted: a silent
                # decomposition error here would under- or over-state the
                # Clearing account and break payout reconciliation by the
                # difference, which is precisely the defect this check was
                # added after finding.
                monthly_total = -sum(balances) + pre_balance
                if company_currency.compare_amounts(
                    monthly_total, clearing_balance,
                ) != 0:
                    raise UserError(_(
                        'Monthly Amazon Clearing allocation does not reconcile to the '
                        'settlement total. Allocated: %(allocated)s; expected: %(expected)s; '
                        'difference: %(difference)s.',
                        allocated=monthly_total,
                        expected=clearing_balance,
                        difference=monthly_total - clearing_balance,
                    ))

            def carry_line(label, balance, amount_currency):
                vals = {
                    'name': _('Amazon Settlement %(settlement)s | %(label)s',
                              settlement=self.settlement_id, label=label),
                    'account_id': carry_id,
                    'debit': max(balance, 0.0), 'credit': max(-balance, 0.0),
                }
                if foreign:
                    vals.update({'currency_id': self.currency_id.id, 'amount_currency': amount_currency})
                return Command.create(vals)

            moves = Move.browse()
            move = Move.browse()
            if pre_balance:
                # Money dated before the Cut-Off already sits in the company's
                # opening balance on Clearing: close exactly that amount here,
                # through the carry account, in its own entry dated one day
                # before the Cut-Off -- never on the settlement's own date, so
                # it is clearly a prior-period adjustment, not current-period
                # revenue/expense recognition.
                clearing_id = self.instance_id.amazon_clearing_account_id.id
                moves |= Move.create(dict(
                    base_vals,
                    amazon_opening_closing=True,
                    date=self.instance_id.settlement_accounting_cutoff_date - timedelta(days=1),
                    ref=_('Amazon Settlement %s (closes opening balance)', self.settlement_id),
                    line_ids=[
                        carry_line(_('Closes opening balance'), pre_balance, pre_balance),
                        Command.create({
                            'name': _('Amazon Settlement %(settlement)s | Opening Clearing',
                                      settlement=self.settlement_id),
                            'account_id': clearing_id,
                            'debit': max(-pre_balance, 0.0), 'credit': max(pre_balance, 0.0),
                        }),
                    ],
                ))
            monthly_clearing = self._monthly_clearing_applies()
            for index, (group_date, values_list) in enumerate(group_values):
                lines = [Command.create(values) for values in values_list]
                if monthly_clearing:
                    # AMAZON-V8 §5. Each month settles against its own Amazon
                    # Clearing line for exactly that month's own balance, so
                    # the Clearing account shows the month the money was
                    # actually earned instead of deferring everything to the
                    # month the settlement happened to close in.
                    #
                    # The earliest in-period month additionally carries the
                    # pre-Cut-Off portion, against the carry account, exactly
                    # as the single pre-V8 Clearing line did. That portion is
                    # already in the company opening balance and is removed
                    # again by the opening-balance entry, so without it here
                    # the settlement's total Clearing would come to less than
                    # the payout by precisely that amount. It goes to the
                    # earliest month because pre-Cut-Off money predates every
                    # in-period month; it nets to zero against the opening
                    # entry, so no month's own figure is distorted.
                    opening = pre_balance if index == 0 else 0.0
                    opening_currency = pre_balance if index == 0 else 0.0
                    lines.append(Command.create(self._clearing_line_values(
                        -balances[index] + opening,
                        -currencies[index] + opening_currency,
                        group_date,
                    )))
                    if opening:
                        lines.append(carry_line(
                            _('Opening Balance Carry'), -opening, -opening_currency))
                elif index == last:
                    lines.append(Command.create(clearing_values))
                    lines.append(carry_line(
                        _('Month Carry'), sum(balances[:last]) - pre_balance,
                        sum(currencies[:last]) - pre_balance))
                else:
                    lines.append(carry_line(
                        _('Month Carry'), -balances[index], -currencies[index]))
                created = Move.create(dict(
                    base_vals, date=group_date,
                    ref=_('Amazon Settlement %(settlement)s (%(month)s)',
                          settlement=self.settlement_id, month=group_date.strftime('%Y-%m')),
                    line_ids=lines,
                ))
                moves |= created
                if index == last:
                    move = created
            if any(created.state != 'draft' for created in moves):
                raise UserError(_('Settlement accounting entry was not created in draft.'))
        self.account_move_id = move
        if ambiguous_tax_suppressions:
            # PROD-010: this is never a wrong figure -- the suppressed lines
            # simply stayed at their gross amount, the same as before VAT
            # splitting existed -- but it must be visible, not silent, so a
            # genuinely mixed settlement gets a human look rather than an
            # unreviewed, possibly-too-conservative result.
            self.message_post(body=_(
                '%(count)s line(s) that otherwise qualified for the VAT-inclusive '
                'split were left at their gross amount because an explicit tax row '
                'exists for the same order (or, for a line with no order reference, '
                'anywhere in this settlement). Review whether this settlement '
                'genuinely mixes taxed and VAT-inclusive orders.',
                count=ambiguous_tax_suppressions,
            ))
        return self.action_view_accounting_entry()

    @api.constrains('account_move_id', 'company_id')
    def _check_account_move_company(self):
        for settlement in self:
            if (
                settlement.account_move_id
                and settlement.account_move_id.company_id != settlement.company_id
            ):
                raise ValidationError(_(
                    'The settlement accounting entry must belong to the settlement company.'
                ))

    def action_download_report(self):
        """Compatibility button: enqueue discovery/download; never block the UI."""
        self.ensure_one()
        self.env['amazon.phase7.job'].enqueue(self.instance_id, 'settlements')
        return self.instance_id._notify(
            _('Settlement Reports'), _('Settlement import was queued.'),
        )

    def action_process_report(self):
        """Relink and recalculate existing imported financial data only."""
        for settlement in self:
            settlement.line_ids._resolve_links()
            settlement._recompute_reconciliation()
        return True

    def action_reconcile(self):
        """Recalculate payout reconciliation without accounting side effects."""
        self.action_process_report()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'title': _('Settlement Reconciliation'),
                'message': _('The Amazon-reported payout was compared with signed financial lines.'),
                'type': 'success', 'sticky': False,
            },
        }

    def _recompute_reconciliation(self):
        for settlement in self:
            # Recompute now so a just-imported report is reconciled in the
            # same transaction, without depending on a later cache flush.
            settlement._compute_financial_totals()
            settlement._compute_reconciliation_difference()
            if (
                settlement.parsing_error_count or settlement.currency_mismatch
                or not settlement.currency_id or not settlement.line_ids.filtered('active')
            ):
                settlement.write({
                    'state': 'incomplete', 'reconciliation_state': 'incomplete',
                })
                continue
            matched = settlement.currency_id.compare_amounts(
                settlement.reported_net_amount,
                settlement.calculated_net_amount,
            ) == 0
            settlement.write({
                'state': 'reconciled' if matched else 'processed',
                'reconciliation_state': 'matched' if matched else 'mismatch',
            })
        return True

    @api.model
    def _normalize_row(self, row):
        normalized = {
            str(key or '').strip().lstrip('\ufeff').lower().replace('_', '-').replace(' ', '-'): (
                value.strip() if isinstance(value, str) else value
            )
            for key, value in (row or {}).items()
            if key and key != '_extra_fields'
        }
        if row.get('_extra_fields'):
            normalized['_extra_fields'] = row['_extra_fields']
        return normalized

    @api.model
    def _flat_file_rows(self, raw_text):
        text = (raw_text or '').lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
        if not text.strip():
            return []
        lines = text.split('\n')
        header_index = False
        required = {'settlement-id', 'amount-type', 'amount-description', 'amount'}
        for index, line in enumerate(lines):
            headers = {
                cell.strip().lstrip('\ufeff').lower().replace('_', '-').replace(' ', '-')
                for cell in line.split('\t')
            }
            if required.issubset(headers):
                header_index = index
                break
        if header_index is False:
            raise ValidationError(_(
                'Unsupported settlement schema: the V2 settlement headers were not found.'
            ))
        reader = csv.DictReader(
            io.StringIO('\n'.join(lines[header_index:])), delimiter='\t',
            quoting=csv.QUOTE_NONE, restkey='_extra_fields', restval='',
        )
        return [
            self._normalize_row(row)
            for row in reader
            if any(value not in (None, '') for value in row.values())
        ]

    @api.model
    def _number(self, value, field_label='amount', optional=False):
        if value in (None, ''):
            if optional:
                return 0.0
            raise ValidationError(_('Amazon omitted required %s.', field_label))
        if isinstance(value, (int, float, Decimal)):
            return float(value)
        text = str(value).strip().replace('\u00a0', '').replace(' ', '').replace("'", '')
        negative = text.startswith('(') and text.endswith(')')
        if negative:
            text = text[1:-1]
        if not re.fullmatch(r'[+-]?[0-9.,]+', text or ''):
            raise ValidationError(_('Amazon returned invalid %s: %s', field_label, value))
        comma = text.rfind(',')
        dot = text.rfind('.')
        if comma >= 0 and dot >= 0:
            decimal_separator = ',' if comma > dot else '.'
            thousands_separator = '.' if decimal_separator == ',' else ','
            text = text.replace(thousands_separator, '')
            text = text.replace(decimal_separator, '.')
        elif comma >= 0:
            parts = text.split(',')
            if len(parts[-1]) in (1, 2):
                text = ''.join(parts[:-1]) + '.' + parts[-1]
            else:
                text = ''.join(parts)
        elif dot >= 0:
            parts = text.split('.')
            if len(parts[-1]) in (1, 2):
                text = ''.join(parts[:-1]) + '.' + parts[-1]
            else:
                text = ''.join(parts)
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ValidationError(_('Amazon returned invalid %s: %s', field_label, value)) from exc
        return float(-result if negative else result)

    @api.model
    def _datetime(self, value):
        if not value:
            return False
        text = str(value).strip()
        match = SETTLEMENT_DMY_DATE_RE.match(text)
        if match:
            parts = match.groupdict()
            try:
                return datetime(
                    int(parts['year']), int(parts['month']), int(parts['day']),
                    int(parts['hour'] or 0), int(parts['minute'] or 0), int(parts['second'] or 0),
                )
            except ValueError as exc:
                raise ValidationError(_('Amazon returned an invalid settlement date: %s', value)) from exc
        try:
            result = date_parser.parse(text)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError(_('Amazon returned an invalid settlement date: %s', value)) from exc
        if result.tzinfo:
            result = result.astimezone(timezone.utc).replace(tzinfo=None)
        return result.replace(microsecond=0)

    @api.model
    def _required_datetime(self, value):
        if value in (None, ''):
            raise ValidationError(_('Amazon omitted a required settlement date.'))
        return self._datetime(value)

    @api.model
    def _currency(self, code):
        return self.env['res.currency'].with_context(active_test=False).search([
            ('name', '=', str(code or '').strip()),
        ], limit=1)

    @api.model
    def _metadata_datetime(self, value):
        return self._datetime(value) if value else False

    @api.model
    def import_flat_file(self, instance, raw_text, report_metadata):
        """Upsert V2 settlements and their signed financial lines.

        The report body, not the Reports API reportId, owns settlement-id and
        total-amount. Valid rows are retained when another row is malformed,
        while reconciliation is forced to INCOMPLETE.
        """
        rows = self._flat_file_rows(raw_text)
        if not rows:
            return {'settlements': self.browse(), 'processed': 0, 'failed': 0}

        carry = {}
        grouped = defaultdict(list)
        unassigned_errors = []
        for row_number, row in enumerate(rows, start=2):
            for field_name in SETTLEMENT_HEADER_FIELDS:
                if row.get(field_name) not in (None, ''):
                    carry[field_name] = row[field_name]
            merged = dict(row)
            for field_name in SETTLEMENT_HEADER_FIELDS:
                if merged.get(field_name) in (None, '') and carry.get(field_name) not in (None, ''):
                    merged[field_name] = carry[field_name]
            settlement_id = str(merged.get('settlement-id') or '').strip()
            if not settlement_id:
                unassigned_errors.append(_('Row %s has no settlement-id.', row_number))
                continue
            grouped[settlement_id].append((row_number, merged))

        if not grouped:
            raise ValidationError(_(
                'The settlement document contains data rows but no settlement-id.'
            ))

        imported = self.browse()
        total_processed = total_failed = total_issue_count = 0
        sync_token = '%s:%s' % (
            report_metadata.get('reportId') or 'report', fields.Datetime.now(),
        )
        for settlement_id, settlement_rows in grouped.items():
            first_row = settlement_rows[0][1]
            errors = list(unassigned_errors)
            currency_code = str(first_row.get('currency') or '').strip()
            currency = self._currency(currency_code)
            if not currency_code or not currency:
                errors.append(_('Unknown or missing settlement currency: %s', currency_code or _('empty')))

            def safely(parse_method, value, label, default):
                try:
                    return parse_method(value)
                except ValidationError as exc:
                    errors.append(_('%s: %s', label, str(exc)))
                    return default

            reported_total = safely(
                lambda value: self._number(value, 'total-amount'),
                first_row.get('total-amount'), 'total-amount', 0.0,
            )
            start_datetime = safely(
                self._required_datetime, first_row.get('settlement-start-date'),
                'settlement-start-date', False,
            )
            end_datetime = safely(
                self._required_datetime, first_row.get('settlement-end-date'),
                'settlement-end-date', False,
            )
            deposit_datetime = safely(
                self._required_datetime, first_row.get('deposit-date'), 'deposit-date', False,
            )

            settlement = self.search([
                ('instance_id', '=', instance.id), ('settlement_id', '=', settlement_id),
            ], limit=1)
            if not settlement and report_metadata.get('reportId'):
                legacy = self.search([
                    ('instance_id', '=', instance.id),
                    ('settlement_id', '=', report_metadata['reportId']),
                ], limit=2)
                settlement = legacy if len(legacy) == 1 else self.browse()

            marketplace_ids = report_metadata.get('marketplaceIds') or []
            marketplace_value = (
                ','.join(marketplace_ids)
                if isinstance(marketplace_ids, list) else str(marketplace_ids or '')
            )
            now = fields.Datetime.now()
            header_values = {
                'instance_id': instance.id,
                'settlement_id': settlement_id,
                'settlement_start_date': start_datetime,
                'settlement_end_date': end_datetime,
                'deposit_date': deposit_datetime,
                'start_date': start_datetime.date() if start_datetime else False,
                'end_date': end_datetime.date() if end_datetime else False,
                'currency_id': currency.id or False,
                'currency_code': currency_code,
                'reported_net_amount': reported_total,
                'report_id': report_metadata.get('reportId') or '',
                'report_document_id': report_metadata.get('reportDocumentId') or '',
                'report_type': report_metadata.get('reportType') or '',
                'processing_status': report_metadata.get('processingStatus') or '',
                'created_time': self._metadata_datetime(report_metadata.get('createdTime')),
                'processing_start_time': self._metadata_datetime(
                    report_metadata.get('processingStartTime')
                ),
                'processing_end_time': self._metadata_datetime(
                    report_metadata.get('processingEndTime')
                ),
                'marketplace_ids': marketplace_value,
                'last_synced_at': now,
                'raw_header_source': json.dumps(first_row, default=str, sort_keys=True)[:20000],
                'state': 'imported', 'reconciliation_state': 'pending',
            }
            if settlement:
                settlement.write(header_values)
            else:
                settlement = self.create({
                    **header_values, 'imported_at': now,
                })

            dimension_counts = defaultdict(int)
            seen_keys = set()
            control_row_count = 0
            for row_number, row in settlement_rows:
                # Amazon's V2 flat file repeats the settlement header (dates,
                # total-amount) on a leading summary row that carries no
                # transaction data at all. It is header data, not a financial
                # line. Note: amount-type 'TransactionTotalAmount' is NOT a
                # control/duplicate total in general — e.g. ServiceFee /
                # 'Cost of Advertising' rows use that amount-type for their
                # real (only) charge amount, so it must not be skipped.
                is_summary_row = (
                    row.get('amount') in (None, '')
                    and row.get('amount-type') in (None, '')
                    and row.get('amount-description') in (None, '')
                    and row.get('transaction-type') in (None, '')
                )
                if is_summary_row:
                    control_row_count += 1
                    continue
                try:
                    with self.env.cr.savepoint():
                        if row.get('_extra_fields'):
                            errors.append(_(
                                'Row %s has unexpected trailing columns.', row_number,
                            ))
                        amount = self._number(row.get('amount'), 'amount')
                        row_currency = str(row.get('currency') or currency_code).strip()
                        if row_currency != currency_code:
                            errors.append(_(
                                'Row currency %s differs from settlement currency %s.',
                                row_currency or _('empty'), currency_code or _('empty'),
                            ))
                        row_currency_record = self._currency(row_currency)
                        if not row_currency_record:
                            errors.append(_('Unknown row currency: %s', row_currency or _('empty')))
                        if row.get('total-amount') not in (None, ''):
                            row_total = self._number(row.get('total-amount'), 'total-amount')
                            if currency and currency.compare_amounts(row_total, reported_total) != 0:
                                errors.append(_(
                                    'Row %s reports a different settlement total: %s.',
                                    row_number, row.get('total-amount'),
                                ))
                        dimensions = [str(row.get(name) or '').strip() for name in SETTLEMENT_LINE_DIMENSIONS]
                        dimension_digest = hashlib.sha256(
                            '|'.join(dimensions).encode()
                        ).hexdigest()
                        occurrence = dimension_counts[dimension_digest]
                        dimension_counts[dimension_digest] += 1
                        line_key = hashlib.sha256(
                            ('%s|%s|%s|%s' % (
                                instance.id, settlement_id, dimension_digest, occurrence,
                            )).encode()
                        ).hexdigest()
                        settlement._upsert_line(
                            row, line_key, amount, row_currency_record, row_currency,
                            report_metadata, sync_token,
                        )
                        seen_keys.add(line_key)
                        total_processed += 1
                except Exception as exc:
                    total_failed += 1
                    errors.append(_('Row %s: %s', row_number, str(exc)[:1000]))
                    _logger.exception(
                        'Settlement row %s failed for %s', row_number, settlement_id,
                    )

            if not seen_keys:
                errors.append(_('No valid financial lines were imported.'))
            if not errors:
                settlement.line_ids.filtered(
                    lambda line: line.line_key not in seen_keys
                ).write({'active': False})
            settlement.write({
                'parsing_error_count': len(errors),
                'parsing_error_log': '\n'.join(errors)[-10000:] or False,
                'currency_mismatch': any('currency' in str(error).lower() for error in errors),
                'raw_row_count': len(settlement_rows),
                'control_row_count': control_row_count,
            })
            settlement._recompute_reconciliation()
            # AMAZON-V9 Sec 7: record reimbursement events as they arrive.
            # Idempotent, and financial-only -- it never moves stock.
            self.env['amazon.inventory.reimbursement']._record_for_settlement(
                settlement)
            imported |= settlement
            total_issue_count += len(errors)

        return {
            'settlements': imported,
            'processed': total_processed,
            'failed': total_failed + total_issue_count,
        }

    def _upsert_line(self, row, line_key, amount, currency, currency_code,
                     report_metadata, sync_token):
        self.ensure_one()
        # Include inactive stale lines so an Amazon refresh can reactivate the
        # same deterministic identity instead of violating uniqueness.
        line_model = self.env['amazon.settlement.report.line'].with_context(
            active_test=False,
        )
        line = line_model.search([
            ('report_id', '=', self.id), ('line_key', '=', line_key),
        ], limit=1)
        if not line:
            # Legacy fallback: only reuse a line written by an EARLIER import.
            # A line already written during this same import is a different
            # row of this report (e.g. two refund postings of one order
            # item), and reusing it would silently overwrite the first row,
            # losing it from the settlement.
            legacy = line_model.search([
                ('report_id', '=', self.id),
                ('last_seen_sync_token', '!=', sync_token),
                ('order_id_ref', '=', row.get('order-id') or ''),
                ('transaction_type', '=', row.get('transaction-type') or ''),
                ('amount_type', '=', row.get('amount-type') or ''),
                ('amount_description', '=', row.get('amount-description') or ''),
                ('order_item_id', '=', row.get('order-item-code') or ''),
            ], limit=2)
            line = legacy if len(legacy) == 1 else line_model.browse()
        quantity = self._number(
            row.get('quantity-purchased'), 'quantity-purchased', optional=True,
        )
        category, fee_category = line_model._classify(
            row.get('transaction-type'), row.get('amount-type'),
            row.get('amount-description'), row.get('promotion-id'), amount,
        )
        is_fee_tax = line_model._is_fee_tax_description(row.get('amount-description'))
        posted_date = self._datetime(row.get('posted-date'))
        posted_datetime = self._datetime(
            row.get('posted-date-time') or row.get('posted-date')
        )
        vals = {
            'report_id': self.id, 'line_key': line_key, 'active': True,
            'amazon_order_id': row.get('order-id') or '',
            'order_id_ref': row.get('order-id') or '',
            'merchant_order_id': row.get('merchant-order-id') or '',
            'adjustment_id': row.get('adjustment-id') or '',
            'shipment_id': row.get('shipment-id') or '',
            'marketplace_name': row.get('marketplace-name') or '',
            'transaction_type': row.get('transaction-type') or '',
            'amazon_transaction_type_raw': row.get('transaction-type') or '',
            'amount_type': row.get('amount-type') or '',
            'amazon_amount_type_raw': row.get('amount-type') or '',
            'amount_description': row.get('amount-description') or '',
            'amazon_amount_description_raw': row.get('amount-description') or '',
            'amount': amount,
            'currency_id': currency.id or False,
            'currency_code': currency_code,
            'fulfillment_id': row.get('fulfillment-id') or '',
            'posted_date': posted_date,
            'posted_date_time': posted_datetime,
            'order_item_id': row.get('order-item-code') or '',
            'merchant_order_item_id': row.get('merchant-order-item-id') or '',
            'merchant_adjustment_item_id': row.get('merchant-adjustment-item-id') or '',
            'sku': row.get('sku') or '',
            'quantity_purchased': quantity,
            'promotion_id': row.get('promotion-id') or '',
            'normalized_category': category,
            'fee_category': fee_category,
            'is_fee_tax': is_fee_tax,
            'source_report_id': report_metadata.get('reportId') or '',
            'source_document_id': report_metadata.get('reportDocumentId') or '',
            'last_seen_sync_token': sync_token,
            'raw_report_row': json.dumps(row, default=str, sort_keys=True)[:20000],
        }
        vals.update(line_model._order_and_product_values(self.instance_id, row))
        if line:
            line.write(vals)
        else:
            line = line_model.create(vals)
        line._resolve_links()
        return line


class AmazonSettlementReportLine(models.Model):
    _name = 'amazon.settlement.report.line'
    _description = 'Amazon Settlement Financial Line'
    _order = 'posted_date_time, id'
    _check_company_auto = True

    def _needs_transaction_date(self):
        """True for an Order/Refund line that carries an Amazon order reference --
        the only lines "Account by Amazon Transaction Date" ever re-dates. Fees,
        reimbursements, advertising, and every other category keep their existing
        Posted Date treatment regardless of this setting (per the approved V7
        rule -- the feature never silently reaches beyond Order/Refund)."""
        self.ensure_one()
        return bool(self.amazon_order_id or self.order_id_ref) and (
            (self.transaction_type or '').strip().lower() in ('order', 'refund')
        )

    def _accounting_stamp(self):
        """Datetime (UTC, naive) that decides this line's accounting month and
        its side of the Cut-Off.

        Only an Order/Refund line, and only when the instance has "Account by
        Amazon Transaction Date" enabled, ever uses transaction_date here --
        every other line (and every line when the feature is disabled) keeps
        using the settlement file's own Posted Date, exactly as before this
        feature existed.
        """
        self.ensure_one()
        if self.instance_id.settlement_use_transaction_date and self._needs_transaction_date():
            return self.transaction_date
        return self.posted_date_time or self.posted_date

    def write(self, vals):
        # transaction_date decides accounting month and Cut-Off side -- the same
        # class of risk as the opening-balance/settlement-accounting fields
        # elsewhere in this module. Only a genuine server-side .sudo() call (the
        # Upload Date Range Report wizard's own internal write) may set it; a
        # direct RPC write, even from an Amazon Manager, is refused. This can
        # never be bypassed by a context flag -- self.env.su is only ever true
        # via the standard, non-bypassable .sudo() pattern.
        if 'transaction_date' in vals and not self.env.su:
            raise AccessError(_(
                'Transaction Date can only be set by the Upload Date Range Report wizard, '
                'never written directly.'
            ))
        return super().write(vals)

    report_id = fields.Many2one(
        'amazon.settlement.report', required=True, ondelete='cascade',
        index=True, check_company=True,
    )
    instance_id = fields.Many2one(
        related='report_id.instance_id', store=True, readonly=True, index=True,
    )
    company_id = fields.Many2one(
        related='report_id.company_id', store=True, readonly=True, index=True,
    )
    line_key = fields.Char(readonly=True, copy=False, index=True)
    active = fields.Boolean(default=True, index=True)

    amazon_order_id = fields.Char('Amazon Order ID', index=True)
    order_id_ref = fields.Char('Settlement Order Reference', index=True)
    merchant_order_id = fields.Char(index=True)
    adjustment_id = fields.Char(index=True)
    shipment_id = fields.Char(index=True)
    marketplace_name = fields.Char(index=True)
    transaction_type = fields.Char(index=True)
    amazon_transaction_type_raw = fields.Char(readonly=True, index=True)
    amount_type = fields.Char(index=True)
    amazon_amount_type_raw = fields.Char(readonly=True, index=True)
    amount_description = fields.Char('Amount Description', index=True)
    amazon_amount_description_raw = fields.Char(readonly=True, index=True)
    amount = fields.Monetary(currency_field='currency_id')
    currency_id = fields.Many2one('res.currency', ondelete='restrict')
    currency_code = fields.Char(index=True)
    fulfillment_id = fields.Char(index=True)
    posted_date = fields.Datetime(index=True)
    posted_date_time = fields.Datetime(index=True)
    transaction_date = fields.Datetime(
        index=True, copy=False,
        help='Real transaction date (UTC) from an uploaded Amazon Date Range report -- the '
             'settlement file itself only carries the later release date. Set only through '
             'the Upload Date Range Report wizard (see write() below); never settable by a '
             'direct RPC write.',
    )
    order_item_id = fields.Char('Amazon Order Item Code', index=True)
    merchant_order_item_id = fields.Char(index=True)
    merchant_adjustment_item_id = fields.Char(index=True)
    sku = fields.Char(index=True)
    quantity_purchased = fields.Float()
    promotion_id = fields.Char(index=True)

    normalized_category = fields.Selection([
        ('sale', 'Sale'), ('amazon_fee', 'Amazon Fee'), ('fba_fee', 'FBA Fee'),
        ('refund', 'Refund'), ('promotion', 'Promotion'),
        ('reimbursement', 'Reimbursement'), ('adjustment', 'Adjustment'),
        ('tax', 'Tax'), ('shipping', 'Shipping'),
        ('other_credit', 'Other Credit'), ('other_debit', 'Other Debit'),
        ('cod_refund', 'COD Fee Refund'),
        ('unknown', 'Unknown'),
    ], default='unknown', required=True, index=True)
    fee_category = fields.Selection([
        ('referral_commission', 'Referral / Commission'),
        ('fba_fulfillment', 'FBA Fulfillment Fee'),
        ('storage', 'Storage Fee'),
        ('shipping_service', 'Shipping / Service Fee'),
        ('refund_administration', 'Refund Administration Fee'),
        ('advertising', 'Advertising (PPC)'),
        ('cod_fee', 'COD Fee'),
        ('shipping_chargeback', 'Shipping Chargeback'),
        ('removal', 'Removal Fee'),
        ('other_amazon_fee', 'Other Amazon Fee'),
    ], index=True)
    is_fee_tax = fields.Boolean(
        'Tax on Fee', index=True,
        help='This fee-category row\'s own Amazon description is "Tax on fee", '
             'so the amount is Amazon\'s explicit VAT figure rather than more '
             'fee expense. It does not change normalized_category or '
             'fee_category -- those stay exactly what the underlying fee would '
             'have been, so the fee remains traceable -- but it does decide '
             'where the line posts: such a line goes to the Pending Input VAT '
             'Account instead of the fee account its category would otherwise '
             'resolve to (AMAZON-V8). A line carrying this label is also never '
             'VAT-split again, since its amount is already the VAT.',
    )

    amazon_order_record_id = fields.Many2one(
        'amazon.sale.order', string='Amazon Order Record', ondelete='set null',
        index=True,
    )
    sale_order_id = fields.Many2one(
        'sale.order', string='Odoo Sale Order', ondelete='set null',
        index=True, check_company=True,
    )
    order_link_state = fields.Selection([
        ('not_applicable', 'No Order Reported'), ('linked', 'Order Linked'),
        ('order_not_found', 'Order Not Found'), ('ambiguous', 'Ambiguous Order'),
    ], default='not_applicable', required=True, index=True)
    amazon_product_id = fields.Many2one('amazon.product', ondelete='set null', index=True)
    odoo_product_id = fields.Many2one('product.product', ondelete='restrict', index=True)
    return_line_id = fields.Many2one(
        'amazon.return.report.line', string='Linked Financial Refund Return',
        ondelete='set null', index=True, check_company=True,
    )
    reimbursement_id = fields.Many2one(
        'amazon.fba.reimbursement', string='Linked FBA Reimbursement',
        ondelete='set null', index=True, check_company=True,
    )
    matching_note = fields.Text(readonly=True)

    # Upgrade-only accounting pointer. Settlement import never populates it.
    invoice_id = fields.Many2one('account.move', string='Legacy Invoice', readonly=True)
    source_report_id = fields.Char(readonly=True, index=True)
    source_document_id = fields.Char(readonly=True, index=True)
    last_seen_sync_token = fields.Char(readonly=True, index=True)
    raw_report_row = fields.Text(
        readonly=True, groups='sdlc_amazon_connector.group_amazon_technical_admin',
    )

    _line_unique = models.Constraint(
        'UNIQUE(report_id, line_key)',
        'This settlement financial line was already imported.',
    )

    @api.model
    def _classify(self, transaction_type, amount_type, description,
                  promotion_id, amount):
        transaction = str(transaction_type or '').strip().lower()
        amount_group = str(amount_type or '').strip().lower()
        detail = str(description or '').strip().lower()
        text = ' '.join((transaction, amount_group, detail))

        if 'reimburse' in text:
            return 'reimbursement', False
        if 'seller reward' in text:
            return ('other_credit' if amount >= 0 else 'other_debit'), False
        if promotion_id or 'promotion' in amount_group or 'promotion' in detail:
            return 'promotion', False
        if 'adjust' in transaction or 'adjust' in amount_group:
            return 'adjustment', False
        if 'advertis' in text:
            # E.g. transaction-type=ServiceFee, amount-type=TransactionTotalAmount,
            # amount-description='Cost of Advertising': the PPC spend IS the
            # charge amount here, not a duplicate order total, so it must be
            # imported and categorized, not skipped as a control row.
            return 'amazon_fee', 'advertising'
        # AMAZON-DEV-001: these three checks use an EXACT match on the
        # (whitespace-collapsed, lower-cased) description, never a substring
        # test -- 'cod' as a substring would also match unrelated real
        # descriptions (e.g. a SKU or free-text note that happens to contain
        # "cod"), which the exact-match avoids entirely. They must run before
        # both the generic fee_evidence block below (every one of these
        # descriptions also contains or co-occurs with the substring 'fee',
        # which would otherwise swallow them into a generic fee category)
        # and the itemprice-to-sale fallback further down.
        detail_exact = ' '.join(detail.split())
        if detail_exact == 'cod' and (
            'itemprice' in amount_group or 'item price' in amount_group
        ):
            # Amazon hands back the COD collection fee it once charged --
            # this is a fee refund, not product-sale revenue, and (per
            # AMAZON-AUDIT-003/AMAZON-DEV-001) its VAT treatment is an
            # unresolved accountant decision, not something to assume here.
            return 'cod_refund', False
        if detail_exact == 'codfee':
            # Confirmed distinct from an ordinary FBA fulfillment fee only in
            # that Amazon reports it under its own description; there is no
            # verified evidence (AMAZON-AUDIT-003 §6) that it IS an FBA
            # fulfillment fee, so it gets its own fee_category rather than
            # being folded into 'fba_fulfillment' -- it still lands on the
            # existing generic Amazon Fee account via the same unmapped-
            # fee_category fallback 'other_amazon_fee' already uses, so no
            # new accounting destination is introduced by this label alone.
            return 'amazon_fee', 'cod_fee'
        if detail_exact == 'shippingchargeback':
            # AMAZON-V8 §2. Previously reached fee_category 'shipping_service'
            # through the generic fee_evidence block below, which on this
            # company resolved to the generic Amazon fee account because the
            # optional Shipping/Service Fee Account is unset. It gets its own
            # fee_category so it can be routed to the FBA fee account without
            # moving any genuine shipping-service fee with it, and so the
            # chargeback stays separable from that fee in reporting.
            return 'amazon_fee', 'shipping_chargeback'
        # AMAZON-DEV-001B: a 'tax on fee' row is deliberately NOT intercepted
        # here. AMAZON-DEV-001's first attempt returned a fixed ('amazon_fee',
        # 'fee_tax') for every such row, which silently changed where a
        # storage-attached "Tax on fee" posts (it used to reach 'fba_fee'/
        # 'storage' via the amount_group check below) -- an unapproved
        # accounting-destination change, unapproved at that time. The row is
        # instead left to fall through to the SAME fee_evidence logic every
        # other fee row already uses, so normalized_category/fee_category are
        # byte-for-byte whatever aca3f3b would have produced for this exact
        # (amount_type, description) pair. The separate "is this a fee-tax
        # row" label is computed independently by _is_fee_tax_description()
        # and stored in its own column.
        #
        # AMAZON-V8 §3 changed what that label is used FOR, but not this:
        # _classify still never intercepts the row, so normalized_category and
        # fee_category stay exactly what the underlying fee would have been,
        # which is what keeps the fee's own category and subtype traceable.
        # The approved destination change lives entirely in _account_for_line,
        # which now sends an is_fee_tax row to the Pending Input VAT account
        # instead of the fee account its category would otherwise resolve to.
        fee_evidence = (
            'fee' in amount_group or 'fee' in detail
            or any(token in detail for token in ('commission', 'referral'))
        )
        if fee_evidence:
            if any(token in detail for token in ('commission', 'referral')):
                fee_category = 'referral_commission'
            elif 'removal' in amount_group or 'removal' in detail:
                # AMAZON-V8 §3. Amazon carries the removal wording only in
                # amount-type ("FBA Removal Order: Return Fee"); the
                # description is the generic "Base fee". So neither the
                # storage test below nor the fba/fulfillment one matched it,
                # and the removal fee principal fell through to
                # 'other_amazon_fee' and the generic Amazon fee account.
                # Tested inside fee_evidence so only genuine fee rows can
                # reach it -- a removal reimbursement or a removal shipment
                # row must not be pulled in by the word alone.
                fee_category = 'removal'
            elif 'storage' in detail or 'storage' in amount_group:
                fee_category = 'storage'
            elif 'refund' in detail:
                fee_category = 'refund_administration'
            elif any(token in detail for token in ('fba', 'fulfillment')):
                fee_category = 'fba_fulfillment'
            elif any(token in detail for token in ('shipping', 'service')):
                fee_category = 'shipping_service'
            else:
                fee_category = 'other_amazon_fee'
            category = (
                'fba_fee' if fee_category in ('fba_fulfillment', 'storage', 'removal')
                else 'amazon_fee'
            )
            return category, fee_category
        if 'refund' in transaction:
            # The shipping charged to the customer and given back is still shipping
            # income (reversed), not a product refund.
            if detail == 'shipping' and any(
                token in amount_group for token in ('itemprice', 'item price')
            ):
                return 'shipping', False
            return 'refund', False
        if 'tax' in amount_group or 'tax' in detail:
            return 'tax', False
        # Shipping must be tested before the generic ItemPrice test: Amazon
        # reports customer-paid shipping as amount-type=ItemPrice with
        # amount-description=Shipping, which previously fell into 'sale'.
        if 'shipping' in amount_group or 'shipping' in detail:
            return 'shipping', False
        if any(token in amount_group for token in ('itemprice', 'item price', 'principal')):
            return 'sale', False
        if 'other' in transaction or 'other' in amount_group:
            return ('other_credit' if amount >= 0 else 'other_debit'), False
        return 'unknown', False

    @api.model
    def _is_fee_tax_description(self, description):
        """True for a row whose own description says it is VAT charged on a
        fee ('Tax on fee', any case/whitespace variant).

        Still independent of _classify(): normalized_category and
        fee_category stay whatever the underlying fee produced, so the fee
        itself remains traceable. _account_for_line does consult the
        resulting flag (AMAZON-V8 §3) to send the amount to the Pending Input
        VAT Account, because an explicit tax figure is input VAT and not more
        fee expense."""
        return ' '.join(str(description or '').strip().lower().split()) == 'tax on fee'

    @api.model
    def _order_and_product_values(self, instance, row):
        order_id = str(row.get('order-id') or '').strip()
        order = self.env['amazon.sale.order']
        order_state = 'not_applicable'
        if order_id:
            candidates = order.search([
                ('instance_id', '=', instance.id), ('amazon_order_ref', '=', order_id),
            ], limit=2)
            if len(candidates) == 1:
                order = candidates
                order_state = 'linked'
            elif candidates:
                order_state = 'ambiguous'
            else:
                order_state = 'order_not_found'
        product_values = self.env['amazon.phase7.stock.service'].resolve_product(
            instance, row.get('sku'), False, False,
        )
        return {
            'amazon_order_record_id': order.id or False,
            'sale_order_id': order.sale_order_id.id if order.sale_order_id else False,
            'order_link_state': order_state,
            **product_values,
        }

    def _resolve_links(self):
        for line in self:
            notes = []
            if line.order_link_state == 'order_not_found':
                notes.append(_('ORDER NOT FOUND: %s', line.amazon_order_id))

            return_line = self.env['amazon.return.report.line']
            if line.normalized_category == 'refund' and line.amazon_order_id:
                candidates = return_line.search([
                    ('instance_id', '=', line.instance_id.id),
                    ('amazon_order_id', '=', line.amazon_order_id),
                ], limit=20)
                if line.sku:
                    candidates = candidates.filtered(lambda item: item.sku == line.sku)
                if line.order_item_id:
                    candidates = candidates.filtered(
                        lambda item: item.amazon_order_item_id == line.order_item_id
                    )
                if len(candidates) == 1:
                    return_line = candidates
                    notes.append(_('Refund linked by Amazon order and item identity.'))
                elif len(candidates) > 1:
                    notes.append(_('Refund return match is ambiguous.'))

            reimbursement = self.env['amazon.fba.reimbursement']
            if line.normalized_category == 'reimbursement':
                identifiers = list(dict.fromkeys(filter(None, (
                    line.adjustment_id, line.merchant_adjustment_item_id,
                ))))
                if identifiers:
                    candidates = reimbursement.search([
                        ('instance_id', '=', line.instance_id.id),
                        '|', ('reimbursement_id', 'in', identifiers),
                        ('original_reimbursement_id', 'in', identifiers),
                    ], limit=20)
                    if line.sku:
                        exact = candidates.filtered(lambda item: item.sku == line.sku)
                        candidates = exact or candidates
                    if len(candidates) == 1:
                        reimbursement = candidates
                        notes.append(_('Reimbursement linked by explicit adjustment identifier.'))
                    elif len(candidates) > 1:
                        notes.append(_('Reimbursement match is ambiguous.'))
                else:
                    notes.append(_('Reimbursement has no explicit adjustment identifier.'))

            line.write({
                'return_line_id': return_line.id or False,
                'reimbursement_id': reimbursement.id or False,
                'matching_note': '\n'.join(notes) or False,
            })
            if reimbursement and not reimbursement.linked_settlement_id:
                reimbursement.linked_settlement_id = line.report_id
        return True

    @api.constrains(
        'amazon_order_record_id', 'sale_order_id', 'return_line_id', 'reimbursement_id',
    )
    def _check_instance_links(self):
        for line in self:
            for record in (line.amazon_order_record_id, line.return_line_id, line.reimbursement_id):
                if record and record.instance_id != line.instance_id:
                    raise ValidationError(_('A settlement line cannot link across Amazon instances.'))
            if line.sale_order_id and line.sale_order_id.company_id != line.company_id:
                raise ValidationError(_('A settlement line cannot link across companies.'))
