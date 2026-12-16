"""PROD-003: a user holding only the generic ``stock.group_stock_user``
role (any ordinary warehouse user, not Bosta-specific) previously had
model-level write+create access to ``bosta.shipment.job``,
``bosta.tracking.event.job``, and ``bosta.sync.log`` via
``ir.model.access.csv``. This was demonstrated to be a real, exploitable
defect in an isolated test: such a user could fabricate a
``bosta.tracking.event.job`` row claiming "Delivered" for an arbitrary
picking (keyed only by the picking's own predictable name as
``businessReference`` -- no real Bosta identifier, no webhook signature,
no Bosta-specific permission needed at all), and once that row was
processed, it triggered a genuine ``button_validate()`` and real stock
deduction with no courier ever involved.

The fix tightens the three stock_user ACL rows to read-only. These tests
prove both halves: the exploit is now blocked, and the sanctioned
operator workflows (``action_send_to_bosta``, ``action_retry``) still
work for the exact same low-privilege user, because those workflows
already elevate privilege internally via ``.sudo()`` and never depended
on the caller's own direct model permissions.
"""
from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestBostaSecurityProd003(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.instance = cls.env['bosta.instance'].create({
            'name': 'Security Test Instance', 'company_id': cls.env.company.id,
            'dispatch_mode': 'manual', 'shipment_booking_enabled': False,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Security Test Product', 'default_code': 'SEC-SKU', 'is_storable': True,
        })
        cls.ship_product = cls.env['product.product'].create({'name': 'ship', 'type': 'service'})
        cls.carrier = cls.env['delivery.carrier'].create({
            'name': 'Bosta Standard (sec test)', 'delivery_type': 'bosta',
            'bosta_instance_id': cls.instance.id, 'integration_level': 'rate',
            'product_id': cls.ship_product.id,
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Sec Test Customer'})

        # Low-privilege user: ONLY the generic warehouse group -- no Bosta
        # group of any kind. This is the exact profile that must retain
        # legitimate dispatch ability while losing direct record access.
        cls.warehouse_user = cls.env['res.users'].create({
            'name': 'Warehouse Staff (sec test)', 'login': 'wh_staff_prod003',
            'group_ids': [Command.set([
                cls.env.ref('stock.group_stock_user').id,
                cls.env.ref('base.group_user').id,
            ])],
        })

    def _make_picking(self):
        return self.env['stock.picking'].create({
            'picking_type_id': self.warehouse.out_type_id.id,
            'location_id': self.warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'partner_id': self.partner.id, 'carrier_id': self.carrier.id,
            'move_ids': [Command.create({
                'product_id': self.product.id, 'product_uom_qty': 1,
                'product_uom': self.product.uom_id.id,
                'location_id': self.warehouse.lot_stock_id.id,
                'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            })],
        })

    # ------------------------------------------------------------------
    # The exploit, now blocked
    # ------------------------------------------------------------------

    def test_01_warehouse_user_cannot_fabricate_tracking_event(self):
        pick = self._make_picking()
        TEJ = self.env['bosta.tracking.event.job'].with_user(self.warehouse_user)
        with self.assertRaises(AccessError):
            TEJ.create({
                'instance_id': self.instance.id,
                'payload_json': '{"businessReference": "%s"}' % pick.name,
                'tracking_number': 'FORGED-TRACK', 'bosta_delivery_id': 'FORGED-ID',
                'bosta_state_code': 45, 'bosta_state_label': 'Delivered',
            })

    def test_02_warehouse_user_cannot_write_existing_tracking_event(self):
        event = self.env['bosta.tracking.event.job'].sudo().create({
            'instance_id': self.instance.id, 'payload_json': '{}',
            'tracking_number': 'T1', 'bosta_delivery_id': 'D1', 'bosta_state_code': 10,
        })
        Event_as_wh = event.with_user(self.warehouse_user)
        with self.assertRaises(AccessError):
            Event_as_wh.write({'bosta_state_code': 45, 'bosta_state_label': 'Delivered'})

    def test_03_warehouse_user_cannot_write_shipment_job_directly(self):
        pick = self._make_picking()
        job = self.env['bosta.shipment.job'].sudo().create({
            'picking_id': pick.id, 'instance_id': self.instance.id,
        })
        Job_as_wh = job.with_user(self.warehouse_user)
        with self.assertRaises(AccessError):
            Job_as_wh.write({'state': 'done', 'tracking_number': 'FORGED'})

    def test_04_warehouse_user_cannot_create_shipment_job_directly(self):
        pick = self._make_picking()
        Job = self.env['bosta.shipment.job'].with_user(self.warehouse_user)
        with self.assertRaises(AccessError):
            Job.create({'picking_id': pick.id, 'instance_id': self.instance.id})

    def test_05_warehouse_user_cannot_write_sync_log(self):
        log = self.env['bosta.sync.log'].sudo().log_start(self.instance, 'create_shipment')
        Log_as_wh = log.with_user(self.warehouse_user)
        with self.assertRaises(AccessError):
            Log_as_wh.write({'state': 'success'})

    def test_06_delivered_fabrication_cannot_reach_button_validate(self):
        """End-to-end: even simulating the eventual cron pass on a
        fabricated row, it must never get created in the first place.
        """
        pick = self._make_picking()
        pick.action_confirm()
        self.env['stock.quant']._update_available_quantity(
            self.product, self.warehouse.lot_stock_id, 1,
        )
        pick.action_assign()
        self.assertEqual(pick.state, 'assigned')
        TEJ = self.env['bosta.tracking.event.job'].with_user(self.warehouse_user)
        with self.assertRaises(AccessError):
            TEJ.create({
                'instance_id': self.instance.id,
                'payload_json': '{"businessReference": "%s"}' % pick.name,
                'tracking_number': 'FORGED-2', 'bosta_delivery_id': 'FORGED-ID-2',
                'bosta_state_code': 45, 'bosta_state_label': 'Delivered',
            })
        pick.invalidate_recordset()
        self.assertEqual(pick.state, 'assigned')  # never touched

    # ------------------------------------------------------------------
    # Legitimate operator workflows, still functional
    # ------------------------------------------------------------------

    def test_07_warehouse_user_can_still_send_to_bosta(self):
        pick = self._make_picking()
        pick.action_confirm()
        self.env['stock.quant']._update_available_quantity(
            self.product, self.warehouse.lot_stock_id, 1,
        )
        pick.action_assign()
        self.assertEqual(pick.state, 'assigned')
        Pick_as_wh = pick.with_user(self.warehouse_user)
        result = Pick_as_wh.action_send_to_bosta()
        self.assertEqual(result['params']['type'], 'success')
        job = self.env['bosta.shipment.job'].sudo().search([('picking_id', '=', pick.id)])
        self.assertTrue(job)
        self.assertEqual(job.state, 'draft')

    def test_08_warehouse_user_can_still_retry_a_failed_shipment_job(self):
        pick = self._make_picking()
        job = self.env['bosta.shipment.job'].sudo().create({
            'picking_id': pick.id, 'instance_id': self.instance.id,
        })
        job.sudo().write({'state': 'failed', 'last_error_message': 'simulated'})
        Job_as_wh = job.with_user(self.warehouse_user)
        self.assertTrue(Job_as_wh.action_retry())
        job.invalidate_recordset()
        self.assertEqual(job.state, 'draft')

    def test_09_warehouse_user_retains_read_access_for_visibility(self):
        pick = self._make_picking()
        job = self.env['bosta.shipment.job'].sudo().create({
            'picking_id': pick.id, 'instance_id': self.instance.id,
        })
        event = self.env['bosta.tracking.event.job'].sudo().create({
            'instance_id': self.instance.id, 'payload_json': '{}',
            'tracking_number': 'T2', 'bosta_delivery_id': 'D2', 'bosta_state_code': 10,
        })
        # Read-only visibility is preserved -- this is the whole point of
        # tightening to 1,0,0,0 rather than removing the ACL row entirely.
        self.assertEqual(job.with_user(self.warehouse_user).state, 'draft')
        self.assertEqual(event.with_user(self.warehouse_user).bosta_state_code, 10)
