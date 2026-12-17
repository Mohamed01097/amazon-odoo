"""PROD-005B: cross-database cutover ownership protection.

Covers ``shopify.instance.production_cutover_at``, the
``shopify.order.ownership.exclusion`` model, and the centralized
ownership check in ``shopify.order.import.job._resolve_ownership`` /
``_process_job``. All external calls are mocked at the same
``request_access_token``/``graphql_request`` seam the rest of the suite
uses. No live network call is ever made.
"""
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged

from .test_shopify_order_import_job import build_order_payload
from .test_shopify_missed_order_recovery import orders_page, order_node

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'


class _OwnershipBase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'PROD-005B Test Store',
            'shop_domain': 'prod005b.myshopify.com',
            'client_id': 'cid',
            'client_secret': 'csecret',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'PROD-005B Test Product',
            'default_code': 'SHOP-SKU-1',
            'is_storable': True,
            'list_price': 50.0,
        })

    def _create_job(self, order_id, webhook_id='wh-prod005b', instance=None):
        return self.env['shopify.order.import.job'].create({
            'instance_id': (instance or self.instance).id,
            'shopify_order_id': str(order_id),
            'shopify_order_gid': f'gid://shopify/Order/{order_id}',
            'shopify_webhook_id': webhook_id,
        })

    def _run_cron(self, payloads):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders,read_customers', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=payloads if isinstance(payloads, list) else [payloads]):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()

    def _run_recovery(self, side_effect, instance=None):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=side_effect):
            self.env['shopify.order.import.job'].cron_recover_missed_orders()

    def _payload(self, order_id, created_at='2026-12-08T12:00:00Z'):
        payload = build_order_payload(order_id=order_id)
        payload['order']['createdAt'] = created_at
        return payload


@tagged('post_install', '-at_install')
class TestUnrestrictedInstanceBehavior(_OwnershipBase):
    """#1 Existing behavior for an instance with no cutover configured."""

    def test_01_unrestricted_instance_imports_regardless_of_order_age(self):
        self.assertFalse(self.instance.production_cutover_at)
        job = self._create_job(6001)
        self._run_cron(self._payload(6001, created_at='2020-01-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)


@tagged('post_install', '-at_install')
class TestCutoverBoundary(_OwnershipBase):
    """#2, #3, #4, #12: the inclusive UTC timestamp boundary itself."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cutover = '2026-12-16 10:00:00'
        cls.instance.sudo().write({
            'production_cutover_at': cls.cutover,
        })

    def test_02_order_before_cutover_with_no_exclusion_is_held_for_review(self):
        job = self._create_job(6002)
        self._run_cron(self._payload(6002, created_at='2026-12-16T09:59:59Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'needs_review')
        self.assertFalse(job.sale_order_id)
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '6002')]))

    def test_03_order_exactly_at_cutover_boundary_is_allowed_inclusive(self):
        job = self._create_job(6003)
        self._run_cron(self._payload(6003, created_at='2026-12-16T10:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)

    def test_04_order_after_cutover_is_allowed(self):
        job = self._create_job(6004)
        self._run_cron(self._payload(6004, created_at='2026-12-16T10:00:01Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)

    def test_12_equivalent_timestamp_with_different_timezone_offset_is_exactly_at_boundary(self):
        """10:00 UTC == 12:00 at +02:00 -- must land on the inclusive boundary,
        not be misclassified as before or after it."""
        job = self._create_job(6012)
        self._run_cron(self._payload(6012, created_at='2026-12-16T12:00:00+02:00'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)


@tagged('post_install', '-at_install')
class TestHistoricalExclusion(_OwnershipBase):
    """#5, #6, #7, #8, #9, #14: the exclusion table and its interactions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cutover = '2026-12-16 10:00:00'
        cls.instance.sudo().write({'production_cutover_at': cls.cutover})

    def _exclude(self, order_id, reason='Already owned by shopify_dev.'):
        return self.env['shopify.order.ownership.exclusion'].sudo().create({
            'instance_id': self.instance.id,
            'shopify_order_id': str(order_id),
            'reason': reason,
        })

    def test_05_recorded_exclusion_blocks_import(self):
        self._exclude(7005)
        job = self._create_job(7005)
        self._run_cron(self._payload(7005, created_at='2026-12-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertIn('another database', job.last_error_message)
        self.assertFalse(job.sale_order_id)

    def test_05b_exclusion_wins_before_cutover(self):
        self._exclude(7006)
        job = self._create_job(7006)
        self._run_cron(self._payload(7006, created_at='2026-12-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_05c_exclusion_wins_exactly_at_cutover(self):
        self._exclude(7006)
        job = self._create_job(7006)
        self._run_cron(self._payload(7006, created_at='2026-12-16T10:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_05d_exclusion_wins_after_cutover(self):
        """Corrected precedence: an explicit exclusion record always
        wins, regardless of the order's authoritative timestamp -- a
        post-cutover order explicitly recorded as owned elsewhere must
        still never be imported here. (Previously, a post-cutover
        timestamp incorrectly overrode the exclusion; fixed.)"""
        self._exclude(7006)
        job = self._create_job(7006)
        self._run_cron(self._payload(7006, created_at='2026-12-20T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertIn('another database', job.last_error_message)
        self.assertFalse(job.sale_order_id)

    def test_05e_exclusion_wins_with_no_cutover_configured(self):
        """An exclusion must remain effective even on an instance with no
        production_cutover_at set at all."""
        unrestricted = self.env['shopify.instance'].create({
            'name': 'PROD-005B Exclusion-Only Store',
            'shop_domain': 'prod005b-exclusion-only.myshopify.com',
            'client_id': 'cid4', 'client_secret': 'csecret4',
            'order_import_enabled': True,
            'default_warehouse_id': self.warehouse.id,
        })
        self.assertFalse(unrestricted.production_cutover_at)
        self.env['shopify.order.ownership.exclusion'].sudo().create({
            'instance_id': unrestricted.id, 'shopify_order_id': '70060',
            'reason': 'Owned by another database; no cutover boundary needed.',
        })
        job = self._create_job(70060, instance=unrestricted)
        self._run_cron(self._payload(70060, created_at='2026-12-20T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_05f_valid_non_excluded_post_cutover_order_still_imports(self):
        """A genuinely new, non-excluded, post-cutover order must still
        import normally -- the exclusion check must not become an
        overly-broad gate."""
        job = self._create_job(7006)
        self._run_cron(self._payload(7006, created_at='2026-12-20T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)

    def test_06_delayed_webhook_for_an_excluded_order_is_still_excluded(self):
        """Webhook delivery timing is irrelevant -- only the order's own
        createdAt and the recorded exclusion matter."""
        self._exclude(7007)
        job = self._create_job(7007, webhook_id='wh-delayed-7007')
        self._run_cron(self._payload(7007, created_at='2026-11-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')

    def test_07_duplicate_webhook_delivery_is_a_no_op(self):
        """Two deliveries for the same order id, one already processed."""
        job1 = self._create_job(7008, webhook_id='wh-a')
        self._run_cron(self._payload(7008, created_at='2026-12-17T00:00:00Z'))
        job1.invalidate_recordset()
        self.assertEqual(job1.state, 'done')
        sale_order = job1.sale_order_id

        # A second delivery for the same order id: _queue_job's own
        # unique-order-id dedupe must refuse to create a second row.
        Job = self.env['shopify.order.import.job']
        second = Job._queue_job(self.instance, '7008', 'gid://shopify/Order/7008', 'wh-b')
        self.assertFalse(second)
        self.assertEqual(Job.search_count([
            ('instance_id', '=', self.instance.id), ('shopify_order_id', '=', '7008'),
        ]), 1)
        self.assertEqual(self.env['sale.order'].search_count([('shopify_order_id', '=', '7008')]), 1)
        self.assertEqual(job1.sale_order_id, sale_order)

    def test_08_recovery_sweep_containing_an_excluded_order_does_not_import_it(self):
        self._exclude(7009)
        self._run_recovery(side_effect=[orders_page([order_node(7009, '2026-11-15T00:00:00Z')])])
        job = self.env['shopify.order.import.job'].search([
            ('instance_id', '=', self.instance.id), ('shopify_order_id', '=', '7009'),
        ])
        self.assertTrue(job)
        self.assertFalse(job.shopify_webhook_id)  # confirms this is the recovery path

        self._run_cron(self._payload(7009, created_at='2026-11-15T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')

    def test_09_manual_retry_of_an_excluded_order_is_a_safe_no_op(self):
        self._exclude(7010)
        job = self._create_job(7010)
        self._run_cron(self._payload(7010, created_at='2026-11-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')

        job.action_retry()  # only acts on state == 'failed'; must be a no-op here
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '7010')]))

    def test_14_unknown_pre_cutover_order_is_preserved_not_discarded(self):
        job = self._create_job(7011)
        self._run_cron(self._payload(7011, created_at='2026-10-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'needs_review')
        self.assertTrue(job.exists())  # the row itself is never deleted
        self.assertTrue(job.last_error_message)
        self.assertFalse(job.sale_order_id)
        # A later duplicate delivery/recovery re-find for the same id is
        # still a safe no-op, exactly like any other terminal state.
        Job = self.env['shopify.order.import.job']
        dup = Job._queue_job(self.instance, '7011', 'gid://shopify/Order/7011', 'wh-dup-7011')
        self.assertFalse(dup)


@tagged('post_install', '-at_install')
class TestOwnershipEdgeCases(_OwnershipBase):
    """#10, #11, #13: configuration timing, malformed input, authorization."""

    def test_10_job_queued_before_cutover_configured_is_still_checked_at_process_time(self):
        """The job is created while the instance has NO cutover configured
        (so it would be 'allowed' if processed right away); the cutover is
        only set afterwards. Because the check reads the instance's
        CURRENT value at process time, not a value cached at queue time,
        it must still apply correctly."""
        self.assertFalse(self.instance.production_cutover_at)
        job = self._create_job(8001)
        self.instance.sudo().write({'production_cutover_at': '2026-12-16 10:00:00'})

        self._run_cron(self._payload(8001, created_at='2026-12-01T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'needs_review')
        self.assertFalse(job.sale_order_id)

    def test_11_missing_creation_timestamp_fails_closed_when_restricted(self):
        """Fail closed reuses the EXISTING retry/backoff failure path
        (``_mark_failed``) rather than new infrastructure -- so one run
        leaves the job retryable ('draft', retry_count incremented), not
        immediately terminal. What matters, and what's asserted here, is
        that it is never silently imported: no sale order is ever
        created, and the reason is recorded."""
        self.instance.sudo().write({'production_cutover_at': '2026-12-16 10:00:00'})
        job = self._create_job(8002)
        payload = self._payload(8002)
        payload['order']['createdAt'] = None
        self._run_cron(payload)
        job.invalidate_recordset()
        self.assertIn(job.state, ('draft', 'failed'))
        self.assertEqual(job.retry_count, 1)
        self.assertFalse(job.sale_order_id)
        self.assertIn('could not be parsed', job.last_error_message)
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '8002')]))

    def test_11b_malformed_creation_timestamp_fails_closed(self):
        self.instance.sudo().write({'production_cutover_at': '2026-12-16 10:00:00'})
        job = self._create_job(8003)
        payload = self._payload(8003)
        payload['order']['createdAt'] = 'not-a-timestamp'
        self._run_cron(payload)
        job.invalidate_recordset()
        self.assertIn(job.state, ('draft', 'failed'))
        self.assertFalse(job.sale_order_id)
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '8003')]))

    def test_13_unauthorized_user_cannot_configure_the_cutover_field(self):
        plain_user = self.env['res.users'].create({
            'name': 'Plain Shopify User', 'login': 'prod005b_plain_user',
            'group_ids': [(6, 0, [
                self.env.ref('sdlc_shopify_connector.group_shopify_user').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        with self.assertRaises(AccessError):
            self.instance.with_user(plain_user).write({'production_cutover_at': '2026-12-16 10:00:00'})
        # A manager, by contrast, is authorized.
        manager_user = self.env['res.users'].create({
            'name': 'Shopify Manager', 'login': 'prod005b_manager_user',
            'group_ids': [(6, 0, [
                self.env.ref('sdlc_shopify_connector.group_shopify_manager').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        self.instance.with_user(manager_user).write({'production_cutover_at': '2026-12-16 10:00:00'})

    def test_13b_unauthorized_user_cannot_create_an_exclusion_record(self):
        plain_user = self.env['res.users'].create({
            'name': 'Plain Shopify User 2', 'login': 'prod005b_plain_user_2',
            'group_ids': [(6, 0, [
                self.env.ref('sdlc_shopify_connector.group_shopify_user').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        with self.assertRaises(AccessError):
            self.env['shopify.order.ownership.exclusion'].with_user(plain_user).create({
                'instance_id': self.instance.id, 'shopify_order_id': '9999',
                'reason': 'attempted by an unauthorized user',
            })


@tagged('post_install', '-at_install')
class TestRollbackSymmetry(_OwnershipBase):
    """#15: the same mechanism, applied to a second ("source") instance,
    protects it from re-importing an order already owned by the target
    after a rollback -- no new code, just the same configuration applied
    in the opposite direction.

    Corrected precedence simplifies this: since an exclusion wins
    unconditionally, the source instance needs NO ``production_cutover_at``
    at all for rollback protection -- recording the duplicated order ids
    as exclusions on the source is sufficient by itself.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.source_instance = cls.env['shopify.instance'].create({
            'name': 'PROD-005B Rollback Source Store',
            'shop_domain': 'prod005b-source.myshopify.com',
            'client_id': 'cid2',
            'client_secret': 'csecret2',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
            # Deliberately NO production_cutover_at -- the exclusion
            # below must still protect this instance on its own.
        })
        cls.env['shopify.order.ownership.exclusion'].sudo().create({
            'instance_id': cls.source_instance.id,
            'shopify_order_id': '9001',
            'reason': 'Already imported into the target database before '
                      'the rollback; must not be re-imported on the source.',
        })

    def test_15_rollback_exclusion_protects_the_source_instance(self):
        self.assertFalse(self.source_instance.production_cutover_at)
        job = self._create_job(9001, instance=self.source_instance)
        self._run_cron(self._payload(9001, created_at='2026-12-18T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertFalse(job.sale_order_id)

    def test_15b_a_non_excluded_order_on_the_same_source_still_imports(self):
        """The rollback exclusion must not become an overly-broad gate on
        the source instance -- an unrelated, non-duplicated order must
        still import normally."""
        job = self._create_job(9003, instance=self.source_instance)
        self._run_cron(self._payload(9003, created_at='2026-12-18T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        self.assertTrue(job.sale_order_id)


@tagged('post_install', '-at_install')
class TestExistingBehaviorPreserved(_OwnershipBase):
    """#16, #17: nothing about cancellation safety or normal imports changed."""

    def test_16_existing_cancelled_order_protection_still_works(self):
        job = self._create_job(10001)
        payload = self._payload(10001)
        payload['order']['cancelledAt'] = '2026-12-16T08:05:00Z'
        self._run_cron(payload)
        job.invalidate_recordset()
        self.assertEqual(job.state, 'ignored')
        self.assertIn('cancelled', job.last_error_message.lower())
        self.assertFalse(job.sale_order_id)

    def test_17_valid_new_order_still_imports_normally_with_cutover_configured(self):
        self.instance.sudo().write({'production_cutover_at': '2026-12-01 00:00:00'})
        job = self._create_job(10002)
        self._run_cron(self._payload(10002, created_at='2026-12-10T00:00:00Z'))
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')
        order = job.sale_order_id
        self.assertTrue(order)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(len(order.order_line), 1)
