import base64
import hashlib
import io
from datetime import date

from odoo import Command, api, fields, models
from odoo.exceptions import UserError

SHEET_NAMES = ('القيد لأودو', 'أرصدة أول المدة')
SKIP_STATUS = ('مفيش رصيد', 'no balance', 'none')


class SdlcOpeningImportLog(models.Model):
    _name = 'sdlc.opening.import.log'
    _description = 'Opening Entry Import Log'
    _order = 'id desc'

    company_id = fields.Many2one('res.company', required=True, readonly=True)
    file_hash = fields.Char(required=True, readonly=True)
    filename = fields.Char(readonly=True)
    move_id = fields.Many2one('account.move', readonly=True, ondelete='set null')
    note = fields.Text(readonly=True)

    _sql_unique_hash = models.Constraint(
        'unique(company_id, file_hash)',
        'This opening entry file was already imported for this company.',
    )


class SdlcOpeningImport(models.TransientModel):
    _name = 'sdlc.opening.import'
    _description = 'Import Opening Entry (Draft)'

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    journal_id = fields.Many2one(
        'account.journal', required=True,
        domain="[('type', '=', 'general'), ('company_id', '=', company_id)]")
    date = fields.Date(required=True, default=date(2026, 12, 31))
    difference_account_id = fields.Many2one(
        'account.account', string='Difference Account (temporary)',
        domain="[('company_ids', 'in', company_id)]",
        help="Only used while the file is incomplete: the difference goes on this "
             "clearly temporary account in the DRAFT entry. Equity accounts are refused, "
             "so a difference is never hidden in retained earnings.")
    default_partner_id = fields.Many2one(
        'res.partner', string='Default Partner',
        help="Used for receivable/payable lines whose partner cell is empty "
             "(e.g. the company itself as vendor for accrued expenses).")
    file = fields.Binary(string='Excel file', required=True)
    filename = fields.Char()
    result = fields.Text(readonly=True)

    # ------------------------------------------------------------------
    @staticmethod
    def _num(value):
        if value in (None, ''):
            return None
        try:
            return round(float(str(value).replace(',', '').strip()), 2)
        except ValueError:
            raise UserError("Not a number: %r" % (value,))

    def _read_rows(self, raw):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        except Exception as exc:
            raise UserError("The file is not a valid .xlsx workbook (%s)." % exc)
        sheet = next((wb[n] for n in SHEET_NAMES if n in wb.sheetnames), None)
        if sheet is None:
            raise UserError("No sheet named %s was found." % " or ".join(SHEET_NAMES))
        rows = list(sheet.iter_rows(values_only=True))
        header_idx = col = None
        for i, row in enumerate(rows):
            cells = [str(c or '').strip() for c in row]
            if any('كود' in c or c.lower() in ('code', 'account_code') for c in cells) and \
                    any(c in ('مدين', 'debit') or c.lower() == 'debit' for c in cells):
                header_idx = i
                col = {}
                for j, c in enumerate(cells):
                    low = c.lower()
                    if 'كود' in c or low in ('code', 'account_code'):
                        col['code'] = j
                    elif low in ('name', 'label') or c == 'البيان':
                        col['label'] = j
                    elif low == 'date_maturity':
                        col['maturity'] = j
                    elif c == 'مدين' or low == 'debit':
                        col['debit'] = j
                    elif c == 'دائن' or low == 'credit':
                        col['credit'] = j
                    elif 'الحالة' in c or low == 'status':
                        col['status'] = j
                    elif 'الشريك' in c or low == 'partner':
                        col['partner'] = j
                break
        if header_idx is None or 'credit' not in col:
            raise UserError("Header row (code / debit / credit) was not found.")
        data = []
        for row in rows[header_idx + 1:]:
            code = str(row[col['code']] or '').strip() if col['code'] < len(row) else ''
            if code.endswith('.0'):
                code = code[:-2]
            if not code.isdigit():
                continue
            get = lambda k: (row[col[k]] if k in col and col[k] < len(row) else None)
            data.append({
                'code': code, 'debit': self._num(get('debit')), 'credit': self._num(get('credit')),
                'status': str(get('status') or '').strip(),
                'partner': str(get('partner') or '').strip(),
                'label': str(get('label') or '').strip(),
            })
        return data

    def action_import(self):
        self.ensure_one()
        if not self.env.user.has_group('account.group_account_manager'):
            raise UserError("Only accounting managers can import the opening entry.")
        raw = base64.b64decode(self.file)
        digest = hashlib.sha256(raw).hexdigest()
        Log = self.env['sdlc.opening.import.log'].sudo()
        if Log.search_count([('company_id', '=', self.company_id.id), ('file_hash', '=', digest)]):
            raise UserError("This file was already imported for %s. The same opening entry "
                            "is never imported twice." % self.company_id.name)
        active_logs = Log.search([('company_id', '=', self.company_id.id)]).filtered(
            lambda l: l.move_id and l.move_id.state != 'cancel')
        if active_logs:
            raise UserError("An opening entry from a previous import still exists (%s). Delete or "
                            "cancel that draft first, so the same opening is never entered twice."
                            % active_logs[0].move_id.display_name)
        data = self._read_rows(raw)
        Account = self.env['account.account'].with_company(self.company_id)
        accounts = {a.code: a for a in Account.search([('company_ids', 'in', self.company_id.id)])}
        lines, missing, skipped, unknown = [], [], [], []
        total_debit = total_credit = 0.0
        for rec in data:
            if rec['status'].lower() in SKIP_STATUS:
                skipped.append(rec['code'])
                continue
            if rec['debit'] is None and rec['credit'] is None:
                missing.append(rec['code'])  # empty means missing, not zero
                continue
            account = accounts.get(rec['code'])
            if not account:
                unknown.append(rec['code'])
                continue
            debit, credit = rec['debit'] or 0.0, rec['credit'] or 0.0
            if debit < 0 or credit < 0 or (debit and credit):
                raise UserError("Account %s: enter one positive amount, in debit or credit." % rec['code'])
            if not (debit or credit):
                skipped.append(rec['code'])
                continue
            partner = self.env['res.partner']
            if rec['partner']:
                partner = self.env['res.partner'].search([('name', '=', rec['partner'])], limit=1)
                if not partner:
                    raise UserError("Account %s: partner %r does not exist." % (rec['code'], rec['partner']))
            if not partner and self.default_partner_id and \
                    account.account_type in ('asset_receivable', 'liability_payable'):
                partner = self.default_partner_id
            lines.append(Command.create({
                'account_id': account.id, 'partner_id': partner.id or False,
                'name': rec['label'] or 'Opening balance', 'debit': debit, 'credit': credit,
            }))
            total_debit += debit
            total_credit += credit
        if unknown:
            raise UserError("Account codes not found in %s: %s. Nothing was imported."
                            % (self.company_id.name, ', '.join(unknown)))
        if not lines:
            raise UserError("The file has no amounts to import.")
        diff = round(total_debit - total_credit, 2)
        if diff:
            plug = self.difference_account_id
            if not plug:
                raise UserError("The file is not balanced: debit %.2f, credit %.2f, difference %.2f. "
                                "Nothing was imported. Choose a temporary Difference Account to import "
                                "it as a draft anyway." % (total_debit, total_credit, diff))
            if plug.account_type in ('equity', 'equity_unaffected'):
                raise UserError("The difference may not be placed on an equity account (%s)." % plug.display_name)
            lines.append(Command.create({
                'account_id': plug.id, 'name': 'Opening difference (temporary, to be cleared)',
                'debit': -diff if diff < 0 else 0.0, 'credit': diff if diff > 0 else 0.0,
            }))
        move = self.env['account.move'].with_company(self.company_id).create({
            'move_type': 'entry', 'journal_id': self.journal_id.id, 'date': self.date,
            'ref': 'Opening entry %s' % self.date, 'company_id': self.company_id.id,
            'line_ids': lines,
        })
        note = "Draft entry %s. Lines: %d. Debit %.2f / Credit %.2f. Difference %.2f. " \
               "Empty (missing) accounts: %s. Skipped: %s." % (
                   move.name or move.id, len(lines), total_debit, total_credit, diff,
                   ', '.join(missing) or '-', ', '.join(skipped) or '-')
        Log.create({'company_id': self.company_id.id, 'file_hash': digest,
                    'filename': self.filename, 'move_id': move.id, 'note': note})
        self.result = note
        return {
            'type': 'ir.actions.act_window', 'res_model': 'account.move',
            'res_id': move.id, 'view_mode': 'form', 'target': 'current',
        }
