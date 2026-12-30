from odoo import _, api, fields, models
from odoo.exceptions import UserError


# What Amazon's reason codes are understood to mean, and how confident that
# understanding is. Marked 'verified' only where the meaning has actually
# been confirmed against Amazon documentation or observed behaviour for this
# seller; everything else is 'unverified' and is shown as a note, never acted
# on. AMAZON-V9 Sec 7 is explicit that an unverified reading of a ledger
# reason code stays informational.
REASON_CODE_NOTES = {
    'WAREHOUSE_DAMAGE': (
        'possible', 'unverified',
        'Amazon reports damage in its own warehouse. Whether the unit still '
        'exists, and in what condition, is not stated by the financial row.'),
    'WAREHOUSE_DAMAGE_EXCEPTION': (
        'possible', 'unverified',
        'A warehouse damage case settled as an exception. The financial '
        'compensation is certain; the physical outcome of the unit is not.'),
    'WAREHOUSE_LOST': (
        'possible', 'unverified',
        'Amazon reports the unit as lost in its network. Amazon sometimes '
        'finds and reinstates such units later, so a stock deduction taken '
        'now may have to be reversed.'),
    'WAREHOUSE_LOST_MANUAL': (
        'possible', 'unverified',
        'A manually processed lost-inventory case. Same caveat as '
        'WAREHOUSE_LOST.'),
    'FREE_REPLACEMENT_REFUND_ITEMS': (
        'none', 'unverified',
        'Compensation relating to a free replacement. This is a financial '
        'settlement of a customer case; it does not by itself describe a '
        'movement of this seller\'s inventory.'),
    'CUSTOMER_RETURN': (
        'possible', 'unverified',
        'Relates to a customer return. Whether the unit came back sellable, '
        'unsellable, or not at all is not stated here.'),
    'REMOVAL_ORDER_LOST': (
        'possible', 'unverified',
        'A unit lost during a removal order.'),
    'REMOVAL_ORDER_DAMAGED': (
        'possible', 'unverified',
        'A unit damaged during a removal order.'),
}


class AmazonInventoryReimbursement(models.Model):
    """A financial reimbursement Amazon paid, recorded as its own event.

    AMAZON-V9 Sec 7. The central rule this model exists to enforce: being
    paid for a unit is not evidence of what happened to the unit. Amazon
    reimburses for damage, loss, and customer cases, and it also reinstates
    inventory it previously declared lost. So this model records the money,
    records what Amazon said the reason was, and stops there.

    It deliberately creates no stock moves and no inventory adjustments.
    Deducting stock from a financial row would, when Amazon later reinstates
    the unit, leave the books short by a unit that physically exists -- and
    nothing in the settlement file would reveal the error.
    """

    _name = 'amazon.inventory.reimbursement'
    _description = 'Amazon Inventory Reimbursement Event'
    _order = 'posted_date desc, id desc'
    _check_company_auto = True

    settlement_id = fields.Many2one(
        'amazon.settlement.report', string='Settlement', required=True,
        ondelete='cascade', index=True)
    line_id = fields.Many2one(
        'amazon.settlement.report.line', string='Settlement Line',
        required=True, ondelete='cascade', index=True)
    instance_id = fields.Many2one(
        'amazon.instance', string='Amazon Instance', required=True,
        ondelete='cascade', index=True)
    company_id = fields.Many2one(
        'res.company', related='instance_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(
        related='company_id.currency_id', readonly=True)

    amazon_order_id = fields.Char(string='Amazon Order', index=True)
    sku = fields.Char(string='SKU', index=True)
    reason_code = fields.Char(string='Amazon Reason Code', index=True)
    posted_date = fields.Datetime(string='Posted')
    amount = fields.Monetary(string='Reimbursed Amount',
                             currency_field='currency_id')
    quantity = fields.Float(
        string='Reported Quantity',
        help='Quantity Amazon stated on the row, when it stated one. Often '
             'absent: a reimbursement row is a financial record first.')

    stock_implication = fields.Selection(
        [('none', 'No inventory movement implied'),
         ('possible', 'Inventory movement possible -- needs confirmation'),
         ('unknown', 'Unknown reason code')],
        string='Inventory Implication', default='unknown', required=True,
        help='Informational only. Never drives a stock move.')
    interpretation_confidence = fields.Selection(
        [('verified', 'Verified'), ('unverified', 'Unverified')],
        default='unverified', required=True,
        help='Whether the meaning of this reason code has actually been '
             'confirmed, rather than inferred from its name.')
    reason_note = fields.Text(string='What this code is understood to mean')

    state = fields.Selection(
        [('recorded', 'Recorded'), ('reviewed', 'Reviewed'),
         ('not_applicable', 'No Action Needed')],
        default='recorded', required=True, index=True)
    review_note = fields.Text(string='Reviewer Note')
    reviewed_by_id = fields.Many2one('res.users', readonly=True)
    reviewed_on = fields.Datetime(readonly=True)
    pre_cutoff = fields.Boolean(
        string='Before Cut-Off', readonly=True,
        help='Posted before this instance\'s accounting cut-off, so it '
             'belongs to the period handled by the opening balance rather '
             'than by ongoing processing.')

    _sql_constraints = [
        ('line_unique', 'unique(line_id)',
         'This settlement line has already been recorded as a reimbursement '
         'event. Recording it twice would double-count the compensation.'),
    ]

    @api.constrains('instance_id', 'settlement_id', 'line_id')
    def _check_scope(self):
        for event in self:
            if event.settlement_id.instance_id != event.instance_id:
                raise UserError(_(
                    'The settlement and the instance must match -- matching a '
                    'reimbursement across instances would attribute one '
                    'seller\'s loss to another.'))
            if event.line_id.report_id != event.settlement_id:
                raise UserError(_('The line must belong to the settlement.'))

    @api.model
    def _interpret(self, reason_code):
        code = (reason_code or '').strip().upper()
        if code in REASON_CODE_NOTES:
            implication, confidence, note = REASON_CODE_NOTES[code]
            return implication, confidence, note
        return 'unknown', 'unverified', _(
            'This reason code is not one the connector has an interpretation '
            'for. It is recorded as-is rather than guessed at.')

    @api.model
    def _record_for_settlement(self, settlement):
        """Record every reimbursement row of a settlement, exactly once.

        Idempotent by construction: an existing event for a line is left
        alone, so re-importing or re-running never double-counts and never
        overwrites a reviewer's decision.
        """
        events = self.browse()
        lines = settlement.line_ids.filtered(
            lambda line: line.normalized_category == 'reimbursement')
        if not lines:
            return events
        existing = set(self.sudo().search([
            ('line_id', 'in', lines.ids)]).mapped('line_id').ids)
        cutoff = settlement.instance_id.settlement_accounting_cutoff_date
        for line in lines:
            if line.id in existing:
                continue
            # The reason code is the amount-description ("WAREHOUSE_DAMAGE",
            # "FREE_REPLACEMENT_REFUND_ITEMS"); the amount-type is the generic
            # header "FBA Inventory Reimbursement" and carries no reason.
            implication, confidence, note = self._interpret(
                line.amount_description or line.amount_type)
            posted = line.posted_date_time or line.posted_date
            pre_cutoff = bool(
                cutoff and posted and posted.date() < cutoff
            ) if hasattr(posted, 'date') else False
            events |= self.sudo().create({
                'settlement_id': settlement.id,
                'line_id': line.id,
                'instance_id': settlement.instance_id.id,
                'amazon_order_id': line.amazon_order_id or line.order_id_ref,
                'sku': line.sku,
                'reason_code': line.amount_description or line.amount_type,
                'posted_date': posted,
                'amount': line.amount,
                'quantity': line.quantity_purchased or 0.0,
                'stock_implication': implication,
                'interpretation_confidence': confidence,
                'reason_note': note,
                'pre_cutoff': pre_cutoff,
            })
        return events

    def action_mark_reviewed(self):
        for event in self:
            event.instance_id._check_amazon_manager_access()
            if not (event.review_note or '').strip():
                raise UserError(_(
                    'Record what was checked. A review with no note is not a '
                    'review anybody can rely on later.'))
            event.write({
                'state': 'reviewed',
                'reviewed_by_id': self.env.user.id,
                'reviewed_on': fields.Datetime.now(),
            })
        return True

    def action_mark_not_applicable(self):
        for event in self:
            event.instance_id._check_amazon_manager_access()
            event.write({
                'state': 'not_applicable',
                'reviewed_by_id': self.env.user.id,
                'reviewed_on': fields.Datetime.now(),
            })
        return True
