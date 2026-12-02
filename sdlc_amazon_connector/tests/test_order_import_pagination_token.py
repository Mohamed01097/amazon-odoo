from datetime import timedelta
from unittest.mock import MagicMock

import requests

from odoo import fields
from odoo.tests import TransactionCase, tagged


def _http_error(status, code, message):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {'errors': [{'code': code, 'message': message}]}
    response.text = '{"errors": [{"code": "%s", "message": "%s"}]}' % (code, message)
    return requests.exceptions.HTTPError(message, response=response)


@tagged('post_install', '-at_install', 'amazon_order_import_pagination')
class TestOrderImportPaginationTokenExpiry(TransactionCase):
    """Amazon's NextToken can expire between runs of a capped/continuation
    job. The job must restart searchOrders from the last processed order's
    date instead of failing outright."""

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create({'name': 'Pagination Test Co'})
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Pagination Test Instance', 'company_id': self.company.id,
            'seller_id': 'PAGINATION-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU',
            'region': 'eu', 'refresh_token': 'mock-refresh',
            'client_id': 'mock-client', 'client_secret': 'mock-secret',
        })
        self.job = self.env['amazon.order.import.job'].sudo().create({
            'instance_id': self.instance.id,
            'date_from': fields.Datetime.now() - timedelta(days=30),
            'date_to': fields.Datetime.now(),
            'next_token': 'stale-token-abc',
            'state': 'running',
        })

    def test_detects_expired_pagination_token_error(self):
        exc = _http_error(400, 'InvalidInput', 'The paginationToken has expired')
        self.assertTrue(self.job._is_expired_pagination_token_error(exc))

    def test_does_not_misclassify_other_invalid_input_errors(self):
        exc = _http_error(
            400, 'InvalidInput',
            'CreatedBefore must be at least 2 minutes before current time',
        )
        self.assertFalse(self.job._is_expired_pagination_token_error(exc))

    def test_does_not_misclassify_non_400_errors(self):
        exc = _http_error(429, 'QuotaExceeded', 'Too many requests')
        self.assertFalse(self.job._is_expired_pagination_token_error(exc))

    def test_expired_token_resets_cursor_and_resumes_from_last_processed_date(self):
        last_date = fields.Datetime.now() - timedelta(days=5)
        self.job.write({'last_processed_purchase_date': last_date})
        exc = _http_error(400, 'InvalidInput', 'The paginationToken has expired')
        self.job._handle_expired_pagination_token(exc)
        self.assertFalse(self.job.next_token)
        self.assertEqual(self.job.date_from, last_date)
        self.assertEqual(self.job.state, 'running')
        self.assertTrue(self.job.next_run_at)
        self.assertEqual(self.job.pagination_retry_count, 1)

    def test_falls_back_to_original_date_from_when_nothing_processed_yet(self):
        original_date_from = self.job.date_from
        exc = _http_error(400, 'InvalidInput', 'The paginationToken has expired')
        self.job._handle_expired_pagination_token(exc)
        self.assertEqual(self.job.date_from, original_date_from)

    def test_gives_up_after_max_retries(self):
        self.job.write({'pagination_retry_count': 3})
        exc = _http_error(400, 'InvalidInput', 'The paginationToken has expired')
        self.job._handle_expired_pagination_token(exc)
        self.assertEqual(self.job.state, 'failed')
