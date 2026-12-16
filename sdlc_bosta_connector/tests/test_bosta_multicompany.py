"""Multi-company record-rule coverage for the address catalogue, plus
(PROD-003B) the credential and job-queue models.

bosta.city/zone/district previously had access rights (the CSV) but no
``ir.rule``, so a user in one company could read another company's cached
Bosta catalogue. These tests run as a real internal user, not the superuser,
because ``ir.rule`` is enforced for non-superuser users only.

PROD-003B note: a PROD-003 ad-hoc test claimed bosta.instance/shipment.job/
sync.log/tracking.event.job leaked across companies. Re-investigation found
the ``ir.rule`` records for all four were already correct
(security/security.xml) -- the original claim came from a test-script bug
(``res.company.search([], limit=1)`` with no explicit order, which silently
picked up a *different*, previously-committed company once more than one
existed in that ad-hoc session, rather than the intended "own" company).
These tests close the actual gap, which was the *absence of a regression
test*, not the isolation itself -- using the same proven ``cls.env.company``
pattern the existing city/zone/district tests above already rely on.
"""
from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestBostaMultiCompany(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.other_company = cls.env['res.company'].create({'name': 'Bosta Other Co'})

        cls.own_instance = cls.env['bosta.instance'].create({
            'name': 'Own Instance', 'company_id': cls.env.company.id,
        })
        cls.other_instance = cls.env['bosta.instance'].create({
            'name': 'Other Instance', 'company_id': cls.other_company.id,
        })

        cls.own_city = cls.env['bosta.city'].create({
            'name': 'Own City', 'bosta_id': 'own-c1',
            'instance_id': cls.own_instance.id,
        })
        cls.other_city = cls.env['bosta.city'].create({
            'name': 'Other City', 'bosta_id': 'other-c1',
            'instance_id': cls.other_instance.id,
        })
        cls.own_zone = cls.env['bosta.zone'].create({
            'name': 'Own Zone', 'city_id': cls.own_city.id,
        })
        cls.other_zone = cls.env['bosta.zone'].create({
            'name': 'Other Zone', 'city_id': cls.other_city.id,
        })
        cls.own_district = cls.env['bosta.district'].create({
            'name': 'Own District', 'zone_id': cls.own_zone.id,
        })
        cls.other_district = cls.env['bosta.district'].create({
            'name': 'Other District', 'zone_id': cls.other_zone.id,
        })

        cls.scoped_user = cls.env['res.users'].create({
            'name': 'Bosta Scoped User',
            'login': 'bosta_scoped_user_test',
            'group_ids': [(6, 0, [
                cls.env.ref('sdlc_bosta_connector.group_bosta_user').id,
            ])],
            'company_ids': [(6, 0, [cls.env.company.id])],
            'company_id': cls.env.company.id,
        })

    def test_city_is_scoped_by_company(self):
        visible = self.env['bosta.city'].with_user(self.scoped_user).search([])
        self.assertIn(self.own_city, visible)
        self.assertNotIn(self.other_city, visible)

    def test_zone_is_scoped_by_company(self):
        """Zone has no company_id of its own; scoping follows city->instance."""
        visible = self.env['bosta.zone'].with_user(self.scoped_user).search([])
        self.assertIn(self.own_zone, visible)
        self.assertNotIn(self.other_zone, visible)

    def test_district_is_scoped_by_company(self):
        visible = self.env['bosta.district'].with_user(self.scoped_user).search([])
        self.assertIn(self.own_district, visible)
        self.assertNotIn(self.other_district, visible)

    def test_scoped_user_cannot_read_other_companys_city_by_id(self):
        """Direct id access must be blocked too, not only search filtering."""
        with self.assertRaises(Exception):
            self.other_city.with_user(self.scoped_user).read(['name'])

    def test_scoped_user_can_still_read_own_company_city(self):
        record = self.own_city.with_user(self.scoped_user)
        self.assertEqual(record.name, 'Own City')


@tagged('post_install', '-at_install')
class TestBostaMultiCompanyJobModels(TransactionCase):
    """PROD-003B: closes the missing-coverage gap for bosta.instance,
    bosta.shipment.job, bosta.sync.log, and bosta.tracking.event.job --
    see the module docstring above for why this isn't a defect fix.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.other_company = cls.env['res.company'].create({'name': 'Bosta Other Co 2'})

        cls.own_instance = cls.env['bosta.instance'].create({
            'name': 'Own Instance 2', 'company_id': cls.env.company.id,
            'api_key': 'own-key', 'webhook_secret': 'own-wh-secret',
        })
        cls.other_instance = cls.env['bosta.instance'].create({
            'name': 'Other Instance 2', 'company_id': cls.other_company.id,
        })

        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.product = cls.env['product.product'].create({
            'name': 'MC Test Product', 'is_storable': True,
        })
        cls.partner = cls.env['res.partner'].create({'name': 'MC Test Customer'})
        cls.own_picking = cls.env['stock.picking'].create({
            'picking_type_id': cls.warehouse.out_type_id.id,
            'location_id': cls.warehouse.lot_stock_id.id,
            'location_dest_id': cls.env.ref('stock.stock_location_customers').id,
            'partner_id': cls.partner.id,
            'move_ids': [Command.create({
                'product_id': cls.product.id, 'product_uom_qty': 1,
                'product_uom': cls.product.uom_id.id,
                'location_id': cls.warehouse.lot_stock_id.id,
                'location_dest_id': cls.env.ref('stock.stock_location_customers').id,
            })],
        })
        cls.own_job = cls.env['bosta.shipment.job'].sudo().create({
            'picking_id': cls.own_picking.id, 'instance_id': cls.own_instance.id,
        })
        cls.own_log = cls.env['bosta.sync.log'].sudo().log_start(
            cls.own_instance, 'create_shipment',
        )
        cls.own_event = cls.env['bosta.tracking.event.job'].sudo().create({
            'instance_id': cls.own_instance.id, 'payload_json': '{}',
            'tracking_number': 'OWN-T', 'bosta_delivery_id': 'OWN-D',
        })

        cls.other_user = cls.env['res.users'].create({
            'name': 'Bosta Other Co Manager', 'login': 'bosta_other_co_mgr_test',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_bosta_connector.group_bosta_manager').id,
                cls.env.ref('base.group_user').id,
            ])],
            'company_id': cls.other_company.id,
            'company_ids': [Command.set([cls.other_company.id])],
        })

    def test_instance_is_scoped_by_company(self):
        visible = self.env['bosta.instance'].with_user(self.other_user).search([])
        self.assertNotIn(self.own_instance, visible)
        with self.assertRaises(AccessError):
            self.own_instance.with_user(self.other_user).write_date

    def test_shipment_job_is_scoped_by_company(self):
        visible = self.env['bosta.shipment.job'].with_user(self.other_user).search([])
        self.assertNotIn(self.own_job, visible)
        with self.assertRaises(AccessError):
            self.own_job.with_user(self.other_user).write_date

    def test_sync_log_is_scoped_by_company(self):
        visible = self.env['bosta.sync.log'].with_user(self.other_user).search([])
        self.assertNotIn(self.own_log, visible)
        with self.assertRaises(AccessError):
            self.own_log.with_user(self.other_user).write_date

    def test_tracking_event_job_is_scoped_by_company(self):
        visible = self.env['bosta.tracking.event.job'].with_user(self.other_user).search([])
        self.assertNotIn(self.own_event, visible)
        with self.assertRaises(AccessError):
            self.own_event.with_user(self.other_user).write_date

    def test_a_manager_can_still_read_their_own_companys_records(self):
        own_company_manager = self.env['res.users'].create({
            'name': 'Own Co Manager', 'login': 'bosta_own_co_mgr_test',
            'group_ids': [Command.set([
                self.env.ref('sdlc_bosta_connector.group_bosta_manager').id,
                self.env.ref('base.group_user').id,
            ])],
            'company_id': self.env.company.id,
            'company_ids': [Command.set([self.env.company.id])],
        })
        self.assertEqual(self.own_instance.with_user(own_company_manager).name, 'Own Instance 2')
        self.assertTrue(self.own_job.with_user(own_company_manager).id)


@tagged('post_install', '-at_install')
class TestBostaCredentialFieldProtectionProd003B(TransactionCase):
    """PROD-003B: api_key/api_token/webhook_secret now carry field-level
    ``groups='base.group_system'``, matching the amazon.instance /
    shopify.instance precedent. Model-level read access alone was proven
    (PROD-003) to let an ordinary ``stock.group_stock_user`` read these
    raw values; field-level restriction is the actual fix for that.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['bosta.instance'].create({
            'name': 'Credential Test Instance', 'company_id': cls.env.company.id,
            'api_key': 'real-key', 'webhook_secret': 'real-wh-secret',
            'dispatch_mode': 'manual',
        })
        cls.warehouse_user = cls.env['res.users'].create({
            'name': 'Warehouse Staff (cred test)', 'login': 'wh_staff_cred_test',
            'group_ids': [Command.set([
                cls.env.ref('stock.group_stock_user').id,
                cls.env.ref('base.group_user').id,
            ])],
        })
        cls.manager_user = cls.env['res.users'].create({
            'name': 'Bosta Manager (cred test)', 'login': 'bosta_mgr_cred_test',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_bosta_connector.group_bosta_manager').id,
                cls.env.ref('base.group_user').id,
            ])],
        })
        cls.technical_admin_user = cls.env['res.users'].create({
            'name': 'Bosta Technical Admin (cred test)', 'login': 'bosta_tech_cred_test',
            'group_ids': [Command.set([
                cls.env.ref('sdlc_bosta_connector.group_bosta_technical_admin').id,
                cls.env.ref('base.group_user').id,
            ])],
        })

    def test_warehouse_user_cannot_read_api_key(self):
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.warehouse_user).api_key

    def test_warehouse_user_cannot_read_webhook_secret(self):
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.warehouse_user).webhook_secret

    def test_manager_alone_still_cannot_read_credentials(self):
        """base.group_system (technical-admin tier) is required, not just
        manager -- managers keep full operational control without raw
        secret visibility, matching the pre-existing access_token pattern.
        """
        with self.assertRaises(AccessError):
            _ = self.instance.with_user(self.manager_user).api_key

    def test_technical_admin_can_read_credentials(self):
        self.assertEqual(self.instance.with_user(self.technical_admin_user).api_key, 'real-key')

    def test_internal_sudo_paths_unaffected(self):
        """_get_api_key()/_get_webhook_headers() already read through
        self.sudo() -- confirm the field restriction doesn't break them.
        """
        self.assertEqual(self.instance._get_api_key(), 'real-key')
        self.assertEqual(self.instance._get_webhook_headers(), {'Authorization': 'real-wh-secret'})

    def test_manual_booking_still_functions_for_a_warehouse_user(self):
        """The field restriction must not break action_send_to_bosta() --
        that path never reads credentials as the calling user at all.
        """
        carrier = self.env['delivery.carrier'].create({
            'name': 'Bosta Standard (cred test)', 'delivery_type': 'bosta',
            'bosta_instance_id': self.instance.id, 'integration_level': 'rate',
            'product_id': self.env['product.product'].create(
                {'name': 'ship cred test', 'type': 'service'}).id,
        })
        warehouse = self.env['stock.warehouse'].search(
            [('company_id', '=', self.env.company.id)], limit=1,
        )
        product = self.env['product.product'].create({'name': 'cred test product', 'is_storable': True})
        partner = self.env['res.partner'].create({'name': 'cred test customer'})
        pick = self.env['stock.picking'].create({
            'picking_type_id': warehouse.out_type_id.id,
            'location_id': warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'partner_id': partner.id, 'carrier_id': carrier.id,
            'move_ids': [Command.create({
                'product_id': product.id, 'product_uom_qty': 1,
                'product_uom': product.uom_id.id,
                'location_id': warehouse.lot_stock_id.id,
                'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            })],
        })
        pick.action_confirm()
        self.env['stock.quant']._update_available_quantity(product, warehouse.lot_stock_id, 1)
        pick.action_assign()
        result = pick.with_user(self.warehouse_user).action_send_to_bosta()
        self.assertEqual(result['params']['type'], 'success')
