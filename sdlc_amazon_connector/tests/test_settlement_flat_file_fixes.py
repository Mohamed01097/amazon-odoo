from odoo import fields
from odoo.tests import TransactionCase, tagged

from ..models.amazon_api import REPORT_SETTLEMENT


HEADERS = [
    'settlement-id', 'settlement-start-date', 'settlement-end-date',
    'deposit-date', 'total-amount', 'currency', 'transaction-type',
    'order-id', 'merchant-order-id', 'adjustment-id', 'shipment-id',
    'marketplace-name', 'amount-type', 'amount-description', 'amount',
    'fulfillment-id', 'posted-date', 'posted-date-time', 'order-item-code',
    'merchant-order-item-id', 'merchant-adjustment-item-id', 'sku',
    'quantity-purchased', 'promotion-id',
]


@tagged('post_install', '-at_install', 'amazon_settlement_flat_file_fixes')
class TestAmazonSettlementFlatFileFixes(TransactionCase):
    """Covers the three V2 flat-file parsing fixes:
    - DD.MM.YYYY dates (Amazon Egypt) vs. ISO dates (report metadata).
    - The leading settlement-summary row is not a financial line.
    - 'TransactionTotalAmount' control rows and 'Seller Rewards' lines.
    """

    def setUp(self):
        super().setUp()
        self.Report = self.env['amazon.settlement.report'].sudo()
        self.company = self.env['res.company'].sudo().create({
            'name': 'Amazon Settlement Flat File Fix Test Company',
        })
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Amazon Egypt Flat File Fix Test', 'company_id': self.company.id,
            'seller_id': 'FLATFILE-FIX-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU',
            'region': 'eu', 'refresh_token': 'mock-refresh',
            'client_id': 'mock-client', 'client_secret': 'mock-secret',
        })
        self.metadata = {
            'reportId': 'REPORT-V2-FIX-001',
            'reportDocumentId': 'DOCUMENT-V2-FIX-001',
            'reportType': REPORT_SETTLEMENT,
            'processingStatus': 'DONE',
            'marketplaceIds': ['ARBP9OOSHTCHU'],
        }

    def _row(self, amount='100.00', total='100.00', **updates):
        row = {
            'settlement-id': 'SETTLEMENT-FIX-001',
            'settlement-start-date': '05.10.2026 09:00:47 UTC',
            'settlement-end-date': '19.10.2026 09:00:47 UTC',
            'deposit-date': '21.10.2026 09:00:47 UTC',
            'total-amount': total, 'currency': 'EGP',
            'transaction-type': 'Order', 'order-id': '',
            'merchant-order-id': '', 'adjustment-id': '', 'shipment-id': '',
            'marketplace-name': 'Amazon.eg', 'amount-type': 'ItemPrice',
            'amount-description': 'Principal', 'amount': amount,
            'fulfillment-id': 'AFN', 'posted-date': '19.10.2026',
            'posted-date-time': '19.10.2026', 'order-item-code': 'ITEM-001',
            'merchant-order-item-id': '', 'merchant-adjustment-item-id': '',
            'sku': 'SETTLE-SKU', 'quantity-purchased': '1', 'promotion-id': '',
        }
        row.update(updates)
        return row

    def _summary_row(self, settlement_id='SETTLEMENT-FIX-001'):
        """Reproduces settlement 27966984502's raw row 2 exactly: header
        fields filled, every transaction field (including amount) blank."""
        return {header: '' for header in HEADERS} | {
            'settlement-id': settlement_id,
            'settlement-start-date': '05.10.2026 09:00:47 UTC',
            'settlement-end-date': '19.10.2026 09:00:47 UTC',
            'deposit-date': '21.10.2026 09:00:47 UTC',
            'total-amount': '100.00', 'currency': 'EGP',
        }

    def _raw(self, rows):
        return '﻿' + '\t'.join(HEADERS) + '\n' + '\n'.join(
            '\t'.join(str(row.get(header, '')) for header in HEADERS)
            for row in rows
        )

    def _import(self, rows):
        result = self.Report.import_flat_file(self.instance, self._raw(rows), self.metadata)
        return result, result['settlements']

    def test_dmy_date_parsed_as_day_month_year(self):
        # 21.10.2026 must become October 21st, not day=10 (there is no month 21).
        self.assertEqual(
            self.Report._datetime('21.10.2026'),
            fields.Datetime.from_string('2026-10-21 00:00:00'),
        )
        # 05.10.2026 is the regression case from production: dateutil with no
        # hint would read it as May 10th.
        self.assertEqual(
            self.Report._datetime('05.10.2026'),
            fields.Datetime.from_string('2026-10-05 00:00:00'),
        )

    def test_dmy_datetime_with_utc_suffix_as_sent_by_amazon_egypt(self):
        # Exact strings from settlement 27966984502's raw parsing error log:
        # DD.MM.YYYY HH:MM:SS UTC, not just a bare date or a trailing 'Z'.
        self.assertEqual(
            self.Report._datetime('05.10.2026 09:00:47 UTC'),
            fields.Datetime.from_string('2026-10-05 09:00:47'),
        )
        self.assertEqual(
            self.Report._datetime('19.10.2026 09:00:47 UTC'),
            fields.Datetime.from_string('2026-10-19 09:00:47'),
        )
        self.assertEqual(
            self.Report._datetime('21.10.2026 09:00:47 UTC'),
            fields.Datetime.from_string('2026-10-21 09:00:47'),
        )

    def test_iso_dates_still_parse_correctly(self):
        # Report metadata (createdTime etc.) arrives as ISO 8601 and must not
        # be reinterpreted as day-first.
        self.assertEqual(
            self.Report._datetime('2026-10-08T00:00:00Z'),
            fields.Datetime.from_string('2026-10-08 00:00:00'),
        )

    def test_summary_row_is_skipped_not_a_parsing_error(self):
        result, settlement = self._import([
            self._summary_row(), self._row(),
        ])
        self.assertEqual(result['processed'], 1)
        self.assertEqual(len(settlement.line_ids.filtered('active')), 1)
        self.assertEqual(settlement.parsing_error_count, 0)
        self.assertFalse(settlement.parsing_error_log)
        self.assertEqual(settlement.raw_row_count, 2)
        self.assertEqual(settlement.control_row_count, 1)
        self.assertEqual(settlement.settlement_start_date, fields.Datetime.from_string('2026-10-05 09:00:47'))
        self.assertEqual(settlement.settlement_end_date, fields.Datetime.from_string('2026-10-19 09:00:47'))
        self.assertEqual(settlement.deposit_date, fields.Datetime.from_string('2026-10-21 09:00:47'))

    def test_production_settlement_27966984502_row_2_no_longer_blocks_import(self):
        # Verbatim row 2 captured from settlement 27966984502's
        # parsing_error_log ("Row 2: Amazon omitted required amount.").
        production_summary_row = {header: '' for header in HEADERS} | {
            'settlement-id': '27966984502',
            'settlement-start-date': '05.10.2026 09:00:47 UTC',
            'settlement-end-date': '19.10.2026 09:00:47 UTC',
            'deposit-date': '21.10.2026 09:00:47 UTC',
            'total-amount': '196630.05', 'currency': 'EGP',
        }
        result, settlement = self._import([
            production_summary_row,
            self._row(amount='196630.05', total='196630.05', **{
                'settlement-id': '27966984502',
            }),
        ])
        self.assertEqual(result['processed'], 1)
        self.assertEqual(settlement.parsing_error_count, 0)
        self.assertEqual(settlement.reported_net_amount, 196630.05)
        self.assertEqual(settlement.settlement_start_date, fields.Datetime.from_string('2026-10-05 09:00:47'))
        self.assertEqual(settlement.settlement_end_date, fields.Datetime.from_string('2026-10-19 09:00:47'))
        self.assertEqual(settlement.deposit_date, fields.Datetime.from_string('2026-10-21 09:00:47'))

    def test_service_fee_advertising_row_is_imported_not_skipped(self):
        # amount-type 'TransactionTotalAmount' is NOT always a control/
        # duplicate total: for a ServiceFee / 'Cost of Advertising' line it
        # is the real (only) charge amount and must be imported and
        # categorized as an advertising expense, not dropped.
        result, settlement = self._import([
            self._row(amount='-45.00', total='-45.00', **{
                'transaction-type': 'ServiceFee', 'amount-type': 'TransactionTotalAmount',
                'amount-description': 'Cost of Advertising', 'order-item-code': 'PPC-1',
            }),
        ])
        self.assertEqual(result['processed'], 1)
        self.assertEqual(len(settlement.line_ids.filtered('active')), 1)
        self.assertEqual(settlement.calculated_net_amount, -45)
        self.assertEqual(settlement.control_row_count, 0)
        line = settlement.line_ids
        self.assertEqual(line.normalized_category, 'amazon_fee')
        self.assertEqual(line.fee_category, 'advertising')

    def test_duplicate_dimension_rows_in_the_same_import_are_not_lost(self):
        # Regression for the 134-row loss on settlement 27966984502: the
        # legacy fallback search in _upsert_line must not match a line
        # already written earlier in THIS SAME import, or the second of two
        # otherwise-identical rows (e.g. two refunds of the same amount for
        # the same order item, posted at different times) silently
        # overwrites the first instead of being kept as its own line.
        shared = {
            'transaction-type': 'Refund', 'amount-type': 'ItemPrice',
            'amount-description': 'Principal', 'order-id': 'ORDER-DUP',
            'order-item-code': 'ITEM-DUP',
        }
        result, settlement = self._import([
            self._row(amount='-20.00', total='-40.00', **shared),
            self._row(amount='-20.00', total='-40.00', **shared),
        ])
        self.assertEqual(result['processed'], 2)
        self.assertEqual(len(settlement.line_ids.filtered('active')), 2)
        self.assertEqual(settlement.calculated_net_amount, -40)

    def test_fba_storage_fee_detected_from_amount_type(self):
        # _classify only checked the free-text description for 'storage',
        # so a row whose amount-type carries it (amount-description blank or
        # generic) fell through to the generic 'amazon_fee' bucket instead
        # of 'fba_fee'.
        _result, settlement = self._import([
            self._row(amount='-3.50', total='-3.50', **{
                'amount-type': 'FBAInventoryStorageFee', 'amount-description': '',
                'order-id': '', 'order-item-code': '',
            }),
        ])
        line = settlement.line_ids
        self.assertEqual(line.normalized_category, 'fba_fee')
        self.assertEqual(line.fee_category, 'storage')

    def test_seller_rewards_classified_as_other_credit_or_debit(self):
        _result, settlement = self._import([
            self._row(amount='50.00', total='50.00', **{
                'amount-type': 'Other', 'amount-description': 'Seller Rewards',
                'order-item-code': 'REWARD-1',
            }),
        ])
        line = settlement.line_ids
        self.assertEqual(line.normalized_category, 'other_credit')

        _result, debit_settlement = self._import([
            self._row(amount='-50.00', total='-50.00', **{
                'settlement-id': 'SETTLEMENT-FIX-002',
                'amount-type': 'Other', 'amount-description': 'Seller Rewards',
                'order-item-code': 'REWARD-2',
            }),
        ])
        debit_line = debit_settlement.line_ids
        self.assertEqual(debit_line.normalized_category, 'other_debit')
