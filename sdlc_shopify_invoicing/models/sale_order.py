from datetime import datetime

import pytz

from odoo import _, fields, models
from odoo.exceptions import UserError

CAIRO = pytz.timezone('Africa/Cairo')


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    shopify_draft_invoice_id = fields.Many2one(
        'account.move', string='Shopify Draft Invoice', readonly=True, copy=False)

    def _shopify_delivery_day(self, delivered_at=None):
        """Delivery day in Cairo time from a UTC datetime (or today)."""
        stamp = delivered_at or fields.Datetime.now()
        if isinstance(stamp, str):
            stamp = fields.Datetime.from_string(stamp)
        return pytz.utc.localize(stamp).astimezone(CAIRO).date()

    def _shopify_create_draft_invoice(self, delivered_at=None, raise_errors=False):
        """Create the draft invoice once. Never posts, never registers a payment."""
        self.ensure_one()
        if not self.shopify_order_gid:
            if raise_errors:
                raise UserError(_("This is not a Shopify order."))
            return self.env['account.move']
        live = self.invoice_ids.filtered(lambda m: m.state != 'cancel')
        if live:
            if raise_errors:
                raise UserError(_("This order already has an invoice (%s).", live[0].display_name))
            return self.env['account.move']
        day = self._shopify_delivery_day(delivered_at)
        try:
            moves = self.with_company(self.company_id)._create_invoices(final=True)
        except UserError as exc:
            self.message_post(body=_("Draft invoice not created: %s", exc))
            if raise_errors:
                raise
            return self.env['account.move']
        if not moves:
            self.message_post(body=_(
                "Draft invoice not created: nothing is ready to invoice yet "
                "(check the delivery state of the products)."))
            if raise_errors:
                raise UserError(_("Nothing is ready to invoice for this order yet."))
            return self.env['account.move']
        moves.write({'invoice_date': day, 'date': day})
        self.shopify_draft_invoice_id = moves[:1]
        self.message_post(body=_(
            "Draft invoice %(inv)s created for delivery day %(day)s. It is not posted and "
            "no payment was registered.", inv=moves[0].display_name, day=day))
        return moves

    def action_shopify_create_draft_invoice(self):
        for order in self:
            order._shopify_create_draft_invoice(raise_errors=True)
        return True
