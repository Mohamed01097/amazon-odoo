from odoo import _, api, fields, models
from odoo.exceptions import UserError


class AmazonOpeningBalanceWizard(models.TransientModel):
    _name = 'amazon.opening.balance.wizard'
    _description = 'Load FBA Opening Balance from an Inventory Audit'

    instance_id = fields.Many2one('amazon.instance', required=True)
    run_id = fields.Many2one(
        'amazon.inventory.reconciliation.run', string='Audit Run', required=True,
        domain="[('instance_id', '=', instance_id), ('state', '=', 'completed'), "
               "('snapshot_complete', '=', True)]",
        default=lambda self: self._default_run(),
    )
    include_customer_orders = fields.Boolean(
        string='Load Pending Customer-Order Units into Sellable',
        help='Leave off when orders placed before the snapshot are treated as already '
             'consumed by the cutover (the default FBA sale-stock behaviour): neither '
             'side (the opening balance nor the order\'s own, suppressed stock move) '
             'then touches stock for them, so nothing is double-deducted. Only turn '
             'this on if those specific pre-cutover orders are NOT being treated as '
             'historical -- check with whoever owns the cutover decision first.',
    )
    force = fields.Boolean(
        string='Re-apply (requires Technical Administrator + a reason)',
    )
    reason = fields.Char(
        string='Reason for Re-Applying',
        help='Required when Re-apply is checked. Recorded in the permanent application history.',
    )
    already_applied_at = fields.Datetime(related='instance_id.opening_balance_applied_at', readonly=True)
    preview = fields.Text(compute='_compute_preview')

    @api.model
    def _default_run(self):
        instance_id = self.env.context.get('default_instance_id')
        domain = [('state', '=', 'completed'), ('snapshot_complete', '=', True)]
        if instance_id:
            domain.append(('instance_id', '=', instance_id))
        return self.env['amazon.inventory.reconciliation.run'].search(
            domain, order='run_date desc, id desc', limit=1)

    @api.depends('instance_id', 'run_id', 'include_customer_orders')
    def _compute_preview(self):
        for wizard in self:
            if not (wizard.instance_id and wizard.run_id):
                wizard.preview = False
                continue
            try:
                rows, unmapped, issues = wizard.instance_id._opening_balance_plan(
                    wizard.run_id, wizard.include_customer_orders)
            except UserError as exc:
                wizard.preview = _('Cannot preview: %s') % str(exc)
                continue

            snapshot_at = wizard.run_id.completed_at or wizard.run_id.run_date
            changes = [r for r in rows if r['needs_change']]
            lines = [
                _('Snapshot date: %s', snapshot_at),
                _('%(n)s stock adjustments will be made (of %(total)s products examined).',
                  n=len(changes), total=len(rows) and len({r['product'].id for r in rows})),
                '',
            ]
            cutover = wizard.instance_id.order_import_cutover_at
            if cutover and snapshot_at and cutover != snapshot_at:
                gap = abs((cutover - snapshot_at).total_seconds())
                lines.append(_(
                    'Order Import Cutover differs from this snapshot by %(gap)s seconds -- '
                    'BLOCKED. No reconciliation workflow exists yet to prove the orders/stock '
                    'movements inside that gap are accounted for exactly once, so this cannot '
                    'be acknowledged or forced. Align Order Import Cutover to this snapshot '
                    'exactly, or take a fresh audit run at the cutover instant.',
                    gap=int(gap),
                ))
                lines.append('')
            if issues:
                lines.append(_('BLOCKING ISSUES -- applying is not possible until resolved:'))
                lines += ['  - %s' % issue for issue in issues]
                lines.append('')

            total_valuation_impact = 0.0
            zero_cost_count = 0
            # Full list -- every adjustment, not a truncated sample, so a
            # reviewer can actually check all of it before applying.
            for row in changes:
                impact = row['delta'] * row['cost']
                total_valuation_impact += impact
                if row['cost'] == 0.0:
                    zero_cost_count += 1
                lines.append(
                    '%s @ %s: %g -> %g (cost %.2f, est. valuation impact %.2f)' % (
                        row['product'].default_code or row['product'].display_name,
                        row['location'].display_name, row['current'], row['target'],
                        row['cost'], impact,
                    )
                )
            if changes:
                lines.append('')
                lines.append(_(
                    'Estimated total valuation impact (standard cost x quantity delta; '
                    'this is an ESTIMATE, not verified against this company\'s actual '
                    'costing method -- AVCO/FIFO layers can differ): %.2f', total_valuation_impact,
                ))
            if unmapped:
                lines.append(_('Unmapped SKUs with stock (would block applying): %s', ', '.join(unmapped)))
            if zero_cost_count:
                lines.append(_(
                    'Warning: %s adjustment(s) are for products with zero cost; their '
                    'valuation entries will be zero regardless of quantity.', zero_cost_count,
                ))
            wizard.preview = '\n'.join(str(line) for line in lines)

    def action_apply(self):
        self.ensure_one()
        # The wizard's own check exists only to fail fast with a friendly
        # message before computing anything; action_apply_opening_balance()
        # enforces the same requirement independently and is what actually
        # protects against a direct RPC call bypassing this wizard entirely.
        self.instance_id._check_opening_balance_access()
        if self.force and not (self.reason or '').strip():
            raise UserError(_('Enter a reason before re-applying an opening balance.'))
        self.instance_id.action_apply_opening_balance(
            self.run_id, self.include_customer_orders, self.force, self.reason,
        )
        return {'type': 'ir.actions.act_window_close'}
