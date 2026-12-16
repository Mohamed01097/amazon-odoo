"""PROD-003: amazon.instance's credential fields (refresh_token, client_id,
client_secret, aws_access_key, aws_secret_key) had no field-level
``groups=`` restriction, so any ``group_amazon_user`` (the lowest tier,
intended only to view orders/products) could read the full LWA/AWS
credential set via ``read()``/RPC, despite having no write access to the
record and despite the actual token-using methods already being correctly
gated behind ``_check_amazon_manager_access()``. Model ACL governs
whole-record access, not per-field visibility -- that requires the
field-level ``groups=`` these fields lacked. Fixed with the minimal
addition of ``groups='base.group_system'`` on all five fields, no other
change to this module.
"""
from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestAmazonSecurityProd003(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['amazon.instance'].create({
            'name': 'Security Test Instance',
            'refresh_token': 'refresh-secret', 'client_id': 'cid',
            'client_secret': 'csecret', 'aws_access_key': 'akid',
            'aws_secret_key': 'aksecret',
        })
        cls.low_user = cls.env['res.users'].create({
            'name': 'Low Amazon User', 'login': 'low_amazon_prod003',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_amazon_connector.group_amazon_user').id,
                cls.env.ref('base.group_user').id,
            ])],
        })
        cls.manager_user = cls.env['res.users'].create({
            'name': 'Amazon Manager', 'login': 'mgr_amazon_prod003',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_amazon_connector.group_amazon_manager').id,
                cls.env.ref('base.group_user').id,
            ])],
        })

    def test_01_low_privilege_user_cannot_read_refresh_token(self):
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.low_user).refresh_token

    def test_02_low_privilege_user_cannot_read_client_secret(self):
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.low_user).client_secret

    def test_03_low_privilege_user_cannot_read_aws_keys(self):
        inst = self.instance.with_user(self.low_user)
        with self.assertRaises(AccessError):
            _ = inst.aws_access_key
        with self.assertRaises(AccessError):
            _ = inst.aws_secret_key

    def test_04_manager_alone_still_cannot_read_credentials(self):
        """Matches the Shopify connector's pre-existing access_token
        precedent: base.group_system (technical-admin tier) is required,
        not just manager -- managers retain full operational control
        (test connection, sync settings) without raw secret visibility.
        """
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.manager_user).refresh_token

    def test_05_internal_sudo_paths_still_see_real_values(self):
        """The field restriction must not break the already-correctly-gated
        internal token-exchange path, which operates on a pre-sudo'd
        instance (su=True bypasses field-level groups= exactly like model
        ACL) -- confirmed by reading the value through sudo(), the same
        access pattern amazon_api.get_access_token() actually uses.
        """
        secure = self.instance.sudo()
        self.assertEqual(secure.refresh_token, 'refresh-secret')
        self.assertEqual(secure.client_secret, 'csecret')
