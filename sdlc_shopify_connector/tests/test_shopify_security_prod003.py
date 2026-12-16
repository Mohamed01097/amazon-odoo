"""PROD-003: two Shopify connector security findings and their fixes.

1. ``shopify.order.import.job.action_retry()`` called ``job.sudo().write()``
   with no permission check at all, defeating the model ACL's own intent
   (``group_shopify_user`` has perm_write=0; only manager/technical-admin
   may mutate job state) -- any user, or a direct RPC call, could force a
   failed job back to 'draft' regardless of that ACL. Fixed by adding an
   explicit ``has_group`` check before the sudo'd write.
2. ``shopify.instance.client_id``/``client_secret`` had no field-level
   ``groups=`` restriction, so any ``group_shopify_user`` (the lowest,
   read-only tier) could read the raw secret via ``read()``/RPC despite
   having no write access to the record -- model ACL governs whole-record
   access, not per-field visibility. Fixed by adding
   ``groups='base.group_system'``, mirroring the existing ``access_token``
   field exactly.
"""
from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestShopifySecurityProd003(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'Security Test Store', 'shop_domain': 'sectest.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
            'order_import_enabled': True, 'default_warehouse_id': cls.warehouse.id,
        })
        cls.low_user = cls.env['res.users'].create({
            'name': 'Low Shopify User', 'login': 'low_shopify_prod003',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_shopify_connector.group_shopify_user').id,
                cls.env.ref('base.group_user').id,
            ])],
        })
        cls.manager_user = cls.env['res.users'].create({
            'name': 'Shopify Manager', 'login': 'mgr_shopify_prod003',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_shopify_connector.group_shopify_manager').id,
                cls.env.ref('base.group_user').id,
            ])],
        })

    def _failed_job(self):
        return self.env['shopify.order.import.job'].sudo().create({
            'instance_id': self.instance.id, 'shopify_order_id': '900001',
            'state': 'failed', 'last_error_message': 'simulated',
        })

    def test_01_low_privilege_user_cannot_retry_job(self):
        job = self._failed_job()
        with self.assertRaises(AccessError):
            job.with_user(self.low_user).action_retry()

    def test_02_manager_can_still_retry_job(self):
        job = self._failed_job()
        self.assertTrue(job.with_user(self.manager_user).action_retry())
        job.invalidate_recordset()
        self.assertEqual(job.state, 'draft')
        self.assertEqual(job.retry_count, 0)

    def test_03_technical_admin_can_still_retry_job(self):
        admin_user = self.env['res.users'].create({
            'name': 'Shopify Tech Admin', 'login': 'tech_shopify_prod003',
            'group_ids': [Command.set([
                self.env.ref('sdlc_shopify_connector.group_shopify_technical_admin').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        job = self._failed_job()
        self.assertTrue(job.with_user(admin_user).action_retry())

    def test_04_retry_is_a_noop_on_a_non_failed_job_even_for_a_manager(self):
        job = self.env['shopify.order.import.job'].sudo().create({
            'instance_id': self.instance.id, 'shopify_order_id': '900002', 'state': 'done',
        })
        self.assertTrue(job.with_user(self.manager_user).action_retry())
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')  # untouched -- action_retry skips non-'failed' jobs

    def test_05_low_privilege_user_cannot_read_client_secret(self):
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.low_user).client_secret

    def test_06_low_privilege_user_cannot_read_client_id(self):
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.low_user).client_id

    def test_07_manager_alone_still_cannot_read_client_secret(self):
        """base.group_system (technical-admin tier) is required, matching
        the pre-existing access_token field exactly -- a plain manager gets
        full operational control but not raw secret visibility.
        """
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.manager_user).client_secret

    def test_08_token_refresh_still_works_internally_despite_field_restriction(self):
        """The field-level groups= must not break the legitimate internal
        refresh path, which already runs through self.sudo() (su=True
        bypasses field-level groups= exactly like model ACL).
        """
        secure = self.instance.sudo()
        self.assertEqual(secure.client_id, 'cid')
        self.assertEqual(secure.client_secret, 'csecret')
