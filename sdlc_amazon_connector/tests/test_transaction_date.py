"""AMAZON-V7: transaction-date settlement accounting, Date Range report upload,
and the associated safety requirements (ambiguous-date review, cross-company/
cross-instance isolation, RPC protection, posted-entry protection).

Deliberately diverges from the original V7 patch's wizard on one point: when a
matching key (settlement id, type, order id, SKU) has several different
candidate dates, this implementation does NOT always take the earliest one.
It only auto-assigns a date when every candidate would produce the identical
accounting outcome (same Cairo month, same side of the Cut-Off); otherwise the
line is left undated and reported as ambiguous, for manual review -- see
TestTransactionDateAmbiguity below. test_02 and its assertions are adapted
accordingly (wording of the result note, and the ambiguous counter).
"""
import base64
from datetime import datetime

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from ..wizard.date_range_upload_wizard import parse_date_range_stamp
from .test_patch_classification_fees_reserved import SETTLEMENT_HEADER, TestShippingAndFeeAccounts


def _file(settlement_id, rows):
    """rows: (transaction, amount_type, description, amount, order_id, sku, posted_date, posted_time)."""
    total = round(sum(row[3] for row in rows), 2)
    head = dict.fromkeys(SETTLEMENT_HEADER, '')
    head.update({
        'settlement-id': settlement_id, 'settlement-start-date': '2026-12-20T00:00:00+00:00',
        'settlement-end-date': '2027-01-04T23:59:59+00:00',
        'deposit-date': '2027-01-06T00:00:00+00:00', 'total-amount': '%.2f' % total, 'currency': 'EGP',
    })
    out = ['\t'.join(SETTLEMENT_HEADER), '\t'.join(head[k] for k in SETTLEMENT_HEADER)]
    for transaction, amount_type, description, amount, order_id, sku, day, stamp in rows:
        row = dict.fromkeys(SETTLEMENT_HEADER, '')
        row.update({
            'settlement-id': settlement_id, 'transaction-type': transaction,
            'amount-type': amount_type, 'amount-description': description,
            'amount': '%.2f' % amount, 'marketplace-name': 'Amazon.eg',
            'order-id': order_id, 'sku': sku, 'posted-date': day, 'posted-date-time': stamp,
        })
        out.append('\t'.join(row[k] for k in SETTLEMENT_HEADER))
    return '\n'.join(out) + '\n'


def _date_range_csv(rows):
    """rows: (date_time_text, settlement_id, type, order_id, sku, amount)."""
    header = (
        '"Includes Amazon Marketplace, Fulfillment by Amazon (FBA) transactions"\n'
        '"All amounts in EGP, unless specified"\n'
        'date/time,settlement id,type,order id,sku,description,quantity,marketplace,total\n'
    )
    body = ''.join(
        '%s,%s,%s,%s,%s,Item,1,amazon.eg,%.2f\n' % (dt, sid, typ, oid, sku, amt)
        for dt, sid, typ, oid, sku, amt in rows
    )
    return header + body


@tagged('post_install', '-at_install', 'amazon_transaction_date')
class TestTransactionDate(TestShippingAndFeeAccounts):

    def setUp(self):
        super().setUp()
        self.acc['carry'] = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720041', 'name': 'Patch carry', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'settlement_prices_include_tax': True, 'settlement_tax_rate': 14.0,
            'settlement_split_by_month': True, 'amazon_month_carry_account_id': self.acc['carry'].id,
            'settlement_use_transaction_date': True,
            'settlement_accounting_cutoff_date': fields.Date.from_string('2027-01-01'),
        })
        self.env.ref('sdlc_amazon_connector.group_amazon_manager').sudo().write(
            {'user_ids': [Command.link(self.env.user.id)]})
        # Released in January, but O1 was sold on 28 Dec (already in the opening balance).
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 114.00, 'O1', 'S1', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('Order', 'ItemFees', 'Commission', -15.00, 'O1', 'S1', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('Order', 'ItemPrice', 'Principal', 57.00, 'O2', 'S2', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('Order', 'ItemFees', 'Commission', -7.50, 'O2', 'S2', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('other-transaction', 'other-transaction', 'Storage Fee', -12.40, '', '',
             '2027-01-05', '2027-01-05T08:00:00+00:00'),
        ]

    def _import(self, sid, company=None):
        company = company or self.company
        result = self.env['amazon.settlement.report'].sudo().with_company(company).import_flat_file(
            self.instance, _file(sid, self.rows), {'reportId': 'R-' + sid})
        return result['settlements']

    def _upload_dates(self, sid, rows=None):
        csv_rows = rows or [
            ('"Dec 28, 2026 3:18:26 PM UTC"', sid, 'Order', 'O1', 'S1', 99.00),
            ('2 Jan 2027 10:00:00 AM UTC', sid, 'Order', 'O2', 'S2', 49.50),
            ('3 Jan 2027 10:00:00 AM UTC', sid, 'Service Fee', '', '', -5.00),
        ]
        wizard = self.env['amazon.date.range.upload.wizard'].with_company(self.company).create({
            'instance_id': self.instance.id, 'filename': 'dr.csv',
            'file': base64.b64encode(_date_range_csv(csv_rows).encode()),
        })
        wizard.action_import()
        return wizard

    def test_01_missing_transaction_date_blocks_entry(self):
        settlement = self._import('TXN-1')
        with self.assertRaises(UserError) as error:
            settlement.sudo().action_create_accounting_entry()
        self.assertIn('transaction date', str(error.exception))

    def test_02_date_range_dates_the_lines(self):
        settlement = self._import('TXN-2')
        wizard = self._upload_dates('TXN-2')
        self.assertIn('Lines matched and dated: 4', wizard.result_note)
        by_order = {l.amazon_order_id: l.transaction_date for l in settlement.line_ids if l.amazon_order_id}
        self.assertEqual(by_order['O1'], datetime(2026, 12, 28, 15, 18, 26))
        self.assertEqual(by_order['O2'], datetime(2027, 1, 2, 10, 0, 0))

    def test_03_pre_cutoff_lines_close_opening_balance_not_income(self):
        settlement = self._import('TXN-3')
        self._upload_dates('TXN-3')
        settlement.sudo().action_create_accounting_entry()
        moves = settlement._all_moves().sorted('date')
        self.assertEqual(len(moves), 2)
        self.assertEqual(str(moves[0].date), '2026-12-31')
        self.assertEqual(str(moves[1].date), '2027-01-05')
        all_lines = moves.line_ids
        revenue = sum(all_lines.filtered(lambda l: l.account_id == self.acc['sales']).mapped('credit'))
        self.assertAlmostEqual(revenue, 50.0)  # only O2: 57 / 1.14
        main_clearing = settlement.account_move_id.line_ids.filtered(
            lambda l: l.account_id == self.acc['clearing'])
        self.assertEqual(len(main_clearing), 1)
        self.assertAlmostEqual(main_clearing.debit - main_clearing.credit, settlement.reported_net_amount)
        opening = moves[0].line_ids.filtered(lambda l: l.account_id == self.acc['clearing'])
        self.assertAlmostEqual(opening.credit, 99.0)  # 114 - 15 of O1
        carry = all_lines.filtered(lambda l: l.account_id == self.acc['carry'])
        self.assertAlmostEqual(sum(carry.mapped('debit')) - sum(carry.mapped('credit')), 0.0)
        for move in moves:
            self.assertAlmostEqual(sum(move.line_ids.mapped('debit')), sum(move.line_ids.mapped('credit')))
        net_clearing = sum(all_lines.filtered(lambda l: l.account_id == self.acc['clearing']).mapped('balance'))
        self.assertAlmostEqual(net_clearing, settlement.reported_net_amount - 99.0)
        # The opening-closing entry is a full member of the settlement's move lifecycle.
        self.assertFalse(settlement._moves_all_posted())
        moves.action_post()
        settlement.invalidate_recordset()
        self.assertTrue(settlement._moves_all_posted())

    def test_03b_negative_pre_cutoff_amount_direction(self):
        """A net-NEGATIVE pre-cutoff amount (a refund, dated before the Cut-Off)
        must still balance, with debit/credit on the opening-closing entry
        correctly reversed from test_03's net-positive case."""
        self.rows = [
            ('Refund', 'ItemPrice', 'Principal', -114.00, 'O1', 'S1', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('Refund', 'ItemFees', 'Commission', 15.00, 'O1', 'S1', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('Order', 'ItemPrice', 'Principal', 57.00, 'O2', 'S2', '2027-01-05', '2027-01-05T08:00:00+00:00'),
            ('Order', 'ItemFees', 'Commission', -7.50, 'O2', 'S2', '2027-01-05', '2027-01-05T08:00:00+00:00'),
        ]
        settlement = self._import('TXN-3B')
        self._upload_dates('TXN-3B', rows=[
            ('"Dec 28, 2026 3:18:26 PM UTC"', 'TXN-3B', 'Refund', 'O1', 'S1', -99.00),
            ('2 Jan 2027 10:00:00 AM UTC', 'TXN-3B', 'Order', 'O2', 'S2', 49.50),
        ])
        settlement.sudo().action_create_accounting_entry()
        moves = settlement._all_moves().sorted('date')
        self.assertEqual(len(moves), 2)
        opening = moves[0].line_ids.filtered(lambda l: l.account_id == self.acc['clearing'])
        # Net pre-cutoff Amazon amount is -99 here (a refund, vs. test_03's
        # +99 order) -- the resulting Clearing debit/credit direction on the
        # opening-closing entry is exactly reversed: +99 here, -99 there.
        self.assertAlmostEqual(opening.debit - opening.credit, 99.0)
        for move in moves:
            self.assertAlmostEqual(sum(move.line_ids.mapped('debit')), sum(move.line_ids.mapped('credit')))
        carry = moves.line_ids.filtered(lambda l: l.account_id == self.acc['carry'])
        self.assertAlmostEqual(sum(carry.mapped('debit')) - sum(carry.mapped('credit')), 0.0)

    def test_04_everything_before_cutoff_is_blocked(self):
        self.instance.settlement_accounting_cutoff_date = fields.Date.from_string('2027-02-01')
        settlement = self._import('TXN-4')
        self._upload_dates('TXN-4')
        with self.assertRaises(UserError):
            settlement.sudo().action_create_accounting_entry()

    def test_05_flag_off_keeps_release_date_behaviour(self):
        self.instance.settlement_use_transaction_date = False
        self.instance.settlement_accounting_cutoff_date = fields.Date.from_string('2026-08-01')
        settlement = self._import('TXN-5')
        settlement.sudo().action_create_accounting_entry()
        self.assertEqual(len(settlement._all_moves()), 1)

    def test_06_timestamp_formats(self):
        cases = {
            'Dec 28, 2026 3:18:26 PM UTC': (datetime(2026, 12, 28, 15, 18, 26), False),
            '28 Dec 2026 3:18:26 PM UTC': (datetime(2026, 12, 28, 15, 18, 26), False),
            '30.11.2026 15:18:26 UTC': (datetime(2026, 11, 30, 15, 18, 26), False),
            'Dec 28, 2026 3:18:26 PM PST': (datetime(2026, 12, 28, 23, 18, 26), False),
            '2026-12-28T15:18:26+02:00': (datetime(2026, 12, 28, 13, 18, 26), False),
            '2026-12-28 15:18:26': (datetime(2026, 12, 28, 15, 18, 26), True),
        }
        for text, expected in cases.items():
            self.assertEqual(parse_date_range_stamp(text), expected, text)
        with self.assertRaises(ValueError):
            parse_date_range_stamp('not a date')

    def test_07_repeated_upload_is_idempotent(self):
        settlement = self._import('TXN-7')
        self._upload_dates('TXN-7')
        first = {l.id: l.transaction_date for l in settlement.line_ids}
        self._upload_dates('TXN-7')
        second = {l.id: l.transaction_date for l in settlement.line_ids}
        self.assertEqual(first, second)

    def test_08_missing_carry_account_blocks_pre_cutoff_entry(self):
        """Unsetting the Month Carry Account while "Account by Amazon
        Transaction Date" stays enabled is blocked immediately, at write
        time, by the instance's own constraint -- a stronger guarantee than
        the settlement-level check, which can then never actually be
        reached through a normal write."""
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.instance.amazon_month_carry_account_id = False
        # Disabling the feature at the same time is the only way to clear
        # the carry account -- and then no pre-Cut-Off treatment applies.
        self.instance.write({
            'settlement_use_transaction_date': False,
            'amazon_month_carry_account_id': False,
        })
        self.assertFalse(self.instance.settlement_use_transaction_date)

    def test_09_non_company_currency_settlement_blocked(self):
        usd = self.env['res.currency'].sudo().with_context(active_test=False).search(
            [('name', '=', 'USD')], limit=1)
        usd.active = True
        settlement = self._import('TXN-9')
        settlement.sudo().write({'currency_id': usd.id, 'currency_code': 'USD'})
        settlement.line_ids.sudo().write({'currency_id': usd.id, 'currency_code': 'USD'})
        self._upload_dates('TXN-9')
        with self.assertRaises(UserError) as error:
            settlement.sudo().action_create_accounting_entry()
        self.assertIn('company-currency', str(error.exception))

    def test_10_payout_registration_requires_every_move_posted(self):
        self.instance.write({
            'amazon_payout_bank_journal_id': self.env['account.journal'].sudo().with_company(
                self.company).create({
                    'name': 'Bank', 'code': 'BNKV7', 'type': 'bank', 'company_id': self.company.id,
                }).id,
        })
        settlement = self._import('TXN-10')
        self._upload_dates('TXN-10')
        settlement.sudo().action_create_accounting_entry()
        moves = settlement._all_moves().sorted('date')
        moves[-1].action_post()  # only the main entry, not the opening-closing one
        self.assertFalse(settlement._moves_all_posted())
        with self.assertRaises(UserError):
            settlement.action_register_payout()
        moves[0].action_post()
        settlement.invalidate_recordset()
        self.assertTrue(settlement._moves_all_posted())

    def test_11_refund_shipping_is_shipping(self):
        """A refunded shipping charge reverses shipping income, not a generic
        product refund -- 'refund' in transaction-type must not shadow the
        shipping-specific classification the way it previously did."""
        classify = self.env['amazon.settlement.report.line']._classify
        self.assertEqual(classify('Refund', 'ItemPrice', 'Shipping', False, -10.0)[0], 'shipping')
        self.assertEqual(classify('Refund', 'ItemPrice', 'Principal', False, -100.0)[0], 'refund')
        self.assertEqual(classify('Refund', 'Promotion', 'Shipping', False, 10.0)[0], 'promotion')


@tagged('post_install', '-at_install', 'amazon_transaction_date_ambiguity')
class TestTransactionDateAmbiguity(TestShippingAndFeeAccounts):
    """V7 proposed always taking the earliest date when one matching key has
    several different candidate dates. That is only safe when every candidate
    would produce the identical accounting outcome -- this is what is actually
    verified here, for the scenarios the task named explicitly: multiple
    partial refunds / repeated order items sharing one key, and dates that
    straddle the accounting Cut-Off or a month boundary.
    """

    def setUp(self):
        super().setUp()
        self.acc['carry'] = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '720042', 'name': 'Patch carry 2', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'settlement_use_transaction_date': True,
            'amazon_month_carry_account_id': self.acc['carry'].id,
            'settlement_accounting_cutoff_date': fields.Date.from_string('2027-01-01'),
        })
        self.env.ref('sdlc_amazon_connector.group_amazon_manager').sudo().write(
            {'user_ids': [Command.link(self.env.user.id)]})
        self.rows = [
            ('Refund', 'ItemPrice', 'Principal', -20.00, 'O1', 'S1', '2027-01-05', '2027-01-05T08:00:00+00:00'),
        ]

    def _import(self, sid):
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _file(sid, self.rows), {'reportId': 'R-' + sid})
        return result['settlements']

    def _upload(self, sid, rows):
        wizard = self.env['amazon.date.range.upload.wizard'].with_company(self.company).create({
            'instance_id': self.instance.id, 'filename': 'dr.csv',
            'file': base64.b64encode(_date_range_csv(rows).encode()),
        })
        wizard.action_import()
        return wizard

    def test_01_same_day_different_times_is_not_ambiguous(self):
        """Two candidate times on the same Cairo day, same side of the Cut-Off --
        any of them yields the identical accounting outcome, so this is safe
        to auto-assign (the earliest, for a stable result)."""
        settlement = self._import('AMBIG-1')
        wizard = self._upload('AMBIG-1', [
            ('2026-12-30T08:00:00+00:00', 'AMBIG-1', 'Refund', 'O1', 'S1', -20.00),
            ('2026-12-30T20:00:00+00:00', 'AMBIG-1', 'Refund', 'O1', 'S1', -20.00),
        ])
        self.assertIn('Ambiguous', wizard.result_note)
        self.assertIn('Lines matched and dated: 1', wizard.result_note)
        self.assertTrue(settlement.line_ids.transaction_date)

    def test_02_two_partial_refunds_spanning_the_cutoff_is_ambiguous(self):
        """Two genuinely different transaction dates for the SAME (settlement,
        type, order, SKU) key -- e.g. two partial refunds the coarse business
        key cannot tell apart -- where one falls before the Cut-Off and the
        other after: this WOULD change the accounting treatment depending on
        which is right, so it must be flagged for manual review, never
        silently resolved by picking the earliest."""
        settlement = self._import('AMBIG-2')
        wizard = self._upload('AMBIG-2', [
            ('2026-12-28T08:00:00+00:00', 'AMBIG-2', 'Refund', 'O1', 'S1', -10.00),
            ('2027-01-05T08:00:00+00:00', 'AMBIG-2', 'Refund', 'O1', 'S1', -10.00),
        ])
        self.assertIn('Ambiguous', wizard.result_note)
        self.assertIn('Lines matched and dated: 0', wizard.result_note)
        self.assertFalse(settlement.line_ids.transaction_date)
        with self.assertRaises(UserError) as error:
            settlement.sudo().action_create_accounting_entry()
        self.assertIn('transaction date', str(error.exception))

    def test_03_different_months_same_side_of_cutoff_is_ambiguous(self):
        """Two candidate dates in different Cairo calendar months, even though
        both are on the same side of the Cut-Off, still change which monthly
        entry the line belongs to under Split Entries by Month -- also flagged,
        not resolved automatically."""
        self.instance.write({'settlement_accounting_cutoff_date': fields.Date.from_string('2026-11-01')})
        settlement = self._import('AMBIG-3')
        wizard = self._upload('AMBIG-3', [
            ('2026-12-05T08:00:00+00:00', 'AMBIG-3', 'Refund', 'O1', 'S1', -10.00),
            ('2027-01-05T08:00:00+00:00', 'AMBIG-3', 'Refund', 'O1', 'S1', -10.00),
        ])
        self.assertIn('Lines matched and dated: 0', wizard.result_note)
        self.assertFalse(settlement.line_ids.transaction_date)


@tagged('post_install', '-at_install', 'amazon_transaction_date_isolation')
class TestDateRangeUploadIsolation(TestShippingAndFeeAccounts):
    """Cross-company and archived-vs-active isolation: the same Settlement ID
    can legitimately exist under two different instances/companies (exactly
    the production situation -- My Company's archived instance and ionic's
    active one share the same real Amazon seller account). An upload for one
    instance must never touch the other's lines.
    """

    def setUp(self):
        super().setUp()
        self.other_company = self.env['res.company'].sudo().create({'name': 'Other Amazon Co'})
        self.other_instance = self.env['amazon.instance'].sudo().create({
            'name': 'Other Instance', 'company_id': self.other_company.id,
            'seller_id': self.instance.seller_id, 'marketplace_id': self.instance.marketplace_id,
            'region': 'eu', 'active': False,  # archived, like the production source instance
        })
        self.rows = [
            ('Order', 'ItemPrice', 'Principal', 100.00, 'O1', 'S1', '2026-08-02', '2026-08-02T08:00:00+00:00'),
        ]

    def _import_for(self, instance, company, sid):
        result = self.env['amazon.settlement.report'].sudo().with_company(company).import_flat_file(
            instance, _file(sid, self.rows), {'reportId': 'R-' + sid})
        return result['settlements']

    def test_01_same_settlement_id_both_companies_upload_touches_only_its_own(self):
        sid = 'SHARED-28348412692'
        active_settlement = self._import_for(self.instance, self.company, sid)
        archived_settlement = self._import_for(self.other_instance.sudo(), self.other_company, sid)
        self.assertNotEqual(active_settlement.id, archived_settlement.id)

        wizard = self.env['amazon.date.range.upload.wizard'].with_company(self.company).create({
            'instance_id': self.instance.id, 'filename': 'dr.csv',
            'file': base64.b64encode(_date_range_csv([
                ('2026-08-02T08:00:00+00:00', sid, 'Order', 'O1', 'S1', 100.00),
            ]).encode()),
        })
        self.env.ref('sdlc_amazon_connector.group_amazon_manager').sudo().write(
            {'user_ids': [Command.link(self.env.user.id)]})
        wizard.action_import()

        self.assertTrue(active_settlement.line_ids.transaction_date)
        self.assertFalse(archived_settlement.line_ids.transaction_date,
                          "the archived instance's settlement line must never be touched "
                          "by an upload made for the active instance")

    def test_02_uploading_for_archived_instance_does_not_touch_active(self):
        sid = 'SHARED-2'
        active_settlement = self._import_for(self.instance, self.company, sid)
        archived_settlement = self._import_for(self.other_instance.sudo(), self.other_company, sid)
        self.env.ref('sdlc_amazon_connector.group_amazon_manager').sudo().write(
            {'user_ids': [Command.link(self.env.user.id)]})
        wizard = self.env['amazon.date.range.upload.wizard'].with_company(self.other_company).create({
            'instance_id': self.other_instance.id, 'filename': 'dr.csv',
            'file': base64.b64encode(_date_range_csv([
                ('2026-08-02T08:00:00+00:00', sid, 'Order', 'O1', 'S1', 100.00),
            ]).encode()),
        })
        wizard.action_import()
        self.assertTrue(archived_settlement.line_ids.transaction_date)
        self.assertFalse(active_settlement.line_ids.transaction_date)


@tagged('post_install', '-at_install', 'amazon_transaction_date_security')
class TestDateRangeUploadSecurity(TestShippingAndFeeAccounts):

    def test_01_non_manager_cannot_import(self):
        wizard = self.env['amazon.date.range.upload.wizard'].with_company(self.company).create({
            'instance_id': self.instance.id, 'filename': 'dr.csv',
            'file': base64.b64encode(_date_range_csv([
                ('2026-08-02T08:00:00+00:00', 'SEC-1', 'Order', 'O1', 'S1', 100.00),
            ]).encode()),
        })
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_02_direct_rpc_write_to_transaction_date_is_refused(self):
        # The test environment's default self.env is superuser (env.su=True)
        # by TransactionCase convention, which this guard deliberately lets
        # through -- a genuinely non-superuser caller is needed to prove the
        # guard actually refuses an ordinary RPC write, not just document it.
        manager_user = self.env['res.users'].sudo().create({
            'name': 'Amazon Manager V7', 'login': 'mgr_amazon_v7_sec2',
            'group_ids': [Command.set([
                self.env.ref('sdlc_amazon_connector.group_amazon_manager').id,
                self.env.ref('account.group_account_manager').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _file('SEC-2', [
                ('Order', 'ItemPrice', 'Principal', 100.00, 'O1', 'S1',
                 '2026-08-02', '2026-08-02T08:00:00+00:00'),
            ]), {'reportId': 'R-SEC-2'})
        line = result['settlements'].line_ids
        with self.assertRaises(AccessError):
            line.with_user(manager_user).write({'transaction_date': fields.Datetime.now()})
        # The wizard's own internal path (sudo'd) is unaffected by this guard.
        line.sudo().write({'transaction_date': fields.Datetime.now()})

    def test_03_posted_settlement_line_is_never_redated(self):
        self.instance.write({'settlement_accounting_cutoff_date': fields.Date.from_string('2026-08-01')})
        result = self.env['amazon.settlement.report'].sudo().with_company(self.company).import_flat_file(
            self.instance, _file('SEC-3', [
                ('Order', 'ItemPrice', 'Principal', 100.00, 'O1', 'S1',
                 '2026-08-02', '2026-08-02T08:00:00+00:00'),
            ]), {'reportId': 'R-SEC-3'})
        settlement = result['settlements']
        settlement.sudo().action_create_accounting_entry()
        line = settlement.line_ids.filtered(lambda l: l.amazon_order_id)
        self.assertTrue(line)
        before = line.transaction_date
        wizard = self.env['amazon.date.range.upload.wizard'].with_company(self.company).create({
            'instance_id': self.instance.id, 'filename': 'dr.csv',
            'file': base64.b64encode(_date_range_csv([
                ('2026-08-02T08:00:00+00:00', 'SEC-3', 'Order', 'O1', 'S1', 100.00),
            ]).encode()),
        })
        self.env.ref('sdlc_amazon_connector.group_amazon_manager').sudo().write(
            {'user_ids': [Command.link(self.env.user.id)]})
        wizard.action_import()
        self.assertEqual(line.transaction_date, before)
        self.assertIn('Skipped', wizard.result_note)
