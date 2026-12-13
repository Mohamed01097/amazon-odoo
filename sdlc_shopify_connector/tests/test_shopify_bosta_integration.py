"""SHOPIFY-008: Shopify order import feeding the existing, unmodified Bosta
connector. Every test here proves a Shopify-origin order is handled by
Bosta's own pre-existing machinery (action_assign hook, shipment-job queue,
tracking-event processor, state mapping, return/cancel logic) exactly as a
Wix order already is -- nothing here changes Bosta's business rules.

All Bosta/Shopify HTTP calls are mocked. No real Bosta or Shopify API is
ever reached.
"""

from unittest import SkipTest
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from .test_shopify_order_import_job import build_line_item, build_order_payload

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'
BOSTA_CREATE_PATH = 'odoo.addons.sdlc_bosta_connector.models.bosta_api.BostaAPI.create_delivery'


@tagged('post_install', '-at_install')
class _BostaIntegrationBase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'bosta.instance' not in cls.env:
            # sdlc_shopify_connector has no manifest dependency on Bosta
            # (same design as Wix) -- skip cleanly rather than erroring
            # when this optional integration's module isn't installed.
            raise SkipTest("sdlc_bosta_connector is not installed in this database.")
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.bosta_instance = cls.env['bosta.instance'].create({
            'name': 'Bosta Test (Shopify Integration)',
            'api_key': 'test-key-not-real',
            'dispatch_mode': 'automatic',
            'shipment_booking_enabled': True,
            'warehouse_id': cls.warehouse.id,
        })
        cls.delivery_product = cls.env['product.product'].create({
            'name': 'Bosta Shipping Fee (Test)', 'type': 'service', 'invoice_policy': 'order',
        })
        cls.bosta_carrier = cls.env['delivery.carrier'].create({
            'name': 'Bosta Standard (Test)',
            'delivery_type': 'bosta',
            'bosta_instance_id': cls.bosta_instance.id,
            'integration_level': 'rate',
            'product_id': cls.delivery_product.id,
        })
        cls.bosta_city = cls.env['bosta.city'].create({
            'name': 'Cairo', 'other_name': 'القاهرة', 'code': 'EG-01', 'bosta_id': 'c1',
            'instance_id': cls.bosta_instance.id,
        })
        cls.bosta_zone = cls.env['bosta.zone'].create({
            'name': 'Maadi', 'city_id': cls.bosta_city.id, 'bosta_id': 'z1',
            'dropoff_available': True,
        })
        cls.bosta_district = cls.env['bosta.district'].create({
            'name': 'Maadi', 'zone_id': cls.bosta_zone.id, 'bosta_id': 'd1',
            'dropoff_available': True,
        })

        cls.shopify_instance = cls.env['shopify.instance'].create({
            'name': 'Shopify Test Store (Bosta Integration)',
            'shop_domain': 'bosta-integration-test.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
            'default_carrier_id': cls.bosta_carrier.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Bosta-Shopify Test Product', 'default_code': 'BOSTA-SKU-1',
            'is_storable': True, 'list_price': 100.0,
        })

    def _seed_stock(self, qty, product=None):
        self.env['stock.quant']._update_available_quantity(
            product or self.product, self.warehouse.lot_stock_id, qty,
        )

    def _import_order(self, order_id=5001, city='Cairo', neighborhood='Maadi', email=None,
                       qty=1, sku='BOSTA-SKU-1'):
        """``city`` is the Odoo-partner city field, matched by Bosta's
        _match_city against the CITY-level catalogue (governorate-like:
        "Cairo", "Alexandria", ...). ``neighborhood`` is written into the
        street line, matched by _match_zone/_match_district_in_city --
        this mirrors the real, documented pattern (the architecture doc's
        own finding that a real address's neighbourhood sits in a free-text
        field, never in a dedicated "zone" field no address writer uses).
        """
        job = self.env['shopify.order.import.job'].create({
            'instance_id': self.shopify_instance.id,
            'shopify_order_id': str(order_id),
            'shopify_order_gid': f'gid://shopify/Order/{order_id}',
        })
        line = build_line_item(sku=sku, qty=qty, original=100.0)
        address = {
            'firstName': 'Test', 'lastName': 'Buyer', 'name': 'Test Buyer',
            'address1': f'10 {neighborhood} St' if neighborhood else '10 Test St',
            'address2': None, 'city': city,
            'provinceCode': None, 'countryCodeV2': 'EG', 'zip': None,
            'phone': '01000000000', 'company': None,
        }
        payload = build_order_payload(
            order_id=order_id, line_items=[line], email=email or f'buyer{order_id}@example.com',
            address=address,
        )
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, return_value=payload):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        job.invalidate_recordset()
        return job

    def _book_shipment(self, picking, tracking='BST-TRACK-1', delivery_id='dlv-1'):
        # Verified against actual Odoo 19 core (stock.move._action_confirm):
        # the automatic "reservation_method = at_confirm" path calls
        # stock.move._action_assign() directly, never the picking-level
        # action_assign() Bosta overrides -- so the picking IS reserved
        # automatically, but Bosta's own job-queueing hook is not triggered
        # until something calls the PUBLIC picking.action_assign() method.
        # Bosta's own test suite always does this explicitly for exactly
        # this reason; this is pre-existing behavior, identical for Wix,
        # not something introduced or fixed here.
        picking.action_assign()
        # If sdlc_shopify_bosta_bridge (SHOPIFY-009/010) happens to be
        # installed alongside this database, _compute_cod live-verifies a
        # Shopify order's actual payment transactions before booking --
        # mocking a cleanly "fully paid, nothing outstanding" response here
        # keeps this lifecycle helper (reservation/booking mechanics, not
        # COD) working either way. Harmless no-op when the bridge isn't
        # installed: this patch target is simply never consulted then.
        total = round((picking.sale_id.amount_total if picking.sale_id else 0.0), 2)
        with patch(BOSTA_CREATE_PATH, return_value={'_id': delivery_id, 'trackingNumber': tracking}), \
             patch(GRAPHQL_PATCH_TARGET, return_value={'order': {
                 'currentTotalPriceSet': {'shopMoney': {'amount': str(total), 'currencyCode': 'EGP'}},
                 'totalOutstandingSet': {'shopMoney': {'amount': '0', 'currencyCode': 'EGP'}},
                 'transactions': [{
                     'kind': 'SALE', 'status': 'SUCCESS', 'gateway': 'manual',
                     'amountSet': {'shopMoney': {'amount': str(total), 'currencyCode': 'EGP'}},
                 }],
             }}):
            self.env['bosta.shipment.job'].cron_process_shipment_jobs()

    def _deliver(self, tracking='BST-TRACK-1', delivery_id='dlv-1', state=45, timestamp='1700000001'):
        from odoo.addons.sdlc_bosta_connector.models import bosta_state
        state = state if state else bosta_state.STATE_DELIVERED
        payload = {'_id': delivery_id, 'trackingNumber': tracking, 'state': state, 'timeStamp': timestamp}
        self.env['bosta.tracking.event.job'].queue_event(self.bosta_instance, payload)
        self.env['bosta.tracking.event.job'].cron_process_tracking_event_jobs()

    def _terminate(self, tracking='BST-TRACK-1', delivery_id='dlv-1', timestamp='1700000002'):
        from odoo.addons.sdlc_bosta_connector.models import bosta_state
        payload = {
            '_id': delivery_id, 'trackingNumber': tracking,
            'state': bosta_state.STATE_TERMINATED, 'timeStamp': timestamp,
        }
        self.env['bosta.tracking.event.job'].queue_event(self.bosta_instance, payload)
        self.env['bosta.tracking.event.job'].cron_process_tracking_event_jobs()


class TestShopifyBostaCarrierAndAddress(_BostaIntegrationBase):

    # 1 & 2: automatic assignment, and it happened before confirmation
    # (order_vals carried carrier_id into create(), not a later write).
    def test_carrier_automatically_assigned_before_confirmation(self):
        self._seed_stock(10)
        job = self._import_order(order_id=5001)
        order = job.sale_order_id
        self.assertEqual(order.carrier_id, self.bosta_carrier)
        self.assertEqual(order.state, 'sale')

    # 3: delivery order inherits the carrier
    def test_delivery_order_inherits_carrier(self):
        self._seed_stock(10)
        order = self._import_order(order_id=5002).sale_order_id
        self.assertEqual(order.picking_ids.carrier_id, self.bosta_carrier)

    # 4: shipping charge not duplicated by carrier assignment
    def test_shipping_charge_not_duplicated(self):
        self._seed_stock(10)
        order = self._import_order(order_id=5003).sale_order_id
        shipping_lines = order.order_line.filtered(
            lambda l: l.product_id.default_code == 'SHOPIFY-SHIPPING'
        )
        self.assertLessEqual(len(shipping_lines), 1)

    # 5: correct (shipping, not billing) contact used
    def test_correct_shipping_contact_used(self):
        self._seed_stock(10)
        job = self.env['shopify.order.import.job'].create({
            'instance_id': self.shopify_instance.id, 'shopify_order_id': '5004',
            'shopify_order_gid': 'gid://shopify/Order/5004',
        })
        line = build_line_item(sku='BOSTA-SKU-1', qty=1, original=100.0)
        shipping_address = {
            'firstName': 'Ship', 'lastName': 'To', 'name': 'Ship To', 'address1': 'Shipping Address',
            'city': 'Maadi', 'countryCodeV2': 'EG', 'phone': '01011111111', 'address2': None,
            'provinceCode': None, 'zip': None, 'company': None,
        }
        billing_address = {
            'firstName': 'Bill', 'lastName': 'To', 'name': 'Bill To', 'address1': 'Billing Address',
            'city': 'Billing City', 'countryCodeV2': 'EG', 'phone': '01022222222', 'address2': None,
            'provinceCode': None, 'zip': None, 'company': None,
        }
        payload = build_order_payload(order_id=5004, line_items=[line], email='shipvsbill@example.com')
        payload['order']['shippingAddress'] = shipping_address
        payload['order']['billingAddress'] = billing_address
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, return_value=payload):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        job.invalidate_recordset()
        order = job.sale_order_id
        self.assertEqual(order.partner_id.street, 'Shipping Address')
        self.assertNotEqual(order.partner_id.street, 'Billing Address')

    # 6, 7, 8: city / zone / district resolution
    def test_automatic_city_zone_district_resolution(self):
        self._seed_stock(10)
        order = self._import_order(order_id=5005).sale_order_id  # defaults: city='Cairo', neighborhood='Maadi'
        partner = order.partner_id
        self.assertEqual(partner.bosta_city_id, self.bosta_city)
        self.assertEqual(partner.bosta_zone_id, self.bosta_zone)
        self.assertEqual(partner.bosta_district_id, self.bosta_district)

    # 9: Arabic address resolution (reuses Bosta's own normalize_name)
    def test_arabic_city_resolution(self):
        self._seed_stock(10)
        order = self._import_order(order_id=5006, city='القاهره').sale_order_id
        # "القاهره" folds (via Bosta's own normalize_name) to match the
        # city's other_name "القاهرة" -- same mechanism Wix orders rely on.
        self.assertEqual(order.partner_id.bosta_city_id, self.bosta_city)

    # 10: unresolved/ambiguous address -> left unset, never guessed
    def test_unresolved_address_leaves_location_unset(self):
        self._seed_stock(10)
        order = self._import_order(order_id=5007, city='Nowhereville').sale_order_id
        partner = order.partner_id
        self.assertFalse(partner.bosta_city_id)
        self.assertFalse(partner.bosta_zone_id)
        self.assertFalse(partner.bosta_district_id)

    # 11: a manually-set location is never overwritten
    def test_manual_location_is_protected(self):
        self._seed_stock(10)
        other_city = self.env['bosta.city'].create({
            'name': 'Alexandria', 'code': 'EG-02', 'bosta_id': 'c2',
            'instance_id': self.bosta_instance.id,
        })
        existing = self.env['res.partner'].create({
            'name': 'Manual Override Customer', 'email': 'manual-override@example.com',
            'bosta_city_id': other_city.id,
        })
        order = self._import_order(
            order_id=5008, city='Maadi', email='manual-override@example.com',
        ).sale_order_id
        self.assertEqual(order.partner_id, existing)
        self.assertEqual(order.partner_id.bosta_city_id, other_city)  # untouched

    # 12: known, inherited limitation -- existing customer, new address,
    # old Bosta location persists (exactly Wix's own documented trade-off).
    def test_existing_customer_new_address_keeps_old_bosta_location(self):
        self._seed_stock(10)
        first = self._import_order(order_id=5009, email='repeat@example.com').sale_order_id
        self.assertEqual(first.partner_id.bosta_city_id, self.bosta_city)

        other_city = self.env['bosta.city'].create({
            'name': 'Alexandria', 'code': 'EG-02', 'bosta_id': 'c3',
            'instance_id': self.bosta_instance.id,
        })
        other_zone = self.env['bosta.zone'].create({
            'name': 'Stanley', 'city_id': other_city.id, 'bosta_id': 'z3', 'dropoff_available': True,
        })
        second = self._import_order(
            order_id=5010, city='Alexandria', neighborhood='Stanley', email='repeat@example.com',
        ).sale_order_id
        self.assertEqual(second.partner_id, first.partner_id)
        # The contact's address fields were already filled by the first
        # order, so the second order's different city is never written and
        # the Bosta location from the FIRST order persists -- a real,
        # pre-existing limitation inherited from Wix, not introduced here.
        self.assertEqual(second.partner_id.bosta_city_id, self.bosta_city)
        self.assertNotEqual(second.partner_id.bosta_city_id, other_city)

    # 13: no default carrier configured -> no carrier, no Bosta trigger at all
    def test_no_default_carrier_configured(self):
        self._seed_stock(10)
        other_instance = self.env['shopify.instance'].create({
            'name': 'No-Carrier Store', 'shop_domain': 'no-carrier-test.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
            'order_import_enabled': True, 'default_warehouse_id': self.warehouse.id,
            # default_carrier_id intentionally left unset
        })
        job = self.env['shopify.order.import.job'].create({
            'instance_id': other_instance.id, 'shopify_order_id': '5011',
            'shopify_order_gid': 'gid://shopify/Order/5011',
        })
        line = build_line_item(sku='BOSTA-SKU-1', qty=1, original=100.0)
        payload = build_order_payload(order_id=5011, line_items=[line], email='nocarrier@example.com')
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, return_value=payload):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        job.invalidate_recordset()
        order = job.sale_order_id
        self.assertFalse(order.carrier_id)
        order.picking_ids.action_assign()
        self.assertEqual(
            self.env['bosta.shipment.job'].search_count([('picking_id', 'in', order.picking_ids.ids)]), 0,
        )

    # 14: a city belonging to a different bosta.instance is never matched.
    # Note on the actual mechanism (verified, not assumed): the duck-typed
    # hook (_maybe_resolve_bosta_location, identical in Wix) picks "any one
    # active bosta.instance" (search(..., limit=1), not company-filtered by
    # itself) and _match_city then scopes strictly to THAT instance's own
    # catalogue -- so a city on a different instance is invisible whether
    # that instance belongs to another company or is simply a second
    # instance of the same company. This test demonstrates the
    # cross-company case, which is the one most likely to matter in
    # practice; it is the same pre-existing behavior Wix already has.
    def test_company_isolation(self):
        self._seed_stock(10)
        other_company = self.env['res.company'].create({'name': 'Other Co (Bosta Test)'})
        other_bosta_instance = self.env['bosta.instance'].create({
            'name': 'Other Co Bosta', 'company_id': other_company.id,
        })
        self.env['bosta.city'].create({
            'name': 'OnlyInOtherCompany', 'code': 'XX-01', 'bosta_id': 'xx1',
            'instance_id': other_bosta_instance.id,
        })
        order = self._import_order(order_id=5012, city='OnlyInOtherCompany').sale_order_id
        # Resolution is scoped to the ACTIVE bosta.instance found by
        # _maybe_resolve_bosta_location (this company's), so the other
        # company's city is structurally invisible, not just unmatched.
        self.assertFalse(order.partner_id.bosta_city_id)


class TestShopifyBostaShipmentLifecycle(_BostaIntegrationBase):
    """Proves a Shopify-origin picking is driven entirely by Bosta's own,
    unmodified action_assign / shipment-job / tracking-event machinery."""

    # Section 10's exact table, using real stock.quant records and real
    # picking state transitions throughout -- nothing is faked.
    def test_full_lifecycle_matches_required_inventory_table(self):
        self._seed_stock(100)
        Product = self.product
        Quant = self.env['stock.quant']

        def qty_state():
            on_hand = sum(Quant.search([('product_id', '=', Product.id), ('location_id', '=', self.warehouse.lot_stock_id.id)]).mapped('quantity'))
            reserved = sum(Quant.search([('product_id', '=', Product.id), ('location_id', '=', self.warehouse.lot_stock_id.id)]).mapped('reserved_quantity'))
            return on_hand, reserved, on_hand - reserved

        on_hand, reserved, free = qty_state()
        self.assertEqual((on_hand, reserved, free), (100, 0, 100))

        order = self._import_order(order_id=6001, qty=10).sale_order_id
        picking = order.picking_ids
        self.assertEqual(picking.state, 'assigned')  # reserved automatically on confirm

        on_hand, reserved, free = qty_state()
        self.assertEqual((on_hand, reserved, free), (100, 10, 90))

        # Shipment booked (mocked Bosta create_delivery) -- stock untouched.
        self._book_shipment(picking)
        self.assertTrue(picking.carrier_tracking_ref)
        self.assertEqual(picking.state, 'assigned')
        on_hand, reserved, free = qty_state()
        self.assertEqual((on_hand, reserved, free), (100, 10, 90))

        # "In transit" is not a state this connector reacts to at all --
        # simulate by doing nothing and re-asserting the same numbers.
        on_hand, reserved, free = qty_state()
        self.assertEqual((on_hand, reserved, free), (100, 10, 90))

        # Delivered -> Bosta's own tracking processor validates the picking.
        self._deliver(tracking=picking.carrier_tracking_ref, delivery_id=picking.bosta_delivery_id)
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'done')
        on_hand, reserved, free = qty_state()
        self.assertEqual((on_hand, reserved, free), (90, 0, 90))

    def test_shipment_booking_creates_exactly_one_job(self):
        self._seed_stock(10)
        order = self._import_order(order_id=6002).sale_order_id
        order.picking_ids.action_assign()  # the explicit trigger, see _book_shipment's note
        self.assertEqual(
            self.env['bosta.shipment.job'].search_count([('picking_id', 'in', order.picking_ids.ids)]), 1,
        )
        # Calling it again must not create a second job (idempotent guard).
        order.picking_ids.action_assign()
        self.assertEqual(
            self.env['bosta.shipment.job'].search_count([('picking_id', 'in', order.picking_ids.ids)]), 1,
        )

    def test_manual_dispatch_mode_does_not_auto_queue(self):
        self.bosta_instance.write({'dispatch_mode': 'manual'})
        self._seed_stock(10)
        order = self._import_order(order_id=6003).sale_order_id
        self.assertEqual(order.picking_ids.state, 'assigned')
        self.assertEqual(
            self.env['bosta.shipment.job'].search_count([('picking_id', 'in', order.picking_ids.ids)]), 0,
        )
        self.bosta_instance.write({'dispatch_mode': 'automatic'})

    def test_insufficient_stock_blocks_reservation_and_booking(self):
        # No stock seeded at all: a partial reservation (seeding e.g. 2 of
        # 10) can still leave the picking's aggregate state 'assigned' in
        # Odoo 19 (some moves partially available), which would make this
        # scenario ambiguous to assert on; zero stock is the unambiguous
        # case where _should_book_bosta_shipment's own first guard
        # (state not in ('assigned', 'done')) is the one actually proven.
        order = self._import_order(order_id=6004, qty=10).sale_order_id
        picking = order.picking_ids
        self.assertNotEqual(picking.state, 'assigned')
        picking.action_assign()  # explicit call changes nothing: still nothing to reserve
        self.assertNotEqual(picking.state, 'assigned')
        self.assertEqual(
            self.env['bosta.shipment.job'].search_count([('picking_id', 'in', picking.ids)]), 0,
        )

    def test_returned_before_validation_cancels_order_and_releases_stock(self):
        self._seed_stock(50)
        order = self._import_order(order_id=6005, qty=5).sale_order_id
        picking = order.picking_ids
        self._book_shipment(picking, tracking='BST-RET-1', delivery_id='dlv-ret-1')

        self._terminate(tracking='BST-RET-1', delivery_id='dlv-ret-1')
        picking.invalidate_recordset()
        order.invalidate_recordset()
        self.assertEqual(picking.state, 'cancel')
        self.assertEqual(order.state, 'cancel')
        Quant = self.env['stock.quant']
        reserved = sum(Quant.search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.warehouse.lot_stock_id.id),
        ]).mapped('reserved_quantity'))
        self.assertEqual(reserved, 0)  # released, not stuck

    def test_returned_after_validation_creates_unvalidated_return_picking(self):
        self._seed_stock(50)
        order = self._import_order(order_id=6006, qty=5).sale_order_id
        picking = order.picking_ids
        self._book_shipment(picking, tracking='BST-RET-2', delivery_id='dlv-ret-2')
        self._deliver(tracking='BST-RET-2', delivery_id='dlv-ret-2')
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'done')

        self._terminate(tracking='BST-RET-2', delivery_id='dlv-ret-2')
        picking.invalidate_recordset()
        self.assertTrue(picking.bosta_return_picking_id)
        self.assertNotEqual(picking.bosta_return_picking_id.state, 'done')  # human must receive it

    def test_duplicate_delivered_event_does_not_deduct_stock_twice(self):
        self._seed_stock(50)
        order = self._import_order(order_id=6007, qty=5).sale_order_id
        picking = order.picking_ids
        self._book_shipment(picking, tracking='BST-DUP-1', delivery_id='dlv-dup-1')
        self._deliver(tracking='BST-DUP-1', delivery_id='dlv-dup-1', timestamp='1700000010')
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'done')

        # Same event redelivered (new job, same dedupe key would normally
        # block it -- use a distinct timestamp to prove re-application is
        # still safe because the picking is already done).
        self._deliver(tracking='BST-DUP-1', delivery_id='dlv-dup-1', timestamp='1700000011')
        Quant = self.env['stock.quant']
        on_hand = sum(Quant.search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.warehouse.lot_stock_id.id),
        ]).mapped('quantity'))
        self.assertEqual(on_hand, 45)  # 50 - 5, deducted exactly once

    def test_duplicate_return_events_create_only_one_return_picking(self):
        self._seed_stock(50)
        order = self._import_order(order_id=6008, qty=5).sale_order_id
        picking = order.picking_ids
        self._book_shipment(picking, tracking='BST-DUPRET-1', delivery_id='dlv-dupret-1')
        self._deliver(tracking='BST-DUPRET-1', delivery_id='dlv-dupret-1', timestamp='1700000020')
        self._terminate(tracking='BST-DUPRET-1', delivery_id='dlv-dupret-1', timestamp='1700000021')
        picking.invalidate_recordset()
        first_return = picking.bosta_return_picking_id
        self.assertTrue(first_return)

        self._terminate(tracking='BST-DUPRET-1', delivery_id='dlv-dupret-1', timestamp='1700000022')
        picking.invalidate_recordset()
        self.assertEqual(picking.bosta_return_picking_id, first_return)  # unchanged, not a second one


# SHOPIFY-008's TestShopifyBostaCODSafety class used to live here,
# documenting (without fixing) the risk that a Shopify order settled
# electronically would still be COD'd for its full amount by
# bosta.shipment.job._compute_cod(), since this phase creates no invoices.
#
# SHOPIFY-009 fixes that risk with a live, payment-status-verifying
# override, shipped in the separate sdlc_shopify_bosta_bridge module (kept
# separate because sdlc_shopify_connector has no dependency on Bosta, and
# sdlc_bosta_connector's own source is not modified). That module's own
# test suite (sdlc_shopify_bosta_bridge/tests/test_shopify_bosta_cod_safety.py)
# supersedes the tests that used to be here with full coverage of the fixed
# behaviour -- paid/pending/voided/partial/refunded statuses, payment
# changes after import, verification failures, and all three dispatch
# paths (manual, automatic, retry).
