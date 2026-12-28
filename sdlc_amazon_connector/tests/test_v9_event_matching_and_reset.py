"""AMAZON-V9 P0: event-level transaction date matching, removal-fee routing,
and the accounting reset action.

The two matching cases here are the real ones from settlement 28348412692,
reproduced with their actual figures. They are what the V8 implementation
could not separate, and together they account for the reported 245.22 EGP
misallocation:

  Case A -- order 403-8046855-8053902 / SKU A6-RDKR-RHZ6
    adjustment U3vM: Principal -144.50, Commission +19.77      -> total -124.73
    adjustment QIH0: Principal -144.50, Commission +19.77,
                     RefundCommission -3.96                    -> total -128.69

  Case B -- order 405-1547261-3201943 / SKU 6225000411319
    adjustment EvAM: Shipping -20.00, ShippingChargeback +20.00 -> total   0.00
    adjustment DSEH: COD -12.00, CODFee +12.00,
                     Commission +18.47, Principal -135.00       -> total -116.53

Both pairs share their product-sales figure within the pair (Case A) or carry
none at all (Case B's shipping-only event), which is exactly why matching on
`product sales` alone -- what V8 did -- can never separate them. Their event
totals differ, and that is what these tests pin down.

Real-data acceptance remains the implementer's: no real Date Range report
file is available in this environment, so these fixtures are representative
rather than the actual export.
"""
from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .test_patch_classification_fees_reserved import SETTLEMENT_HEADER, TestShippingAndFeeAccounts


DATE_RANGE_HEADER = [
    'date/time', 'settlement id', 'type', 'order id', 'sku', 'description',
    'quantity', 'product sales', 'shipping credits', 'promotional rebates',
    'selling fees', 'fba fees', 'other transaction fees', 'other', 'total',
]


def _date_range_csv(rows):
    """Build a Date Range export: one row per event, already netted."""
    lines = [','.join(DATE_RANGE_HEADER)]
    for row in rows:
        cells = dict.fromkeys(DATE_RANGE_HEADER, '')
        cells.update(row)
        lines.append(','.join(str(cells[name]) for name in DATE_RANGE_HEADER))
    return '\n'.join(lines) + '\n'


def _settlement_csv(settlement_id, rows):
    """Settlement flat file where each row may carry its own adjustment id."""
    total = round(sum(row['amount'] for row in rows), 2)
    out = ['\t'.join(SETTLEMENT_HEADER)]
    head = dict.fromkeys(SETTLEMENT_HEADER, '')
    head.update({
        'settlement-id': settlement_id,
        'settlement-start-date': '2026-11-01T00:00:00+00:00',
        'settlement-end-date': '2026-12-10T23:59:59+00:00',
        'deposit-date': '2026-12-11T00:00:00+00:00',
        'total-amount': '%.2f' % total, 'currency': 'EGP',
    })
    out.append('\t'.join(head[key] for key in SETTLEMENT_HEADER))
    for row in rows:
        cells = dict.fromkeys(SETTLEMENT_HEADER, '')
        cells.update({
            'settlement-id': settlement_id,
            'marketplace-name': 'Amazon.eg',
            'posted-date': '2026-12-06',
            'posted-date-time': '2026-12-06T18:18:39+00:00',
        })
        cells.update({key: str(value) for key, value in row.items()})
        cells['amount'] = '%.2f' % row['amount']
        out.append('\t'.join(cells[key] for key in SETTLEMENT_HEADER))
    return '\n'.join(out) + '\n'


class V9Case(TestShippingAndFeeAccounts):

    def setUp(self):
        super().setUp()
        self.acc['carry'] = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '720051', 'name': 'V9 carry', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'amazon_storage_fee_account_id': self.acc['storage'].id,
            'amazon_referral_fee_account_id': self.acc['referral'].id,
            'amazon_month_carry_account_id': self.acc['carry'].id,
        })
        self.acc['cod'] = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '720054', 'name': 'V9 COD collected',
            'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({'amazon_cod_refund_account_id': self.acc['cod'].id})
        self.purchase_journal = self.env['account.journal'].sudo().create({
            'name': 'V9 Vendor Bills', 'type': 'purchase', 'code': 'V9BIL',
            'company_id': self.company.id,
        })
        self.manager = self.env['res.users'].sudo().create({
            'name': 'V9 Manager', 'login': 'v9_manager',
            'group_ids': [Command.set([
                self.env.ref('sdlc_amazon_connector.group_amazon_manager').id,
                self.env.ref('account.group_account_user').id,
            ])],
            'company_ids': [Command.set([self.company.id])],
            'company_id': self.company.id,
        })

    def _import_settlement(self, settlement_id, rows):
        result = self.env['amazon.settlement.report'].sudo().with_company(
            self.company
        ).import_flat_file(
            self.instance, _settlement_csv(settlement_id, rows),
            {'reportId': 'R-' + settlement_id},
        )
        return result['settlements']

    def _upload_date_range(self, rows, user=None):
        import base64
        wizard = self.env['amazon.date.range.upload.wizard'].with_user(
            user or self.manager
        ).create({
            'instance_id': self.instance.id,
            'file': base64.b64encode(_date_range_csv(rows).encode()),
            'filename': 'daterange.csv',
        })
        wizard.action_import()
        return wizard

    def _stamp_of(self, settlement, adjustment_id):
        line = settlement.line_ids.filtered(
            lambda l: l.adjustment_id == adjustment_id)[:1]
        return line.transaction_date


@tagged('post_install', '-at_install', 'amazon_v9_event_matching')
class TestEventLevelMatching(V9Case):

    def _case_a_rows(self):
        return [
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemPrice',
                    'amount-description': 'Principal', 'amount': -144.50,
                    'order-id': '403-8046855-8053902', 'sku': 'A6-RDKR-RHZ6',
                    'adjustment-id': 'amzn1:crow:U3vMFQZTR+O'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemFees',
                    'amount-description': 'Commission', 'amount': 19.77,
                    'order-id': '403-8046855-8053902', 'sku': 'A6-RDKR-RHZ6',
                    'adjustment-id': 'amzn1:crow:U3vMFQZTR+O'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemPrice',
                    'amount-description': 'Principal', 'amount': -144.50,
                    'order-id': '403-8046855-8053902', 'sku': 'A6-RDKR-RHZ6',
                    'adjustment-id': 'amzn1:crow:QIH0GMqZS0u'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemFees',
                    'amount-description': 'Commission', 'amount': 19.77,
                    'order-id': '403-8046855-8053902', 'sku': 'A6-RDKR-RHZ6',
                    'adjustment-id': 'amzn1:crow:QIH0GMqZS0u'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemFees',
                    'amount-description': 'RefundCommission', 'amount': -3.96,
                    'order-id': '403-8046855-8053902', 'sku': 'A6-RDKR-RHZ6',
                    'adjustment-id': 'amzn1:crow:QIH0GMqZS0u'}),
        ]

    def _case_a_date_range(self):
        common = {
            'settlement id': 'V9-A', 'type': 'Refund',
            'order id': '403-8046855-8053902', 'sku': 'A6-RDKR-RHZ6',
            'product sales': '-144.50',
        }
        return [
            dict(common, **{'date/time': '28 Nov 2026 3:25:31 AM UTC',
                            'selling fees': '19.77', 'total': '-124.73'}),
            dict(common, **{'date/time': '03 Dec 2026 6:18:39 PM UTC',
                            'selling fees': '15.81', 'total': '-128.69'}),
        ]

    def test_01_case_a_separates_two_refunds_sharing_product_sales(self):
        """The exact case V8 could not resolve.

        Both events report product sales of -144.50; only their totals differ,
        because one carries a RefundCommission and the other does not.
        """
        settlement = self._import_settlement('V9-A', self._case_a_rows())
        self._upload_date_range(self._case_a_date_range())
        u3vm = self._stamp_of(settlement, 'amzn1:crow:U3vMFQZTR+O')
        qih0 = self._stamp_of(settlement, 'amzn1:crow:QIH0GMqZS0u')
        self.assertEqual(str(u3vm), '2026-11-28 03:25:31')
        self.assertEqual(str(qih0), '2026-12-03 18:18:39')
        self.assertNotEqual(
            u3vm, qih0,
            'two distinct refund events must not collapse onto one date',
        )

    def test_02_every_line_of_an_event_gets_the_same_date(self):
        settlement = self._import_settlement('V9-A', self._case_a_rows())
        self._upload_date_range(self._case_a_date_range())
        qih0_lines = settlement.line_ids.filtered(
            lambda l: l.adjustment_id == 'amzn1:crow:QIH0GMqZS0u')
        self.assertEqual(len(qih0_lines), 3)
        self.assertEqual(len(set(qih0_lines.mapped('transaction_date'))), 1)

    def _case_b_rows(self):
        order, sku = '405-1547261-3201943', '6225000411319'
        return [
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemPrice',
                    'amount-description': 'Shipping', 'amount': -20.00,
                    'order-id': order, 'sku': sku,
                    'adjustment-id': 'amzn1:crow:EvAMi3LuSL+'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemFees',
                    'amount-description': 'ShippingChargeback', 'amount': 20.00,
                    'order-id': order, 'sku': sku,
                    'adjustment-id': 'amzn1:crow:EvAMi3LuSL+'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemPrice',
                    'amount-description': 'COD', 'amount': -12.00,
                    'order-id': order, 'sku': sku,
                    'adjustment-id': 'amzn1:crow:DSEHGgCWRpC'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemFees',
                    'amount-description': 'CODFee', 'amount': 12.00,
                    'order-id': order, 'sku': sku,
                    'adjustment-id': 'amzn1:crow:DSEHGgCWRpC'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemFees',
                    'amount-description': 'Commission', 'amount': 18.47,
                    'order-id': order, 'sku': sku,
                    'adjustment-id': 'amzn1:crow:DSEHGgCWRpC'}),
            dict(**{'transaction-type': 'Refund', 'amount-type': 'ItemPrice',
                    'amount-description': 'Principal', 'amount': -135.00,
                    'order-id': order, 'sku': sku,
                    'adjustment-id': 'amzn1:crow:DSEHGgCWRpC'}),
        ]

    def _case_b_date_range(self):
        common = {
            'settlement id': 'V9-B', 'type': 'Refund',
            'order id': '405-1547261-3201943', 'sku': '6225000411319',
        }
        return [
            dict(common, **{'date/time': '30 Nov 2026 9:51:07 AM UTC',
                            'shipping credits': '-20.00', 'total': '0.00'}),
            dict(common, **{'date/time': '02 Dec 2026 6:25:50 PM UTC',
                            'product sales': '-135.00', 'total': '-116.53'}),
        ]

    def test_03_case_b_separates_a_shipping_event_from_a_product_refund(self):
        settlement = self._import_settlement('V9-B', self._case_b_rows())
        self._upload_date_range(self._case_b_date_range())
        self.assertEqual(
            str(self._stamp_of(settlement, 'amzn1:crow:EvAMi3LuSL+')),
            '2026-11-30 09:51:07')
        self.assertEqual(
            str(self._stamp_of(settlement, 'amzn1:crow:DSEHGgCWRpC')),
            '2026-12-02 18:25:50')

    def test_04_a_date_range_event_is_never_reused_for_two_events(self):
        """Two settlement events, one candidate date: neither may take it.

        Consuming the same Date Range event twice is how two genuinely
        different transactions silently collapse into one month.
        """
        settlement = self._import_settlement('V9-A', self._case_a_rows())
        self._upload_date_range([self._case_a_date_range()[0]])
        reviews = self.env['amazon.transaction.date.review'].search([
            ('settlement_id', '=', settlement.id)])
        self.assertTrue(reviews, 'the unmatched event must be raised for review')
        dated = settlement.line_ids.filtered('transaction_date')
        adjustments = set(dated.mapped('adjustment_id'))
        self.assertLessEqual(
            len(adjustments), 1,
            'only the one event the single candidate forces may be dated',
        )

    def test_05_indistinguishable_events_go_to_review_not_to_a_guess(self):
        rows = self._case_a_rows()
        # Strip the RefundCommission so both events are genuinely identical.
        rows = [r for r in rows if r['amount-description'] != 'RefundCommission']
        settlement = self._import_settlement('V9-C', rows)
        candidates = [
            dict(r, **{'settlement id': 'V9-C', 'total': '-124.73'})
            for r in self._case_a_date_range()
        ]
        self._upload_date_range(candidates)
        reviews = self.env['amazon.transaction.date.review'].search([
            ('settlement_id', '=', settlement.id), ('state', '=', 'pending')])
        self.assertTrue(reviews)
        self.assertEqual(reviews[0].reason, 'ambiguous')

    def test_06_pending_review_blocks_journal_generation(self):
        rows = [r for r in self._case_a_rows()
                if r['amount-description'] != 'RefundCommission']
        settlement = self._import_settlement('V9-D', rows)
        candidates = [
            dict(r, **{'settlement id': 'V9-D', 'total': '-124.73'})
            for r in self._case_a_date_range()
        ]
        self._upload_date_range(candidates)
        errors = settlement.sudo()._accounting_validation_errors()
        self.assertTrue(
            any('unresolved transaction' in error for error in errors),
            'an unresolved date must stop the entry, not be silently booked',
        )

    def test_07_manual_resolution_records_a_full_audit_trail(self):
        rows = [r for r in self._case_a_rows()
                if r['amount-description'] != 'RefundCommission']
        settlement = self._import_settlement('V9-E', rows)
        self._upload_date_range([
            dict(r, **{'settlement id': 'V9-E', 'total': '-124.73'})
            for r in self._case_a_date_range()
        ])
        review = self.env['amazon.transaction.date.review'].search([
            ('settlement_id', '=', settlement.id), ('state', '=', 'pending')], limit=1)
        chosen = fields.Datetime.from_string('2026-12-03 18:18:39')
        wizard = self.env['amazon.transaction.date.resolve.wizard'].with_user(
            self.manager
        ).create({
            'review_id': review.id, 'transaction_date': chosen,
            'reason': 'Matched to the December payout advice.',
        })
        wizard.action_confirm()
        review.invalidate_recordset()
        self.assertEqual(review.state, 'resolved')
        self.assertEqual(review.resolved_date, chosen)
        self.assertEqual(review.resolved_by_id, self.manager)
        self.assertEqual(review.resolution_source, 'manual')
        self.assertTrue(review.resolved_on)
        self.assertIn('December', review.resolution_reason)
        self.assertEqual(
            set(review.line_ids.mapped('transaction_date')), {chosen},
            'resolution applies to every line of the event',
        )

    def test_08_resolution_requires_a_reason(self):
        rows = [r for r in self._case_a_rows()
                if r['amount-description'] != 'RefundCommission']
        settlement = self._import_settlement('V9-F', rows)
        self._upload_date_range([
            dict(r, **{'settlement id': 'V9-F', 'total': '-124.73'})
            for r in self._case_a_date_range()
        ])
        review = self.env['amazon.transaction.date.review'].search([
            ('settlement_id', '=', settlement.id), ('state', '=', 'pending')], limit=1)
        with self.assertRaises(UserError):
            review.with_user(self.manager)._apply_resolution(
                fields.Datetime.from_string('2026-12-03 18:18:39'), '   ', 'manual')

    def test_09_non_manager_cannot_resolve_a_date(self):
        rows = [r for r in self._case_a_rows()
                if r['amount-description'] != 'RefundCommission']
        settlement = self._import_settlement('V9-G', rows)
        self._upload_date_range([
            dict(r, **{'settlement id': 'V9-G', 'total': '-124.73'})
            for r in self._case_a_date_range()
        ])
        review = self.env['amazon.transaction.date.review'].search([
            ('settlement_id', '=', settlement.id), ('state', '=', 'pending')], limit=1)
        plain = self.env['res.users'].sudo().create({
            'name': 'V9 Plain', 'login': 'v9_plain',
            'company_ids': [Command.set([self.company.id])],
            'company_id': self.company.id,
        })
        with self.assertRaises(UserError):
            review.with_user(plain)._apply_resolution(
                fields.Datetime.from_string('2026-12-03 18:18:39'), 'because', 'manual')

    def test_10_repeated_upload_is_idempotent(self):
        settlement = self._import_settlement('V9-A', self._case_a_rows())
        self._upload_date_range(self._case_a_date_range())
        first = {
            line.adjustment_id: line.transaction_date
            for line in settlement.line_ids if line.adjustment_id
        }
        self._upload_date_range(self._case_a_date_range())
        second = {
            line.adjustment_id: line.transaction_date
            for line in settlement.line_ids if line.adjustment_id
        }
        self.assertEqual(first, second)

    def test_11_a_disagreeing_upload_is_surfaced_not_silently_applied(self):
        """A stored date is not proof of correctness.

        The reported misallocation came from dates stored by a weaker
        matcher, so a later upload that disagrees about the accounting month
        must raise the disagreement rather than either side winning quietly.
        """
        settlement = self._import_settlement('V9-A', self._case_a_rows())
        self._upload_date_range(self._case_a_date_range())
        moved = self._case_a_date_range()
        moved[0]['date/time'] = '05 Jan 2027 3:25:31 AM UTC'
        self._upload_date_range(moved)
        conflicts = self.env['amazon.transaction.date.review'].search([
            ('settlement_id', '=', settlement.id), ('reason', '=', 'conflict')])
        self.assertTrue(conflicts, 'the disagreement must be recorded')
        self.assertEqual(
            str(self._stamp_of(settlement, 'amzn1:crow:U3vMFQZTR+O')),
            '2026-11-28 03:25:31',
            'the stored date is kept until a person decides',
        )

    def test_12_event_grouping_prefers_the_adjustment_id(self):
        wizard = self.env['amazon.date.range.upload.wizard']
        settlement = self._import_settlement('V9-A', self._case_a_rows())
        keys = {
            wizard._settlement_event_key(line)
            for line in settlement.line_ids if line.adjustment_id
        }
        self.assertEqual(len(keys), 2)
        self.assertTrue(all(key[0] == 'adj' for key in keys))


@tagged('post_install', '-at_install', 'amazon_v9_removal_fee')
class TestRemovalFeeRouting(V9Case):
    """AMAZON-V9 Sec 2. The description Amazon actually sends lives in the
    amount-type column, not the amount-description one."""

    def setUp(self):
        super().setUp()
        # Mirrors ionic: fees include VAT and a Pending Input VAT account is
        # configured, which is what sends an explicit "Tax on fee" row there
        # instead of leaving it on the fee account.
        self.acc['pending_vat'] = self.env['account.account'].sudo().with_company(
            self.company
        ).create({
            'code': '720053', 'name': 'V9 pending input VAT',
            'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance.write({
            'settlement_fees_include_tax': True,
            'settlement_tax_rate': 14.0,
            'amazon_pending_input_tax_account_id': self.acc['pending_vat'].id,
        })

    def _removal_rows(self):
        return [
            {'transaction-type': 'FBAFees',
             'amount-type': 'FBA Removal Order: Return Fee',
             'amount-description': 'Base fee', 'amount': -24.75},
            {'transaction-type': 'FBAFees',
             'amount-type': 'FBA Removal Order: Return Fee',
             'amount-description': 'Tax on fee', 'amount': -3.48},
        ]

    def test_01_exact_reported_description_classifies_as_removal(self):
        line_model = self.env['amazon.settlement.report.line']
        for row in self._removal_rows():
            category, fee_category = line_model._classify(
                row['transaction-type'], row['amount-type'],
                row['amount-description'], None, row['amount'],
            )
            self.assertEqual(
                (category, fee_category), ('fba_fee', 'removal'),
                'the removal wording is carried in amount-type',
            )

    def test_02_removal_principal_reaches_the_storage_removal_account(self):
        settlement = self._import_settlement('V9-RM', self._removal_rows())
        settlement.sudo().action_create_accounting_entry()
        lines = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['storage'])
        self.assertTrue(lines, 'removal fees belong on the configured removal account')
        self.assertAlmostEqual(
            sum(lines.mapped('debit')) - sum(lines.mapped('credit')), 24.75)

    def test_03_removal_principal_is_not_on_the_generic_fee_account(self):
        settlement = self._import_settlement('V9-RM2', self._removal_rows())
        settlement.sudo().action_create_accounting_entry()
        generic = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['fee'])
        self.assertFalse(
            generic,
            'routing to the generic fee account is the reported defect',
        )

    def test_04_explicit_tax_is_not_split_out_of_the_principal_again(self):
        settlement = self._import_settlement('V9-RM3', self._removal_rows())
        settlement.sudo().action_create_accounting_entry()
        storage = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['storage'])
        self.assertAlmostEqual(
            sum(storage.mapped('debit')) - sum(storage.mapped('credit')), 24.75,
            msg='the principal stays whole; Amazon already stated the tax',
        )
        pending = settlement._all_moves().line_ids.filtered(
            lambda l: l.account_id == self.acc['pending_vat'])
        self.assertAlmostEqual(
            sum(pending.mapped('debit')) - sum(pending.mapped('credit')), 3.48,
            msg="Amazon's own explicit tax figure goes to Pending Input VAT, "
                'not back onto the fee account',
        )

    def test_05_reclassification_repairs_an_already_imported_settlement(self):
        """The real production situation: the lines were imported before the
        classifier knew about removal fees, so they carry the old category
        until the supported reclassification is run."""
        settlement = self._import_settlement('V9-RM4', self._removal_rows())
        settlement.line_ids.sudo().write({
            'normalized_category': 'amazon_fee', 'fee_category': 'other_amazon_fee',
        })
        changed = settlement.sudo().action_reclassify_lines()
        self.assertTrue(changed)
        self.assertEqual(
            set(settlement.line_ids.mapped('fee_category')), {'removal'})

    def test_06_reclassification_is_blocked_once_an_entry_exists(self):
        settlement = self._import_settlement('V9-RM5', self._removal_rows())
        settlement.sudo().action_create_accounting_entry()
        with self.assertRaises(UserError):
            settlement.sudo().action_reclassify_lines()

    def test_07_restocking_fee_treatment_is_unchanged(self):
        """Explicitly pinned: changing it needs an approved accounting decision."""
        line_model = self.env['amazon.settlement.report.line']
        self.assertEqual(
            line_model._classify('Refund', 'ItemPrice', 'RestockingFee', None, 45.60),
            ('amazon_fee', 'other_amazon_fee'),
        )


@tagged('post_install', '-at_install', 'amazon_v9_reset_entry')
class TestResetAccountingEntry(V9Case):

    def _booked(self, settlement_id='V9-RS'):
        settlement = self._import_settlement(settlement_id, [
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'Principal', 'amount': 114.00},
            {'transaction-type': 'Order', 'amount-type': 'ItemFees',
             'amount-description': 'Commission', 'amount': -15.00},
        ])
        settlement.sudo().action_create_accounting_entry()
        return settlement

    def test_01_reset_deletes_the_draft_entry(self):
        settlement = self._booked()
        self.assertTrue(settlement._all_moves())
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        self.assertFalse(settlement._all_moves())
        self.assertFalse(settlement.account_move_id)

    def test_02_source_data_survives_the_reset(self):
        settlement = self._booked('V9-RS2')
        before = {
            (line.amount_description, line.amount, line.normalized_category,
             line.fee_category, line.transaction_date)
            for line in settlement.line_ids
        }
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        after = {
            (line.amount_description, line.amount, line.normalized_category,
             line.fee_category, line.transaction_date)
            for line in settlement.line_ids
        }
        self.assertEqual(before, after)

    def test_03_entry_can_be_regenerated_after_reset(self):
        settlement = self._booked('V9-RS3')
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        settlement.sudo().action_create_accounting_entry()
        self.assertTrue(settlement._all_moves())
        for move in settlement._all_moves():
            self.assertAlmostEqual(
                sum(move.line_ids.mapped('debit')),
                sum(move.line_ids.mapped('credit')))

    def test_04_a_posted_entry_refuses_the_whole_reset(self):
        settlement = self._booked('V9-RS4')
        settlement._all_moves().action_post()
        with self.assertRaises(UserError):
            settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        self.assertTrue(
            settlement._all_moves(), 'nothing may be deleted when any move is posted')

    def test_05_multi_month_settlement_resets_every_entry(self):
        self.instance.write({
            'settlement_split_by_month': True,
            'settlement_use_transaction_date': True,
        })
        settlement = self._import_settlement('V9-RS5', [
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'Principal', 'amount': 114.00,
             'posted-date': '2026-11-20', 'posted-date-time': '2026-11-20T10:00:00+00:00'},
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'Principal', 'amount': 57.00,
             'posted-date': '2026-12-02', 'posted-date-time': '2026-12-02T10:00:00+00:00'},
        ])
        settlement.sudo().action_create_accounting_entry()
        self.assertGreater(len(settlement._all_moves()), 1)
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        self.assertFalse(settlement._all_moves())

    def test_06_non_manager_cannot_reset(self):
        settlement = self._booked('V9-RS6')
        plain = self.env['res.users'].sudo().create({
            'name': 'V9 Plain Reset', 'login': 'v9_plain_reset',
            'company_ids': [Command.set([self.company.id])],
            'company_id': self.company.id,
        })
        with self.assertRaises(AccessError):
            settlement.with_user(plain).action_reset_accounting_entry()

    def test_07_reset_without_an_entry_is_refused_clearly(self):
        settlement = self._import_settlement('V9-RS7', [
            {'transaction-type': 'Order', 'amount-type': 'ItemPrice',
             'amount-description': 'Principal', 'amount': 10.00},
        ])
        with self.assertRaises(UserError):
            settlement.with_user(self.manager).action_reset_accounting_entry()

    def test_08_repeated_reset_is_refused_not_silently_repeated(self):
        settlement = self._booked('V9-RS8')
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        with self.assertRaises(UserError):
            settlement.with_user(self.manager).action_reset_accounting_entry()

    def test_09_reset_records_an_audit_message(self):
        settlement = self._booked('V9-RS9')
        before = len(settlement.message_ids)
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        self.assertGreater(len(settlement.message_ids), before)
        self.assertTrue(any(
            'Accounting reset' in (message.body or '')
            for message in settlement.message_ids
        ))

    def test_10_clearing_reference_is_cleared_so_the_delete_can_proceed(self):
        settlement = self._booked('V9-RS10')
        settlement.sudo()._ensure_settlement_clearing_line()
        self.assertTrue(settlement.clearing_move_line_id)
        settlement.with_user(self.manager).action_reset_accounting_entry()
        settlement.invalidate_recordset()
        self.assertFalse(settlement.clearing_move_line_id)
