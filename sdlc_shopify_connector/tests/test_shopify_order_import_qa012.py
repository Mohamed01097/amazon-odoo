"""QA-012 targeted regression coverage.

Four areas, matching the QA-012 task exactly:
  1. Cancellation safety -- a Shopify order already cancelled before its
     first import attempt must never become a sale order, regardless of
     which path discovered it (webhook, recovery sweep, manual retry,
     delayed processing).
  2. API reliability -- the actual `requests.Timeout` exception class
     (not just `ConnectionError`), and that a transient failure followed
     by a successful retry never produces a duplicate order.
  3. Transaction isolation -- one failing job in a batch must not roll
     back or otherwise affect unrelated jobs in the same cron run.
  4. Webhook/recovery edge cases -- a delayed webhook racing the recovery
     sweep for the same order, and the 100-page recovery cap never
     advancing the checkpoint past unprocessed orders.
  5. Financial edge cases -- zero, negative, and malformed totals.

All external calls are mocked at the same `request_access_token`/
`graphql_request` seam the rest of the suite already uses. No live network
call is ever made.
"""
import requests
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from .test_shopify_order_import_job import build_order_payload, money_set, build_line_item
from .test_shopify_missed_order_recovery import orders_page, order_node

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'


class _QA012Base(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'QA-012 Test Store',
            'shop_domain': 'qa012.myshopify.com',
            'client_id': 'cid',
            'client_secret': 'csecret',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'QA-012 Test Product',
            'default_code': 'SHOP-SKU-1',
            'is_storable': True,
            'list_price': 50.0,
        })

    def _create_job(self, order_id, webhook_id='wh-qa012'):
        return self.env['shopify.order.import.job'].create({
            'instance_id': self.instance.id,
            'shopify_order_id': str(order_id),
            'shopify_order_gid': f'gid://shopify/Order/{order_id}',
            'shopify_webhook_id': webhook_id,
        })

    def _run_cron(self, payloads):
        """payloads: a single dict, or a list for successive GraphQL calls."""
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders,read_customers', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=payloads if isinstance(payloads, list) else [payloads]):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()

    def _run_recovery(self, side_effect):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=side_effect):
            self.env['shopify.order.import.job'].cron_recover_missed_orders()


@tagged('post_install', '-at_install')
class TestCancellationSafetyQA012(_QA012Base):

    def _cancelled_payload(self, order_id):
        payload = build_order_payload(order_id=order_id, financial_status='VOIDED')
        payload['order']['cancelledAt'] = '2026-12-16T08:05:00Z'
        return payload

    def test_01_cancelled_order_via_webhook_path_creates_no_sale_order(self):
        job = self._create_job(order_id=5001, webhook_id='wh-5001')
        self._run_cron(self._cancelled_payload(5001))

        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)
        self.assertIn('cancelled', job.last_error_message.lower())
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '5001')]))
        self.assertFalse(self.env['stock.picking'].search([('origin', 'like', '5001')]))

    def test_02_cancelled_order_discovered_by_recovery_creates_no_sale_order(self):
        # Recovery's list query doesn't carry cancellation status (QA-011
        # finding) -- it queues the job exactly like a webhook would. The
        # safety check lives at _process_job() time, so it must still catch
        # this when the job is actually processed.
        self._run_recovery(side_effect=[orders_page([order_node(5002, '2026-12-08T10:00:00Z')])])
        job = self.env['shopify.order.import.job'].search([('shopify_order_id', '=', '5002')])
        self.assertTrue(job)
        self.assertFalse(job.shopify_webhook_id)  # confirms this is the recovery path

        self._run_cron(self._cancelled_payload(5002))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_03_ignored_job_is_terminal_and_never_reprocessed(self):
        job = self._create_job(order_id=5003, webhook_id='wh-5003')
        self._run_cron(self._cancelled_payload(5003))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.next_run_at)

        # A second cron pass must not touch it again: the claim SQL only
        # selects state='draft'. Mock a payload that WOULD create an order if
        # it were (wrongly) reprocessed, to prove it genuinely isn't.
        self._run_cron(build_order_payload(order_id=5003))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_04_duplicate_webhook_for_already_ignored_order_is_a_noop(self):
        job = self._create_job(order_id=5004, webhook_id='wh-5004-a')
        self._run_cron(self._cancelled_payload(5004))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')

        Job = self.env['shopify.order.import.job']
        second = Job._queue_job(self.instance, '5004', 'gid://shopify/Order/5004', 'wh-5004-b')
        self.assertFalse(second)  # existing row (order-id dedupe) found, no new job
        self.assertEqual(Job.search_count([('shopify_order_id', '=', '5004')]), 1)

    def test_05_recovery_sweep_does_not_requeue_an_already_ignored_order(self):
        job = self._create_job(order_id=5005, webhook_id='wh-5005')
        self._run_cron(self._cancelled_payload(5005))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')

        self._run_recovery(side_effect=[orders_page([order_node(5005, '2026-12-08T10:00:00Z')])])
        Job = self.env['shopify.order.import.job']
        self.assertEqual(Job.search_count([('shopify_order_id', '=', '5005')]), 1)

    def test_06_manual_retry_of_a_cancelled_order_still_blocks_creation(self):
        """Even if an 'ignored' job were manually reset to 'draft' (the retry
        idiom used for 'failed' jobs), the check lives at _process_job()'s one
        choke point -- so re-running it against the same still-cancelled
        order must still produce no sale order, not a stale bypass.
        """
        job = self._create_job(order_id=5006, webhook_id='wh-5006')
        self._run_cron(self._cancelled_payload(5006))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')

        job.sudo().write({'state': 'draft', 'retry_count': 0})
        self._run_cron(self._cancelled_payload(5006))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_07_valid_non_cancelled_order_still_imports_normally(self):
        job = self._create_job(order_id=5007, webhook_id='wh-5007')
        self._run_cron(build_order_payload(order_id=5007))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)
        self.assertEqual(job.sale_order_id.state, 'sale')


@tagged('post_install', '-at_install')
class TestApiReliabilityQA012(_QA012Base):

    def test_08_actual_timeout_exception_is_retried_not_fatal(self):
        job = self._create_job(order_id=5101, webhook_id='wh-5101')
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders,read_customers', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=requests.Timeout("timed out")):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()

        job.invalidate_recordset()
        self.assertEqual(job.state, 'draft')  # not 'failed' on the first attempt -- retry scheduled
        self.assertTrue(job.next_run_at)
        self.assertEqual(job.retry_count, 1)
        self.assertTrue(job.last_error_message)

    def test_09_timeout_then_successful_retry_creates_exactly_one_order(self):
        job = self._create_job(order_id=5102, webhook_id='wh-5102')
        job.sudo().write({'next_run_at': False})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders,read_customers', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=requests.Timeout("timed out")):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        job.invalidate_recordset()
        self.assertFalse(job.sale_order_id)

        job.sudo().write({'next_run_at': False})
        self._run_cron(build_order_payload(order_id=5102))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertEqual(
            self.env['sale.order'].search_count([('shopify_order_id', '=', '5102')]), 1,
        )


@tagged('post_install', '-at_install')
class TestTransactionIsolationQA012(_QA012Base):

    def test_10_one_failing_job_in_a_batch_does_not_affect_siblings(self):
        job_a = self._create_job(order_id=5201, webhook_id='wh-5201')
        job_fail = self._create_job(order_id=5202, webhook_id='wh-5202')
        job_c = self._create_job(order_id=5203, webhook_id='wh-5203')

        # job_fail's order references a SKU with no product mapping, which
        # _resolve_product raises ValueError for -- inside its own savepoint.
        payload_fail = build_order_payload(
            order_id=5202, line_items=[build_line_item(sku='NO-SUCH-SKU')],
        )

        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders,read_customers', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=[
                 build_order_payload(order_id=5201),
                 payload_fail,
                 build_order_payload(order_id=5203),
             ]):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()

        job_a.invalidate_recordset()
        job_fail.invalidate_recordset()
        job_c.invalidate_recordset()

        self.assertEqual(job_a.state, 'done')
        self.assertTrue(job_a.sale_order_id)
        self.assertEqual(job_a.sale_order_id.state, 'sale')

        self.assertEqual(job_c.state, 'done')
        self.assertTrue(job_c.sale_order_id)
        self.assertEqual(job_c.sale_order_id.state, 'sale')

        self.assertEqual(job_fail.state, 'draft')  # retryable failure, not consumed yet as 'failed'
        self.assertFalse(job_fail.sale_order_id)
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '5202')]))


@tagged('post_install', '-at_install')
class TestWebhookRecoveryEdgeCasesQA012(_QA012Base):

    def test_11_delayed_webhook_racing_recovery_sweep_creates_only_one_job(self):
        Job = self.env['shopify.order.import.job']
        # Recovery discovers it first.
        self._run_recovery(side_effect=[orders_page([order_node(5301, '2026-12-08T10:00:00Z')])])
        self.assertEqual(Job.search_count([('shopify_order_id', '=', '5301')]), 1)

        # The "delayed" webhook for the same order arrives after.
        second = Job._queue_job(self.instance, '5301', 'gid://shopify/Order/5301', 'wh-5301-delayed')
        self.assertFalse(second)
        self.assertEqual(Job.search_count([('shopify_order_id', '=', '5301')]), 1)

    def test_12_recovery_hitting_the_page_cap_does_not_advance_the_checkpoint(self):
        from odoo.addons.sdlc_shopify_connector.models.shopify_instance import MAX_RECOVERY_PAGES
        self.instance.sudo().write({'last_recovery_checkpoint_at': '2026-12-01 00:00:00'})

        # Every page reports hasNextPage=True, with a real cursor, so the
        # loop never breaks and the page cap is genuinely exhausted.
        pages = [
            orders_page(
                [order_node(5400 + i, '2026-12-08T10:00:00Z')],
                has_next=True, end_cursor=f'cursor-{i}',
            )
            for i in range(MAX_RECOVERY_PAGES)
        ]
        self._run_recovery(side_effect=pages)

        self.assertEqual(str(self.instance.last_recovery_checkpoint_at), '2026-12-01 00:00:00')
        log = self.env['shopify.sync.log'].search(
            [('operation', '=', 'missed_order_recovery')], order='id desc', limit=1,
        )
        self.assertEqual(log.state, 'failed')


@tagged('post_install', '-at_install')
class TestFinancialEdgeCasesQA012(_QA012Base):

    def test_13_legitimate_zero_total_order_still_imports_but_is_flagged_for_review(self):
        """A free/100%-discounted order is legitimate, not invalid data. It
        must still import -- never silently rejected -- but the existing
        'no reported total' branch always flags it for review regardless of
        policy. This documents current behaviour; no policy change made.
        """
        job = self._create_job(order_id=5501, webhook_id='wh-5501')
        payload = build_order_payload(
            order_id=5501, line_items=[build_line_item(sku='SHOP-SKU-1', qty=1, original=0.0, discounted=0.0)],
            total=0.0,
        )
        self._run_cron(payload)
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)
        self.assertEqual(job.sale_order_id.state, 'sale')
        self.assertTrue(job.sale_order_id.shopify_review_needed)

    def test_14_negative_total_matching_odoo_computation_imports_without_blocking(self):
        """A negative total (e.g. a pure-credit/adjustment order) that is
        internally consistent with its own line items must not be blocked
        just for being negative -- only a genuine mismatch should matter.
        """
        job = self._create_job(order_id=5502, webhook_id='wh-5502')
        line = build_line_item(sku='SHOP-SKU-1', qty=1, original=-20.0, discounted=-20.0)
        payload = build_order_payload(order_id=5502, line_items=[line], total=-20.0)
        self._run_cron(payload)
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)
        self.assertFalse(job.sale_order_id.shopify_review_needed)

    def test_15_malformed_total_string_is_treated_as_missing_not_a_crash(self):
        """_money() already catches non-numeric amounts and returns 0.0,
        which _verify_total treats as 'Shopify sent no total' -- flagged for
        review, not a crashed job and not a silently wrong total.
        """
        job = self._create_job(order_id=5503, webhook_id='wh-5503')
        payload = build_order_payload(order_id=5503)
        payload['order']['totalPriceSet'] = {'shopMoney': {'amount': 'not-a-number', 'currencyCode': 'EGP'}}
        self._run_cron(payload)
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)
        self.assertTrue(job.sale_order_id.shopify_review_needed)
