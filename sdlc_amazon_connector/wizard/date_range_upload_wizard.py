import base64
import csv
import io
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}
_TZ_OFFSETS = {'UTC': 0, 'GMT': 0, 'PST': -8, 'PDT': -7, 'CET': 1, 'CEST': 2, 'EET': 2, 'EEST': 3}


def parse_date_range_stamp(text):
    """Parse the date/time cell of an Amazon Date Range report into naive UTC.

    Returns (datetime, assumed_utc) -- assumed_utc is True when the text carried
    no recognizable timezone name at all, so UTC was assumed rather than verified;
    callers report that count explicitly rather than treating it as a sure thing.
    Handles "30 Nov 2026 3:18:26 PM UTC", "Nov 30, 2026 3:18:26 PM PST",
    "30.11.2026 15:18:26 UTC" and ISO strings. Raises ValueError for anything else.
    """
    value = (text or '').strip().strip('"')
    if not value:
        return False, False
    offset, assumed = 0, True
    match = re.search(r'\b([A-Z]{3,4})$', value)
    if match and match.group(1) in _TZ_OFFSETS:
        offset, assumed = _TZ_OFFSETS[match.group(1)], False
        value = value[:match.start()].strip()
    iso = re.match(r'^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):?(\d{2})?(Z|[+-]\d{2}:?\d{2})?$', value)
    if iso:
        y, mo, d, h, mi, s, zone = iso.groups()
        stamp = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0))
        if zone and zone != 'Z':
            sign = 1 if zone[0] == '+' else -1
            digits = zone[1:].replace(':', '')
            stamp -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
            assumed = False
        elif zone == 'Z':
            assumed = False
        return stamp, assumed
    patterns = [
        (r'^(\d{1,2})\.(\d{1,2})\.(\d{4}) (\d{1,2}):(\d{2}):?(\d{2})? ?([AP]M)?$', 'dmy'),
        (r'^(\d{1,2}) ([A-Za-z]{3})[a-z]* (\d{4}),? (\d{1,2}):(\d{2}):?(\d{2})? ?([AP]M)?$', 'dMy'),
        (r'^([A-Za-z]{3})[a-z]* (\d{1,2}),? (\d{4}),? (\d{1,2}):(\d{2}):?(\d{2})? ?([AP]M)?$', 'Mdy'),
    ]
    for pattern, order in patterns:
        found = re.match(pattern, value)
        if not found:
            continue
        a, b, c, h, mi, s, meridian = found.groups()
        if order == 'dmy':
            day, month, year = int(a), int(b), int(c)
        elif order == 'dMy':
            day, month, year = int(a), _MONTHS.get(b.lower()), int(c)
        else:
            day, month, year = int(b), _MONTHS.get(a.lower()), int(c)
        if not month:
            continue
        hour = int(h)
        if meridian:
            hour = hour % 12 + (12 if meridian == 'PM' else 0)
        stamp = datetime(year, month, day, hour, int(mi), int(s or 0)) - timedelta(hours=offset)
        return stamp, assumed
    raise ValueError(value)


class AmazonDateRangeUploadWizard(models.TransientModel):
    """Attach real transaction dates (Amazon Date Range report) to already-imported
    settlement lines, matched by (settlement id, transaction type, order id, SKU).

    Deliberately does NOT always take the earliest date when a matching key has
    several different dates in the uploaded file (e.g. two partial refunds for the
    same order/SKU, or a corrected transaction) -- the key alone cannot tell which
    settlement line a given date-range row corresponds to. A date is only ever
    auto-assigned when it is either the single date for that key, or every
    candidate date for that key would produce the identical accounting outcome
    (same Cairo calendar month, same side of the Cut-Off). Anything else is left
    unset and reported as ambiguous, for manual review -- never guessed at.
    """

    _name = 'amazon.date.range.upload.wizard'
    _description = 'Upload Amazon Date Range Report'

    instance_id = fields.Many2one(
        'amazon.instance', required=True,
        default=lambda self: self.env.context.get('default_instance_id'),
    )
    file = fields.Binary(string='Date Range Report (CSV)', required=True)
    filename = fields.Char()
    result_note = fields.Text(readonly=True)

    @api.model
    def _read_rows(self, raw_text):
        reader = list(csv.reader(io.StringIO(raw_text.lstrip('﻿')), delimiter=','))
        header_index = next((
            i for i, row in enumerate(reader)
            if any(cell.strip().lower() == 'date/time' for cell in row)
            and any(cell.strip().lower() == 'settlement id' for cell in row)
        ), None)
        if header_index is None:
            raise UserError(_('The file has no header row with "date/time" and "settlement id".'))
        header = [cell.strip().lower() for cell in reader[header_index]]
        need = ('date/time', 'settlement id', 'type', 'order id', 'sku')
        missing = [name for name in need if name not in header]
        if missing:
            raise UserError(_('Missing column(s) in the Date Range report: %s', ', '.join(missing)))
        for row in reader[header_index + 1:]:
            if len(row) < len(header):
                continue
            yield dict(zip(header, (cell.strip() for cell in row)))

    def _check_manager_access(self):
        if not self.env.user.has_group('sdlc_amazon_connector.group_amazon_manager'):
            raise UserError(_('Only Amazon managers can upload Date Range reports.'))

    def _decode_file(self):
        self.ensure_one()
        if not self.file:
            raise UserError(_('Attach a Date Range report file.'))
        name = (self.filename or '').strip()
        if not name.lower().endswith(('.csv', '.txt')):
            raise UserError(_(
                'Unsupported file type %(name)s. Upload the Date Range report as .csv.', name=name,
            ))
        try:
            raw_bytes = base64.b64decode(self.file, validate=True)
        except Exception as exc:  # noqa: BLE001 - any malformed base64 is a clear user error
            raise UserError(_('The uploaded file could not be read: %s') % exc) from exc
        if not raw_bytes:
            raise UserError(_('The uploaded file is empty.'))
        if len(raw_bytes) > 20 * 1024 * 1024:
            raise UserError(_('The file is too large (maximum 20 MB).'))
        for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
            try:
                return raw_bytes.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise UserError(_('Could not decode the file as text (tried UTF-8 and common fallback encodings).'))

    def _is_ambiguous(self, stamps, instance):
        """True when the candidate dates for one key could change the accounting
        outcome: different Cairo calendar month, or opposite sides of the Cut-Off.

        A key with dates that differ only in time-of-day within the exact same
        Cairo day (or more broadly the same month and the same side of the
        Cut-Off) is NOT ambiguous for accounting purposes -- every candidate
        produces the identical journal entry, so picking any one of them
        (the earliest, for a stable, reproducible result) is safe.
        """
        if len(stamps) <= 1:
            return False
        tz = ZoneInfo(instance.company_id.partner_id.tz or 'Africa/Cairo')
        cutoff = instance.settlement_accounting_cutoff_date
        months = set()
        sides = set()
        for stamp in stamps:
            local_date = stamp.replace(tzinfo=timezone.utc).astimezone(tz).date()
            months.add((local_date.year, local_date.month))
            if instance.settlement_use_transaction_date and cutoff:
                sides.add(local_date < cutoff)
        if len(months) > 1:
            return True
        if instance.settlement_use_transaction_date and cutoff and len(sides) > 1:
            return True
        return False

    def action_import(self):
        self.ensure_one()
        self._check_manager_access()
        raw = self._decode_file()
        instance = self.instance_id
        dates = defaultdict(list)
        bad_dates = assumed = rows_used = 0
        for row in self._read_rows(raw):
            kind = row['type'].strip().lower()
            if kind not in ('order', 'refund') or not row['order id'] or not row['settlement id']:
                continue
            try:
                stamp, was_assumed = parse_date_range_stamp(row['date/time'])
            except ValueError:
                bad_dates += 1
                continue
            if not stamp:
                bad_dates += 1
                continue
            assumed += 1 if was_assumed else 0
            rows_used += 1
            # Business key: Settlement ID + transaction type + Amazon Order ID + SKU --
            # matched against the same four fields on each settlement line, scoped to
            # THIS instance only (see action_import's own line search below), so the
            # same settlement id under a different company/instance is never touched.
            dates[(row['settlement id'], kind, row['order id'], row['sku'])].append(stamp)
        if not rows_used:
            raise UserError(_('No Order/Refund rows with a readable date were found.'))

        settlement_ids = sorted({key[0] for key in dates})
        # Scoped to this instance: the same settlement id can legitimately exist
        # under a different (e.g. archived) instance/company, and must never be
        # touched by an upload made for this instance.
        lines = self.env['amazon.settlement.report.line'].sudo().search([
            ('instance_id', '=', instance.id),
            ('report_id.settlement_id', 'in', settlement_ids),
            ('active', '=', True),
        ])
        matched = skipped = unmatched = ambiguous = 0
        for line in lines:
            if not line._needs_transaction_date():
                continue
            key = (
                line.report_id.settlement_id, (line.transaction_type or '').strip().lower(),
                line.amazon_order_id or line.order_id_ref, line.sku or '',
            )
            stamps = dates.get(key)
            if not stamps:
                unmatched += 1
                continue
            if line.report_id._all_moves():
                # Repeated uploads are idempotent for everything else; a line
                # already inside an accounting entry is the one exception --
                # never retroactively redate a line a journal entry was built from.
                skipped += 1
                continue
            if self._is_ambiguous(stamps, instance):
                ambiguous += 1
                continue
            line.transaction_date = min(stamps)
            matched += 1
        note = _(
            'Rows used: %(rows)s. Lines matched and dated: %(matched)s. '
            'Order/refund lines with no matching date-range row: %(unmatched)s. '
            'Skipped (already inside an accounting entry): %(skipped)s. '
            'Ambiguous (multiple candidate dates that would change the accounting month or '
            'Cut-Off side -- left for manual review, no date assigned): %(ambiguous)s. '
            'Unreadable date/time values: %(bad)s. '
            'Dates with no recognizable time zone, assumed UTC: %(assumed)s.',
            rows=rows_used, matched=matched, unmatched=unmatched, skipped=skipped,
            ambiguous=ambiguous, bad=bad_dates, assumed=assumed,
        )
        if hasattr(instance, 'message_post'):
            instance.message_post(body=note)
        self.result_note = note
        return {
            'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id,
            'view_mode': 'form', 'target': 'new', 'name': _('Date Range Report Imported'),
        }


class AmazonInstanceDateRange(models.Model):
    _inherit = 'amazon.instance'

    def action_open_date_range_upload_wizard(self):
        self.ensure_one()
        self._check_amazon_manager_access()
        wizard = self.env['amazon.date.range.upload.wizard'].create({'instance_id': self.id})
        return {
            'type': 'ir.actions.act_window', 'res_model': wizard._name,
            'res_id': wizard.id, 'view_mode': 'form', 'target': 'new',
            'name': _('Upload Date Range Report'),
        }
