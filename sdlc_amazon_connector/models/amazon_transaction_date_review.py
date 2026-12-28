from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class AmazonTransactionDateReview(models.Model):
    """One real Amazon event whose transaction date could not be established
    automatically, held for an authorized manager to resolve.

    AMAZON-V9 §1. Automatic matching refuses to guess: where two refund
    events of the same order and SKU cannot be told apart by their monetary
    evidence, or where a newly uploaded report disagrees with a date already
    stored, the event lands here instead of being dated by row order or by
    taking the earliest candidate. Journal generation is blocked while any
    such event is still pending, so an unresolved date can never reach the
    books silently.

    The record holds the identifiers and figures a person needs in order to
    decide -- adjustment and shipment ids, the event's own components, and
    each candidate date with the evidence behind it -- and records who
    decided what, when, and why.
    """

    _name = 'amazon.transaction.date.review'
    _description = 'Amazon Transaction Date Review'
    _order = 'state, settlement_id, id'
    _rec_name = 'display_label'

    settlement_id = fields.Many2one(
        'amazon.settlement.report', string='Settlement', required=True,
        ondelete='cascade', index=True,
    )
    instance_id = fields.Many2one(
        'amazon.instance', string='Amazon Instance', required=True, index=True,
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True, index=True,
    )
    line_ids = fields.Many2many(
        'amazon.settlement.report.line',
        # Explicit relation name: the one Odoo derives from the two model
        # names is past PostgreSQL's 63-character identifier limit.
        relation='amazon_date_review_line_rel',
        column1='review_id', column2='line_id',
        string='Event Lines',
        help='Every settlement line belonging to this one Amazon event. A '
             'resolution applies to all of them together, because they are '
             'components of the same transaction and cannot be dated apart.',
    )

    event_key = fields.Char(string='Event Key', required=True, index=True)
    adjustment_id = fields.Char(string='Adjustment ID', readonly=True)
    shipment_id = fields.Char(string='Shipment ID', readonly=True)
    amazon_order_id = fields.Char(string='Amazon Order ID', readonly=True)
    sku = fields.Char(string='SKU', readonly=True)
    transaction_type = fields.Char(string='Transaction Type', readonly=True)

    event_total = fields.Monetary(string='Event Total', currency_field='currency_id')
    event_sales = fields.Monetary(string='Product Sales', currency_field='currency_id')
    event_shipping = fields.Monetary(string='Shipping', currency_field='currency_id')
    event_cod = fields.Monetary(string='COD', currency_field='currency_id')
    event_refund_commission = fields.Monetary(
        string='Refund Commission', currency_field='currency_id')
    currency_id = fields.Many2one('res.currency', string='Currency')

    candidate_note = fields.Text(
        string='Candidate Dates', readonly=True,
        help='Each transaction date the uploaded report offers for this event, '
             'with the monetary evidence behind it.',
    )
    evidence_tier = fields.Char(
        string='Evidence Used', readonly=True,
        help='Which figure the automatic matcher was able to compare. Blank '
             'means the report carried no column comparable with this event.',
    )
    reason = fields.Selection(
        [
            ('ambiguous', 'Several events, evidence does not separate them'),
            ('no_evidence', 'Report carries no comparable monetary column'),
            ('conflict', 'Uploaded date disagrees with the stored date'),
            ('no_candidate', 'No Date Range event matches this event'),
        ],
        string='Why Unresolved', required=True, readonly=True,
    )

    previous_date = fields.Datetime(
        string='Previous Date', readonly=True,
        help='The transaction date these lines carried before resolution. Kept '
             'so a correction can always be told from a first assignment.',
    )
    state = fields.Selection(
        [('pending', 'Pending'), ('resolved', 'Resolved'), ('cancelled', 'Cancelled')],
        default='pending', required=True, index=True,
    )

    resolved_date = fields.Datetime(string='Chosen Transaction Date', readonly=True)
    resolution_reason = fields.Text(string='Resolution Reason', readonly=True)
    resolution_source = fields.Selection(
        [('manual', 'Manual'), ('automatic', 'Automatic (later upload)')],
        string='Resolution Source', readonly=True,
    )
    resolved_by_id = fields.Many2one('res.users', string='Resolved By', readonly=True)
    resolved_on = fields.Datetime(string='Resolved On', readonly=True)

    display_label = fields.Char(compute='_compute_display_label')

    _sql_constraints = [
        (
            'event_unique_per_settlement',
            'unique(settlement_id, event_key)',
            'An event can only be under review once per settlement.',
        ),
    ]

    @api.depends('amazon_order_id', 'sku', 'adjustment_id')
    def _compute_display_label(self):
        for review in self:
            parts = [part for part in (
                review.amazon_order_id, review.sku,
                (review.adjustment_id or '')[:18] or None,
            ) if part]
            review.display_label = ' / '.join(parts) or review.event_key or '-'

    @api.constrains('settlement_id', 'instance_id', 'company_id', 'line_ids')
    def _check_scope(self):
        """A review never spans companies or instances.

        Checked rather than assumed: the lines are written into accounting,
        so a review that reached across a company boundary would let one
        company's date decide another company's books.
        """
        for review in self:
            if review.settlement_id.instance_id != review.instance_id:
                raise ValidationError(_('Review instance must match its settlement.'))
            if review.instance_id.company_id != review.company_id:
                raise ValidationError(_('Review company must match its instance.'))
            wrong = review.line_ids.filtered(
                lambda line: line.instance_id != review.instance_id
            )
            if wrong:
                raise ValidationError(_(
                    'Every event line must belong to the review\'s own Amazon instance.'
                ))

    def _check_manager_access(self):
        if not self.env.user.has_group('sdlc_amazon_connector.group_amazon_manager'):
            raise UserError(_(
                'Only Amazon managers can resolve a transaction date.'
            ))

    def _apply_resolution(self, stamp, reason, source):
        """Write `stamp` onto every line of this event, with an audit trail.

        Authorization and the posted-entry guard are enforced here rather
        than on the button, so a resolution applied through any path -- a
        later upload, a scripted correction -- is subject to the same checks
        as a click.
        """
        self.ensure_one()
        self._check_manager_access()
        if self.state == 'resolved':
            raise UserError(_('This event has already been resolved.'))
        if not stamp:
            raise UserError(_('Choose a transaction date before resolving.'))
        if not (reason or '').strip():
            raise UserError(_(
                'Record why this date was chosen -- a manual transaction date '
                'decides which accounting month the amount falls in.'
            ))
        lines = self.line_ids.exists()
        if not lines:
            raise UserError(_('This review has no settlement lines left to date.'))
        if self.settlement_id._all_moves():
            raise UserError(_(
                'Settlement %(settlement)s already has an accounting entry. Reset '
                'it before changing a transaction date, so the entry is rebuilt '
                'from the corrected date rather than left disagreeing with it.',
                settlement=self.settlement_id.settlement_id,
            ))
        previous = lines[:1].transaction_date
        lines.sudo().write({'transaction_date': stamp})
        self.sudo().write({
            'state': 'resolved',
            'resolved_date': stamp,
            'resolution_reason': reason,
            'resolution_source': source,
            'resolved_by_id': self.env.user.id,
            'resolved_on': fields.Datetime.now(),
            'previous_date': self.previous_date or previous,
        })
        body = _(
            'Transaction date resolved for event %(event)s: %(stamp)s '
            '(was %(previous)s) by %(user)s. Reason: %(reason)s',
            event=self.display_label, stamp=stamp, previous=previous or _('unset'),
            user=self.env.user.display_name, reason=reason,
        )
        if hasattr(self.settlement_id, 'message_post'):
            self.settlement_id.sudo().message_post(body=body)
        return True

    def action_open_resolve_wizard(self):
        self.ensure_one()
        self._check_manager_access()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Resolve Transaction Date'),
            'res_model': 'amazon.transaction.date.resolve.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_review_id': self.id},
        }

    def action_cancel(self):
        """Withdraw a review without dating anything.

        For an event that turned out not to need a decision -- a duplicate
        review, or one whose settlement is no longer relevant. It explicitly
        does NOT date the lines, so cancelling can never be a shortcut around
        the resolution audit.
        """
        self._check_manager_access()
        for review in self:
            if review.state == 'resolved':
                raise UserError(_('A resolved event cannot be cancelled.'))
        self.sudo().write({'state': 'cancelled'})
        return True


class AmazonTransactionDateResolveWizard(models.TransientModel):
    """Collects the date and the required reason for a manual resolution."""

    _name = 'amazon.transaction.date.resolve.wizard'
    _description = 'Resolve Amazon Transaction Date'

    review_id = fields.Many2one(
        'amazon.transaction.date.review', required=True, readonly=True,
    )
    candidate_note = fields.Text(related='review_id.candidate_note', readonly=True)
    event_total = fields.Monetary(
        related='review_id.event_total', readonly=True,
        currency_field='currency_id',
    )
    currency_id = fields.Many2one(related='review_id.currency_id', readonly=True)
    transaction_date = fields.Datetime(
        string='Transaction Date', required=True,
        help='The date and time this Amazon event actually took place, in UTC.',
    )
    reason = fields.Text(
        string='Reason', required=True,
        help='Why this date is the correct one, and what evidence it rests on.',
    )

    def action_confirm(self):
        self.ensure_one()
        return self.review_id._apply_resolution(
            self.transaction_date, self.reason, 'manual',
        )
