"""SHOPIFY-009/010: Bosta must never collect, in cash, an amount Shopify has
already settled electronically -- and must never guess when it cannot tell.

SHOPIFY-010 found real order #11001 had a failed Kashier transaction and a
live Cash-on-Delivery transaction under the SAME financial status and the
SAME gateway-name list -- proving that gateway names alone cannot establish
which method the customer used. These tests exercise the transaction-level
classification (kind/status/gateway/amount + totalOutstandingSet) that
replaced the gateway-name check.

All Shopify and Bosta HTTP calls are mocked. No real API is ever reached, no
invoice/payment/accounting record is ever created.
"""
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.sdlc_shopify_connector.tests.test_shopify_order_import_job import (
    build_line_item, build_order_payload,
)

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'
BOSTA_CREATE_PATH = 'odoo.addons.sdlc_bosta_connector.models.bosta_api.BostaAPI.create_delivery'


def _graphql_router(import_payload, cod_response=None, cod_exception=None):
    """One ``graphql_request`` stand-in covering both the order-import
    query and the live COD payment-details re-check query, routed by which
    query text was actually sent.
    """
    def _dispatch(shop_domain, api_version, access_token, query, variables=None, timeout=None):
        if 'GetOrderPaymentDetailsForBostaCOD' in query:
            if cod_exception is not None:
                raise cod_exception
            return cod_response
        return import_payload
    return _dispatch


def _money(amount, currency='EGP'):
    return {'amount': str(amount), 'currencyCode': currency}


def _txn(kind, status, gateway, amount, currency='EGP'):
    return {'kind': kind, 'status': status, 'gateway': gateway, 'amountSet': {'shopMoney': _money(amount, currency)}}


def _payment_details(current_total, outstanding, transactions, currency='EGP'):
    return {'order': {
        'currentTotalPriceSet': {'shopMoney': _money(current_total, currency)},
        'totalOutstandingSet': {'shopMoney': _money(outstanding, currency)},
        'transactions': transactions,
    }}


@tagged('post_install', '-at_install')
class _CODSafetyBase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.bosta_instance = cls.env['bosta.instance'].create({
            'name': 'Bosta Test (COD Safety)',
            'api_key': 'test-key-not-real',
            'dispatch_mode': 'automatic',
            'shipment_booking_enabled': True,
            'default_cod_enabled': True,
            'warehouse_id': cls.warehouse.id,
        })
        cls.delivery_product = cls.env['product.product'].create({
            'name': 'Bosta Shipping Fee (COD Test)', 'type': 'service', 'invoice_policy': 'order',
        })
        cls.bosta_carrier = cls.env['delivery.carrier'].create({
            'name': 'Bosta Standard (COD Test)',
            'delivery_type': 'bosta',
            'bosta_instance_id': cls.bosta_instance.id,
            'integration_level': 'rate',
            'product_id': cls.delivery_product.id,
        })
        cls.bosta_city = cls.env['bosta.city'].create({
            'name': 'Cairo', 'other_name': 'القاهرة', 'code': 'EG-01', 'bosta_id': 'c1',
            'instance_id': cls.bosta_instance.id,
        })
        cls.shopify_instance = cls.env['shopify.instance'].create({
            'name': 'Shopify Test Store (COD Safety)',
            'shop_domain': 'cod-safety-test.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
            'default_carrier_id': cls.bosta_carrier.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'COD Safety Test Product', 'default_code': 'COD-SKU-1',
            'is_storable': True, 'list_price': 200.0,
        })

    def _seed_stock(self, qty):
        self.env['stock.quant']._update_available_quantity(
            self.product, self.warehouse.lot_stock_id, qty,
        )

    def _import_order(self, order_id, financial_status='PENDING', qty=1):
        job = self.env['shopify.order.import.job'].create({
            'instance_id': self.shopify_instance.id,
            'shopify_order_id': str(order_id),
            'shopify_order_gid': f'gid://shopify/Order/{order_id}',
        })
        line = build_line_item(sku='COD-SKU-1', qty=qty, original=200.0)
        address = {
            'firstName': 'Test', 'lastName': 'Buyer', 'name': 'Test Buyer',
            'address1': '10 Maadi St', 'address2': None, 'city': 'Cairo',
            'provinceCode': None, 'countryCodeV2': 'EG', 'zip': None,
            'phone': '01000000000', 'company': None,
        }
        payload = build_order_payload(
            order_id=order_id, line_items=[line],
            email=f'codbuyer{order_id}@example.com', address=address,
            financial_status=financial_status,
        )
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(payload)):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        job.invalidate_recordset()
        return job.sale_order_id

    def _enqueue_and_run_cod_check(self, order, cod_response=None, cod_exception=None,
                                    bosta_response=None):
        picking = order.picking_ids
        picking.action_assign()
        job = self.env['bosta.shipment.job'].search([('picking_id', '=', picking.id)], limit=1)
        if not job:
            job = picking._enqueue_bosta_shipment()
        import_payload = build_order_payload(order_id=1, line_items=[build_line_item()])
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET,
                   side_effect=_graphql_router(import_payload, cod_response, cod_exception)), \
             patch(BOSTA_CREATE_PATH,
                   return_value=bosta_response or {'_id': 'dlv-1', 'trackingNumber': 'BST-1'}) as create_mock:
            self.env['bosta.shipment.job'].cron_process_shipment_jobs()
        job.invalidate_recordset()
        return job, create_mock


class TestShopifyBostaCODSafety(_CODSafetyBase):

    def test_fully_paid_order_produces_cod_zero(self):
        self._seed_stock(10)
        order = self._import_order(9001, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, 0, [
                _txn('SALE', 'SUCCESS', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        self.assertEqual(job.state, 'done')
        self.assertEqual(create_mock.call_args.args[0]['cod'], 0)

    def test_genuine_cod_order_produces_correct_collection_amount(self):
        """Mirrors the real order #11001 shape: a dead Kashier attempt
        (ERROR) alongside a live Cash on Delivery transaction (PENDING).
        """
        self._seed_stock(10)
        order = self._import_order(9002, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'ERROR', 'Pay with Card, Wallet and Installment via Kashier', total),
                _txn('SALE', 'PENDING', 'Cash on Delivery (COD)', total),
            ]),
        )
        self.assertEqual(job.state, 'done')
        self.assertEqual(create_mock.call_args.args[0]['cod'], total)

    def test_multiple_live_gateways_including_cod_are_safely_blocked(self):
        """The ambiguity SHOPIFY-010 was raised about: Kashier AND COD both
        still live at once. A COD-looking name in the mix proves nothing on
        its own -- must block, not guess COD.
        """
        self._seed_stock(10)
        order = self._import_order(9003, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'PENDING', 'Pay with Card, Wallet and Installment via Kashier', total),
                _txn('SALE', 'PENDING', 'Cash on Delivery (COD)', total),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'failed')
        self.assertIn('multiple payment gateways', job.last_error_message)

    def test_pending_kashier_transaction_blocks_booking(self):
        self._seed_stock(10)
        order = self._import_order(9004, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'PENDING', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'draft')  # retryable
        self.assertEqual(job.retry_count, 1)

    def test_authorized_but_uncaptured_payment_blocks_booking(self):
        self._seed_stock(10)
        order = self._import_order(9005, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('AUTHORIZATION', 'SUCCESS', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'draft')  # retryable: might still capture
        self.assertEqual(job.retry_count, 1)

    def test_failed_electronic_payment_blocks_booking(self):
        self._seed_stock(10)
        order = self._import_order(9006, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'ERROR', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'failed')  # not retryable: needs a human

    def test_partially_paid_order_blocks_booking(self):
        self._seed_stock(10)
        order = self._import_order(9007, financial_status='PENDING', qty=2)  # total 400
        total = round(order.amount_total, 2)
        half = round(total / 2, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, half, [
                _txn('SALE', 'SUCCESS', 'Pay with Card, Wallet and Installment via Kashier', half),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'failed')
        self.assertIn('partial', job.last_error_message.lower())

    def test_shopify_odoo_total_mismatch_blocks_and_reports(self):
        self._seed_stock(10)
        order = self._import_order(9008, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total + 50, total + 50, [
                _txn('SALE', 'PENDING', 'Cash on Delivery (COD)', total + 50),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'failed')
        self.assertIn('does not match', job.last_error_message)

    def test_payment_verification_failure_defers_booking(self):
        from odoo.addons.sdlc_shopify_connector.models.shopify_api import ShopifyAPIError

        self._seed_stock(10)
        order = self._import_order(9009, financial_status='PENDING')
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_exception=ShopifyAPIError("Shopify timed out", retryable=True),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'draft')
        self.assertTrue(job.next_run_at)

    def test_manual_dispatch_cannot_bypass_cod_safety(self):
        self.bosta_instance.write({'dispatch_mode': 'manual'})
        self._seed_stock(10)
        order = self._import_order(9010, financial_status='PENDING')
        total = round(order.amount_total, 2)
        picking = order.picking_ids
        picking.action_assign()  # manual mode: does NOT auto-enqueue
        self.assertFalse(self.env['bosta.shipment.job'].search([('picking_id', '=', picking.id)]))
        picking.action_send_to_bosta()  # the explicit manual trigger
        job = self.env['bosta.shipment.job'].search([('picking_id', '=', picking.id)], limit=1)
        self.assertTrue(job)
        import_payload = build_order_payload(order_id=1, line_items=[build_line_item()])
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(
                 import_payload, _payment_details(total, total, [
                     _txn('SALE', 'PENDING', 'Pay with Card, Wallet and Installment via Kashier', total),
                 ]),
             )), \
             patch(BOSTA_CREATE_PATH) as create_mock:
            self.env['bosta.shipment.job'].cron_process_shipment_jobs()
        create_mock.assert_not_called()
        job.invalidate_recordset()
        self.assertEqual(job.state, 'draft')

    def test_automatic_dispatch_cannot_bypass_cod_safety(self):
        self.bosta_instance.write({'dispatch_mode': 'automatic'})
        self._seed_stock(10)
        order = self._import_order(9011, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'PENDING', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        create_mock.assert_not_called()
        self.assertEqual(job.state, 'draft')

    def test_retries_cannot_bypass_cod_safety(self):
        self._seed_stock(10)
        order = self._import_order(9012, financial_status='PENDING')
        total = round(order.amount_total, 2)
        picking = order.picking_ids
        picking.action_assign()
        job = self.env['bosta.shipment.job'].search([('picking_id', '=', picking.id)], limit=1)
        import_payload = build_order_payload(order_id=1, line_items=[build_line_item()])
        pending_response = _payment_details(total, total, [
            _txn('SALE', 'PENDING', 'Pay with Card, Wallet and Installment via Kashier', total),
        ])

        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(import_payload, pending_response)), \
             patch(BOSTA_CREATE_PATH) as create_mock_1:
            self.env['bosta.shipment.job'].cron_process_shipment_jobs()
        create_mock_1.assert_not_called()
        job.invalidate_recordset()
        self.assertEqual(job.retry_count, 1)

        job.write({'next_run_at': False})
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(import_payload, pending_response)), \
             patch(BOSTA_CREATE_PATH) as create_mock_2:
            self.env['bosta.shipment.job'].cron_process_shipment_jobs()
        create_mock_2.assert_not_called()
        job.invalidate_recordset()
        self.assertEqual(job.retry_count, 2)

        # Attempt 3: Kashier has now actually captured -- re-verified live.
        job.write({'next_run_at': False})
        paid_response = _payment_details(total, 0, [
            _txn('SALE', 'SUCCESS', 'Pay with Card, Wallet and Installment via Kashier', total),
        ])
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, side_effect=_graphql_router(import_payload, paid_response)), \
             patch(BOSTA_CREATE_PATH, return_value={'_id': 'dlv-1', 'trackingNumber': 'BST-1'}) as create_mock_3:
            self.env['bosta.shipment.job'].cron_process_shipment_jobs()
        create_mock_3.assert_called_once()
        self.assertEqual(create_mock_3.call_args.args[0]['cod'], 0)
        job.invalidate_recordset()
        self.assertEqual(job.state, 'done')

    def test_wix_and_plain_odoo_cod_behavior_is_unchanged(self):
        self._seed_stock(10)
        partner = self.env['res.partner'].create({'name': 'Plain Odoo Customer', 'phone': '0100'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'carrier_id': self.bosta_carrier.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id, 'product_uom_qty': 10, 'price_unit': 200.0,
            })],
        })
        order.action_confirm()
        picking = order.picking_ids
        picking.action_assign()
        job = self.env['bosta.shipment.job'].search([('picking_id', '=', picking.id)], limit=1)
        if not job:
            job = picking._enqueue_bosta_shipment()
        self.assertFalse(order.shopify_order_gid)
        with patch(GRAPHQL_PATCH_TARGET) as graphql_mock:
            cod = job._compute_cod()
        graphql_mock.assert_not_called()
        self.assertEqual(cod, round(order.amount_total, 2))  # original fallback, unchanged

    def test_no_invoices_payments_or_accounting_records_created(self):
        self._seed_stock(10)
        order = self._import_order(9013, financial_status='PENDING')
        total = round(order.amount_total, 2)
        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, 0, [
                _txn('SALE', 'SUCCESS', 'Pay with Card, Wallet and Installment via Kashier', total),
            ]),
        )
        self.assertEqual(job.state, 'done')
        order.invalidate_recordset()
        self.assertFalse(order.invoice_ids)
        self.assertFalse(
            self.env['account.payment'].search([('partner_id', '=', order.partner_id.id)])
        )

    def test_reservation_and_delivery_validation_unchanged(self):
        self._seed_stock(100)
        order = self._import_order(9014, financial_status='PENDING', qty=10)
        total = round(order.amount_total, 2)
        picking = order.picking_ids

        Quant = self.env['stock.quant']

        def _quantities():
            quants = Quant.search([
                ('product_id', '=', self.product.id),
                ('location_id', '=', self.warehouse.lot_stock_id.id),
            ])
            return sum(quants.mapped('quantity')), sum(quants.mapped('reserved_quantity'))

        on_hand, reserved = _quantities()
        self.assertEqual((on_hand, reserved), (100, 10))

        job, create_mock = self._enqueue_and_run_cod_check(
            order, cod_response=_payment_details(total, total, [
                _txn('SALE', 'ERROR', 'Pay with Card, Wallet and Installment via Kashier', total),
                _txn('SALE', 'PENDING', 'Cash on Delivery (COD)', total),
            ]),
        )
        self.assertEqual(job.state, 'done')
        self.assertEqual(picking.bosta_shipment_state, 'booked')
        on_hand, reserved = _quantities()
        self.assertEqual((on_hand, reserved), (100, 10))  # booking never moves stock

        self.env['bosta.tracking.event.job'].queue_event(
            self.bosta_instance,
            {'_id': 'dlv-1', 'trackingNumber': 'BST-1', 'state': 45, 'timeStamp': '1700000000'},
        )
        self.env['bosta.tracking.event.job'].cron_process_tracking_event_jobs()
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'done')
        on_hand, reserved = _quantities()
        self.assertEqual((on_hand, reserved), (90, 0))  # deducted only on Delivered
