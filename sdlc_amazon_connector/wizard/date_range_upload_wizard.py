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

    @api.model
    def _money(self, text):
        """Parse an Amazon report money/quantity cell, or None when absent.

        None and 0.0 must stay distinguishable: an absent column carries no
        evidence and may never be used to match, while a genuine 0.00 is
        evidence like any other.
        """
        value = str(text or '').strip().replace(',', '')
        if not value:
            return None
        negative = value.startswith('(') and value.endswith(')')
        if negative:
            value = value[1:-1]
        value = re.sub(r'[^\d.\-]', '', value)
        if not value or value in ('-', '.', '-.'):
            return None
        try:
            amount = float(value)
        except ValueError:
            return None
        return -amount if negative else amount

    @api.model
    def _event_evidence(self, row):
        """Monetary evidence for one Date Range row.

        AMAZON-V9 §1. A Date Range report states ONE ROW PER EVENT, already
        netted across that event's components, while a settlement states the
        same event as several lines sharing an adjustment id. So the row's
        own component columns are the evidence, and `total` is the strongest
        of them because it is the only figure that reflects every component
        at once.

        That is exactly what the V8 implementation lacked: it compared only
        `product sales`, which is identical (-144.50) for both refund events
        of order 403-8046855-8053902, so it could never separate them. Their
        totals (-124.73 and -128.69) differ, because only one of the two
        carries a RefundCommission.

        Columns are read when present and simply absent otherwise, so a
        trimmed or older export still imports -- it just has less to
        disambiguate with.
        """
        return {
            'total': self._money(row.get('total')),
            'sales': self._money(row.get('product sales')),
            'shipping': self._money(row.get('shipping credits')),
            'promo': self._money(row.get('promotional rebates')),
            'selling_fees': self._money(row.get('selling fees')),
            'fba_fees': self._money(row.get('fba fees')),
            'other_fees': self._money(row.get('other transaction fees')),
            'other': self._money(row.get('other')),
            'quantity': self._money(row.get('quantity')),
        }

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

    @api.model
    def _settlement_event_key(self, line):
        """The identifier of the real Amazon event a settlement line belongs to.

        AMAZON-V9 §1. A refund event is several settlement lines (principal,
        commission, refund commission, COD, shipping, chargeback) that must
        be dated together, and Amazon already states which event each line
        belongs to -- the strongest identifier first:

        1. ``adjustment_id`` -- present on refund/adjustment lines and unique
           per event. This is what makes two otherwise identical refunds for
           the same order and SKU separable at all.
        2. ``shipment_id`` -- present on order lines of the same shipment.
        3. Order/SKU plus the posted timestamp -- the fallback when Amazon
           supplied neither, where lines posted at the same instant for the
           same order and SKU are the same event.

        Deliberately NOT keyed on the amount: two components of one event
        have different amounts, and two events can share one.
        """
        if line.adjustment_id:
            return ('adj', line.adjustment_id)
        if line.shipment_id:
            return ('shp', line.shipment_id)
        return (
            'ord',
            line.amazon_order_id or line.order_id_ref or '',
            line.sku or '',
            (line.transaction_type or '').strip().lower(),
            str(line.posted_date_time or line.posted_date or ''),
        )

    @api.model
    def _settlement_event_evidence(self, lines):
        """Monetary evidence for one settlement-side event, in the shape the
        Date Range row states it.

        `total` is the plain sum of every component, which is what a Date
        Range row's own `total` column reports for the same event. The
        component figures are kept as a weaker fallback for reports that do
        not carry a total column.
        """
        def summed(predicate):
            return sum(
                line.amount for line in lines
                if predicate((line.amount_type or '').strip().lower(),
                             (line.amount_description or '').strip().lower())
            )

        is_price = lambda group, detail: 'itemprice' in group.replace(' ', '')
        return {
            'total': sum(line.amount for line in lines),
            'sales': summed(lambda g, d: is_price(g, d) and d == 'principal'),
            'shipping': summed(lambda g, d: is_price(g, d) and d == 'shipping'),
            'cod': summed(lambda g, d: is_price(g, d) and d == 'cod'),
            'refund_commission': summed(lambda g, d: d == 'refundcommission'),
        }

    @api.model
    def _evidence_tiers(self):
        """Comparable (settlement key, Date Range key) pairs, strongest first.

        Strongest means "reflects the most components", since an event is
        only distinguishable from its sibling by a component they do not
        share. Event total comes first because it is the only figure that
        includes every component; product sales comes last because two
        partial refunds of the same item routinely share it -- which is the
        exact case that defeated the previous implementation.
        """
        return [
            ('total', 'total'),
            ('shipping', 'shipping'),
            ('sales', 'sales'),
        ]

    def _candidate_events(self, settlement_evidence, report_events, currency):
        """Date Range events whose evidence agrees with this settlement event.

        Returns (candidates, tier) using the strongest tier that both sides
        actually carry and that yields any agreement at all; `tier` is None
        when no tier was comparable, which is reported as missing evidence
        rather than treated as a match.
        """
        for settlement_key, report_key in self._evidence_tiers():
            settlement_value = settlement_evidence.get(settlement_key)
            if settlement_value is None:
                continue
            comparable = [
                event for event in report_events
                if event['evidence'].get(report_key) is not None
            ]
            if not comparable:
                continue
            agreeing = [
                event for event in comparable
                if currency.compare_amounts(
                    event['evidence'][report_key], settlement_value) == 0
            ]
            if agreeing:
                return agreeing, settlement_key
        return [], None

    def _assign_events(self, settlement_events, report_events, instance):
        """Deterministic one-to-one assignment of settlement events to Date
        Range events.

        Returns (resolved, unresolved) where resolved maps a settlement event
        key to its chosen Date Range event.

        Two rules make this safe:

        * A Date Range event is consumed by at most one settlement event. Two
          distinct real events must never collapse onto one date just because
          their evidence happens to agree.
        * An assignment is only made when it is forced -- the settlement event
          has exactly one candidate left. Resolution repeats while anything
          was forced, so one certain assignment can make the next certain.
          Whatever remains genuinely ambiguous is handed to manual review
          rather than guessed, and never resolved by row order or by taking
          the earliest date.
        """
        currency = instance.company_id.currency_id
        candidates = {}
        for key, event in settlement_events.items():
            found, tier = self._candidate_events(
                event['evidence'], report_events, currency)
            candidates[key] = {'events': found, 'tier': tier}

        resolved = {}
        taken = set()
        progressed = True
        while progressed:
            progressed = False
            pending = {}
            for key, info in candidates.items():
                if key in resolved:
                    continue
                pending[key] = [
                    event for event in info['events'] if id(event) not in taken
                ]
            # A single remaining candidate is only FORCED if no other
            # unresolved event is also down to that same one. Where two
            # events compete for one Date Range row, neither may take it:
            # handing it to whichever happened to be iterated first would
            # decide by dictionary order, which is exactly the kind of guess
            # this matcher exists to avoid. Both go to manual review instead.
            contested = set()
            singles = [
                (key, options[0]) for key, options in pending.items()
                if len(options) == 1
            ]
            for index, (key, event) in enumerate(singles):
                for other_key, other_event in singles[index + 1:]:
                    if id(event) == id(other_event):
                        contested.add(id(event))
            for key, event in singles:
                if id(event) in contested:
                    continue
                resolved[key] = event
                taken.add(id(event))
                progressed = True

            if progressed:
                continue
            # Nothing is forced any more. An event whose remaining candidates
            # are all ACCOUNTING-EQUIVALENT -- same Cairo month, same side of
            # the Cut-Off -- is still safe to settle: every candidate produces
            # the identical journal entry, so there is nothing for a person to
            # decide and sending it to review would be pure busywork that also
            # blocks journal generation. The earliest is taken for a stable,
            # reproducible result. This is NOT "silently choosing the earliest
            # timestamp": where the candidates would change the accounting
            # outcome, _is_ambiguous says so and the event goes to review
            # untouched (the V7 rule, preserved deliberately).
            for key, options in pending.items():
                if key in resolved or len(options) < 2:
                    continue
                if self._is_ambiguous([o['stamp'] for o in options], instance):
                    continue
                chosen = min(options, key=lambda option: option['stamp'])
                resolved[key] = chosen
                taken.add(id(chosen))
                progressed = True
                break

        # AMAZON-V9.1: a multi-quantity shipment is ONE settlement event but
        # SEVERAL Date Range rows (one per unit), so no single row ever equals
        # the event total and the evidence tiers find no candidate. When
        # nothing at all could be compared, and EVERY Date Range row for this
        # order/SKU falls in the same Cairo month and on the same side of the
        # Cut-Off, any of them yields the identical journal entry, so the
        # earliest is taken. If the rows differ in accounting outcome the
        # event stays unresolved and goes to manual review.
        all_stamps = [event['stamp'] for event in report_events]
        if all_stamps and not self._is_ambiguous(all_stamps, instance):
            for key, info in candidates.items():
                if key not in resolved and not info['events']:
                    resolved[key] = min(report_events, key=lambda e: e['stamp'])

        unresolved = {}
        for key, info in candidates.items():
            if key in resolved:
                continue
            remaining = [
                event for event in info['events'] if id(event) not in taken
            ]
            unresolved[key] = {
                'candidates': remaining or info['events'],
                'tier': info['tier'],
            }
        return resolved, unresolved

    def _record_review(self, settlement, event, reason, candidates, tier):
        """Create or refresh the manual-review record for one unresolved event."""
        Review = self.env['amazon.transaction.date.review'].sudo()
        lines = event['lines']
        first = lines[:1]
        note_rows = []
        for candidate in candidates:
            evidence = candidate['evidence']
            shown = ', '.join(
                '%s=%s' % (name, value)
                for name, value in sorted(evidence.items()) if value is not None
            )
            note_rows.append('%s  |  %s' % (candidate['stamp'], shown or _('no figures')))
        values = {
            'settlement_id': settlement.id,
            'instance_id': settlement.instance_id.id,
            'company_id': settlement.company_id.id,
            'event_key': repr(event['key']),
            'adjustment_id': first.adjustment_id or False,
            'shipment_id': first.shipment_id or False,
            'amazon_order_id': first.amazon_order_id or first.order_id_ref or False,
            'sku': first.sku or False,
            'transaction_type': first.transaction_type or False,
            'line_ids': [(6, 0, lines.ids)],
            'currency_id': settlement.currency_id.id,
            'event_total': event['evidence']['total'],
            'event_sales': event['evidence']['sales'],
            'event_shipping': event['evidence']['shipping'],
            'event_cod': event['evidence']['cod'],
            'event_refund_commission': event['evidence']['refund_commission'],
            'candidate_note': '\n'.join(note_rows) or _('No candidate date was offered.'),
            'evidence_tier': tier or False,
            'reason': reason,
            'previous_date': first.transaction_date or False,
        }
        existing = Review.search([
            ('settlement_id', '=', settlement.id),
            ('event_key', '=', values['event_key']),
        ], limit=1)
        if existing:
            if existing.state == 'resolved':
                # A later upload must not silently reopen a decision a person
                # already took and justified; it is reported instead.
                return False
            existing.write(values)
            return existing
        return Review.create(values)

    def action_import(self):
        self.ensure_one()
        self._check_manager_access()
        raw = self._decode_file()
        instance = self.instance_id
        currency = instance.company_id.currency_id
        report_events = defaultdict(list)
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
            # One Date Range row IS one Amazon event, already netted across
            # its components -- which is why the settlement side has to be
            # grouped into events before the two can be compared at all.
            report_events[(row['settlement id'], kind, row['order id'], row['sku'])].append({
                'stamp': stamp, 'evidence': self._event_evidence(row),
            })
        if not rows_used:
            raise UserError(_('No Order/Refund rows with a readable date were found.'))

        settlement_ids = sorted({key[0] for key in report_events})
        # Scoped to this instance: the same settlement id can legitimately exist
        # under a different (e.g. archived) instance/company, and must never be
        # touched by an upload made for this instance.
        lines = self.env['amazon.settlement.report.line'].sudo().search([
            ('instance_id', '=', instance.id),
            ('report_id.settlement_id', 'in', settlement_ids),
            ('active', '=', True),
        ])

        # Group the settlement side into real events before matching.
        empty = self.env['amazon.settlement.report.line'].sudo()
        buckets = defaultdict(lambda: defaultdict(lambda: empty))
        unmatched = skipped = 0
        for line in lines:
            if not line._needs_transaction_date():
                continue
            bucket_key = (
                line.report_id.settlement_id, (line.transaction_type or '').strip().lower(),
                line.amazon_order_id or line.order_id_ref, line.sku or '',
            )
            if bucket_key not in report_events:
                unmatched += 1
                continue
            buckets[bucket_key][self._settlement_event_key(line)] |= line

        matched = ambiguous = conflicts = reviews_open = event_matched = 0
        for bucket_key, events_by_key in buckets.items():
            settlement = self.env['amazon.settlement.report'].sudo().search([
                ('instance_id', '=', instance.id),
                ('settlement_id', '=', bucket_key[0]),
            ], limit=1)
            if not settlement:
                continue
            if settlement._all_moves():
                # Repeated uploads are idempotent for everything else; an event
                # already inside an accounting entry is the one exception --
                # never retroactively redate what a journal entry was built from.
                skipped += sum(len(lines) for lines in events_by_key.values())
                continue
            settlement_events = {
                key: {'key': key, 'lines': event_lines,
                      'evidence': self._settlement_event_evidence(event_lines)}
                for key, event_lines in events_by_key.items()
            }
            candidates = report_events[bucket_key]
            resolved, unresolved = self._assign_events(
                settlement_events, candidates, instance)

            for key, chosen in resolved.items():
                event = settlement_events[key]
                event_lines = event['lines']
                stamp = chosen['stamp']
                stored = event_lines[:1].transaction_date
                if stored and stored != stamp and self._is_ambiguous(
                    [stored, stamp], instance
                ):
                    # A stored date is not proof of correctness -- the reported
                    # 245.22 misallocation came from dates stored by an earlier,
                    # weaker matcher. Where the new evidence disagrees in a way
                    # that would move the amount to another accounting month,
                    # the disagreement is surfaced rather than either value
                    # being silently trusted.
                    self._record_review(
                        settlement, event, 'conflict', [chosen] + [
                            {'stamp': stored, 'evidence': {}},
                        ], 'stored-vs-uploaded')
                    conflicts += 1
                    reviews_open += 1
                    continue
                # .sudo() deliberately: transaction_date is guarded against
                # direct writes even by an Amazon Manager, and this wizard's
                # own internal write is the one sanctioned path.
                event_lines.sudo().write({'transaction_date': stamp})
                matched += len(event_lines)
                if len(candidates) > 1:
                    event_matched += 1

            for key, info in unresolved.items():
                event = settlement_events[key]
                reason = (
                    'no_candidate' if not info['candidates']
                    else 'no_evidence' if not info['tier']
                    else 'ambiguous'
                )
                if self._record_review(
                    settlement, event, reason, info['candidates'], info['tier'],
                ):
                    reviews_open += 1
                ambiguous += len(event['lines'])

        note = _(
            'Rows used: %(rows)s. Lines matched and dated: %(matched)s. '
            'Order/refund lines with no matching date-range row: %(unmatched)s. '
            'Skipped (settlement already has an accounting entry): %(skipped)s. '
            'Ambiguous or unresolved lines left for manual review: '
            '%(ambiguous)s, in %(reviews)s event(s). '
            'Of those, %(conflicts)s disagree with a date already stored. '
            'Events separated from a sibling event by their own monetary '
            'evidence: %(event_matched)s. '
            'Unreadable date/time values: %(bad)s. '
            'Dates with no recognizable time zone, assumed UTC: %(assumed)s.',
            rows=rows_used, matched=matched, unmatched=unmatched, skipped=skipped,
            ambiguous=ambiguous, reviews=reviews_open, conflicts=conflicts,
            event_matched=event_matched, bad=bad_dates, assumed=assumed,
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
