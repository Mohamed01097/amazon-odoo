"""QA-012B financial dispatch safety verification.

Reuses the existing, already-thorough `_CODSafetyBase` fixture from
test_shopify_bosta_cod_safety.py (ambiguous-gateway/partial-payment/
total-mismatch blocking is already covered there and is not repeated here).

This file targets exactly the six QA-012B checks that weren't already
covered by name:
  1. Negative COD amounts can never be sent to Bosta.
  2. Malformed payment amounts block booking instead of producing a bad
     payload.
  3. (ambiguous payments -- already covered, not repeated)
  4. A legitimate zero-value order dispatches correctly, COD 0.
  5. A Shopify order cancelled after import cannot be dispatched -- this one
     starts as a REPRODUCTION of a genuine gap found during this
     verification pass, then becomes the regression test for the fix.
  6. The payment-status check is proven fresh per call, never cached.

All Shopify/Bosta calls are mocked. No real API is ever reached, no real
shipment is created.
"""
from unittest.mock import patch

from .test_shopify_bosta_cod_safety import (
    _CODSafetyBase, _payment_details, _txn,
    TOKEN_PATCH_TARGET, GRAPHQL_PATCH_TARGET, BOSTA_CREATE_PATH, _graphql_router,
)
from odoo.addons.sdlc_shopify_connector.tests.test_shopify_order_import_job import (
    build_line_item, build_order_payload,
)


class TestFinancialDispatchSafetyQA012B(_CODSafetyBase):

    def test_01_negative_outstanding_never_produces_a_negative_cod(self):
        """A negative totalOutstandingSet (Shopify over-collected / a refund
        dropped it below zero) must never be forwarded to Bosta as-is --
        the existing `outstanding <= 0: return 0` branch already clamps
        this; this test proves it with a literal negative value, not just
        exactly zero.
        """
        self._seed_stock(10)
        order = self._import_order(9101, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, -50.0, []),
        )
        self.assertEqual(job.state, 'done')
        create_mock.assert_called_once()
        self.assertEqual(create_mock.call_args.args[0]['cod'], 0)
        self.assertGreaterEqual(create_mock.call_args.args[0]['cod'], 0)

    def test_02_malformed_outstanding_amount_blocks_booking(self):
        """A non-numeric amount from Shopify's own live response must raise,
        not silently coerce to 0 or crash the whole cron batch.
        """
        self._seed_stock(10)
        order = self._import_order(9102, financial_status='PENDING')
        total = round(order.amount_total, 2)
        bad_response = {'order': {
            'currentTotalPriceSet': {'shopMoney': {'amount': str(total), 'currencyCode': 'EGP'}},
            'totalOutstandingSet': {'shopMoney': {'amount': 'not-a-number', 'currencyCode': 'EGP'}},
            'transactions': [],
        }}
        job, create_mock = self._enqueue_and_run_cod_check(order, cod_response=bad_response)
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'draft')  # retryable: might be a transient Shopify glitch
        self.assertEqual(job.retry_count, 1)
        self.assertIn('non-numeric', job.last_error_message.lower())

    def test_03_legitimate_zero_value_order_dispatches_with_cod_zero(self):
        """A 100%-discounted / free order is legitimate, not invalid data --
        it must still reach a real (mocked) dispatch with cod=0, not be
        blocked just because every amount involved is zero.
        """
        self._seed_stock(10)
        job_import = self.env['shopify.order.import.job'].create({
            'instance_id': self.shopify_instance.id,
            'shopify_order_id': '9103',
            'shopify_order_gid': 'gid://shopify/Order/9103',
        })
        line = build_line_item(sku='COD-SKU-1', qty=1, original=0.0, discounted=0.0)
        address = {
            'firstName': 'Test', 'lastName': 'Buyer', 'name': 'Test Buyer',
            'address1': '10 Maadi St', 'address2': None, 'city': 'Cairo',
            'provinceCode': None, 'countryCodeV2': 'EG', 'zip': None,
            'phone': '01000000000', 'company': None,
        }
        payload = build_order_payload(
            order_id=9103, line_items=[line], email='codbuyer9103@example.com',
            address=address, financial_status='PAID', total=0.0,
        )
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(payload)):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        job_import.invalidate_recordset()
        order = job_import.sale_order_id
        self.assertTrue(order)

        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(0.0, 0.0, []),
        )
        self.assertEqual(job.state, 'done')
        create_mock.assert_called_once()
        self.assertEqual(create_mock.call_args.args[0]['cod'], 0)

    def test_04_order_cancelled_after_import_is_blocked_from_dispatch(self):
        """QA-012B found this was a genuine gap: PAYMENT_STATUS_QUERY didn't
        request cancellation status, and a cancelled order's outstanding
        balance is typically zeroed by Shopify, which satisfied the plain
        "outstanding <= 0: nothing to collect" branch -- letting a real
        courier dispatch go out for an order nobody wants delivered.
        Reproduced with cod=0 actually dispatching before the fix below;
        now PAYMENT_STATUS_QUERY also requests ``cancelledAt`` and
        _compute_shopify_cod checks it first, before any amount logic.
        """
        self._seed_stock(10)
        order = self._import_order(9104, financial_status='PENDING')
        total = round(order.amount_total, 2)
        cod_response = _payment_details(total, 0.0, [])
        cod_response['order']['cancelledAt'] = '2026-12-16T09:00:00Z'
        job, create_mock = self._enqueue_and_run_cod_check(order, cod_response=cod_response)
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'failed')  # not retryable: a cancelled order won't un-cancel
        self.assertIn('cancelled', job.last_error_message.lower())


class TestFreshVerificationQA012B(_CODSafetyBase):

    def test_05_payment_status_is_re_checked_live_on_every_attempt_not_cached(self):
        """Two attempts (first blocked, second allowed) on the SAME job must
        each trigger their own live GraphQL call with their own distinct
        response -- proving nothing from the first attempt is cached or
        reused for the second.
        """
        self._seed_stock(10)
        order = self._import_order(9105, financial_status='PENDING')
        total = round(order.amount_total, 2)

        job, create_mock_1 = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'PENDING', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        create_mock_1.assert_not_called()
        self.assertEqual(job.state, 'draft')
        job.sudo().write({'next_run_at': False})

        job, create_mock_2 = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'PENDING', 'Cash on Delivery (COD)', total),
            ]),
        )
        create_mock_2.assert_called_once()
        self.assertEqual(create_mock_2.call_args.args[0]['cod'], total)
        self.assertEqual(job.state, 'done')
