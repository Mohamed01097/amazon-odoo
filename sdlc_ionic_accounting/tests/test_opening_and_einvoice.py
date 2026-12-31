import base64
import io
from datetime import date

import openpyxl

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon


def _xlsx(rows, sheet='القيد لأودو'):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append([])
    ws.append(['كود الحساب', 'الرصيد', 'مدين', 'دائن', 'تجيبه منين', 'خد بالك', 'الحالة'])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue())


@tagged('post_install', '-at_install', 'sdlc_ionic')
class TestOpeningImport(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data['company']
        cls.journal = cls.company_data['default_journal_misc']
        cls.bank = cls.company_data['default_account_assets']
        cls.cap = cls.company_data['default_account_payable']
        cls.other = cls.company_data['default_account_expense']

    def _wizard(self, rows, plug=None):
        return self.env['sdlc.opening.import'].with_company(self.company).create({
            'company_id': self.company.id, 'journal_id': self.journal.id,
            'date': date(2026, 12, 31), 'file': _xlsx(rows), 'filename': 'x.xlsx',
            'difference_account_id': plug.id if plug else False,
        })

    def test_01_draft_entry_with_missing_and_difference(self):
        rows = [
            [self.bank.code, 'bank', 1000, None, '', '', 'مبدئي'],
            [self.cap.code, 'capital', None, 900, '', '', 'مبدئي'],
            [self.other.code, 'empty', None, None, '', '', ''],
        ]
        with self.assertRaises(UserError):  # unbalanced without a temporary account
            self._wizard(rows).action_import()
        w = self._wizard(rows, plug=self.other)
        action = w.action_import()
        move = self.env['account.move'].browse(action['res_id'])
        self.assertEqual(move.state, 'draft')
        self.assertEqual(move.date, date(2026, 12, 31))
        self.assertEqual(len(move.line_ids), 3)
        self.assertIn('Difference 100.00', w.result)
        self.assertIn(self.other.code, w.result)  # reported missing, not zero
        equity = self.env['account.account'].search([('account_type', '=', 'equity'), ('company_ids', 'in', self.company.id)], limit=1) \
            or self.env['account.account'].create({'name': 'Eq', 'code': '3999', 'account_type': 'equity'})
        self.assertFalse(move.line_ids.mapped('tax_ids'))
        move.unlink()
        with self.assertRaises(UserError):  # equity may not hide the difference
            self._wizard(rows, plug=equity).action_import()

    def test_02_same_file_is_refused(self):
        rows = [[self.bank.code, 'b', 50, None, '', '', ''], [self.cap.code, 'c', None, 50, '', '', '']]
        self._wizard(rows).action_import()
        with self.assertRaises(UserError):
            self._wizard(rows).action_import()
        rows2 = [[self.bank.code, 'b', 60, None, '', '', ''], [self.cap.code, 'c', None, 60, '', '', '']]
        with self.assertRaises(UserError):  # a live opening draft already exists
            self._wizard(rows2).action_import()

    def test_03_unknown_code_imports_nothing(self):
        before = self.env['account.move'].search_count([])
        with self.assertRaises(UserError):
            self._wizard([[self.bank.code, 'b', 10, None, '', '', ''], ['9999999', 'x', None, 10, '', '', '']]).action_import()
        self.assertEqual(self.env['account.move'].search_count([]), before)

    def test_04_no_balance_status_is_skipped(self):
        rows = [[self.bank.code, 'b', 70, None, '', '', ''], [self.cap.code, 'c', None, 70, '', '', ''],
                [self.other.code, 'e', 5, None, '', '', 'مفيش رصيد']]
        w = self._wizard(rows)
        move = self.env['account.move'].browse(w.action_import()['res_id'])
        self.assertEqual(len(move.line_ids), 2)

    def test_06_account_code_headers_and_default_partner(self):
        import openpyxl, io, base64
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'القيد لأودو'
        ws.append(['account_code', 'اسم الحساب', 'partner', 'name', 'date_maturity', 'debit', 'credit', 'الحالة (لا تُستورد)'])
        ws.append([self.bank.code, 'bank', None, 'رصيد افتتاحي', None, 40, 0, 'معتمد'])
        ws.append([self.cap.code, 'pay', None, 'رصيد افتتاحي', None, 0, 40, 'معتمد'])
        buf = io.BytesIO()
        wb.save(buf)
        w = self.env['sdlc.opening.import'].with_company(self.company).create({
            'company_id': self.company.id, 'journal_id': self.journal.id,
            'file': base64.b64encode(buf.getvalue()), 'filename': 'z.xlsx',
            'default_partner_id': self.company.partner_id.id})
        move = self.env['account.move'].browse(w.action_import()['res_id'])
        pay = move.line_ids.filtered(lambda l: l.account_id == self.cap)
        self.assertEqual(pay.partner_id, self.company.partner_id)
        self.assertEqual(pay.name, 'رصيد افتتاحي')

    def test_05_original_v7_sheet_name_is_read(self):
        wb = _xlsx([[self.bank.code, 'b', 1, None, '', '', ''], [self.cap.code, 'c', None, 1, '', '', '']],
                   sheet='أرصدة أول المدة')
        w = self.env['sdlc.opening.import'].with_company(self.company).create({
            'company_id': self.company.id, 'journal_id': self.journal.id, 'file': wb, 'filename': 'y.xlsx'})
        self.assertTrue(w.action_import()['res_id'])


@tagged('post_install', '-at_install', 'sdlc_ionic')
class TestEInvoiceTax(AccountTestInvoicingCommon):

    def _bill(self, partner):
        tax = self.env['account.tax'].search([('type_tax_use', '=', 'purchase'), ('company_id', '=', self.env.company.id)], limit=1)
        self.p14 = self.env['account.tax'].create({
            'name': 'P14-EXC test', 'type_tax_use': 'purchase', 'amount_type': 'percent', 'amount': 14.0,
            'company_id': self.env.company.id})
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': partner.id, 'invoice_date': '2027-01-05',
            'invoice_line_ids': [(0, 0, {'name': 'x', 'quantity': 1, 'price_unit': 1000})],
        })
        return bill

    def test_vendor_without_einvoice_has_no_tax(self):
        partner = self.env['res.partner'].create({'name': 'No einv'})
        bill = self._bill(partner)
        self.assertFalse(bill.invoice_line_ids.tax_ids)
        self.assertEqual(bill.amount_total, 1000)

    def test_vendor_with_einvoice_gets_14(self):
        partner = self.env['res.partner'].create({'name': 'With einv', 'sdlc_issues_einvoice': True})
        bill = self._bill(partner)
        self.assertEqual(bill.invoice_line_ids.tax_ids.amount, 14.0)
        self.assertEqual(bill.amount_total, 1140)

    def test_accountant_can_override_per_bill(self):
        partner = self.env['res.partner'].create({'name': 'Override', 'sdlc_issues_einvoice': True})
        bill = self._bill(partner)
        bill.invoice_line_ids.tax_ids = False
        bill.invoice_line_ids.price_unit = 1000  # triggers no recompute of taxes
        self.assertFalse(bill.invoice_line_ids.tax_ids)
        self.assertTrue(partner.sdlc_issues_einvoice)
