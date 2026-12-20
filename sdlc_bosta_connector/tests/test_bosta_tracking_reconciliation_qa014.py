"""QA-014: the quiet-shipment reconciliation poller, end to end.

``GET deliveries/{id}/tracking`` returned a bare 404 on Bosta's real API
(confirmed live against a genuine, already-booked delivery). The fix
switches ``BostaAPI.get_delivery_tracking`` to ``POST deliveries/search``
internally while keeping its public return shape unchanged, so this
module exercises the *reconciliation cron* specifically -- the webhook
path's own state-mapping/validation/return/idempotency behavior is
already covered exhaustively in ``test_bosta_tracking_event.py`` and is
untouched by this fix (``_queue_from_poll``/``queue_event``/
``_process_job`` were not modified).

All HTTP calls are mocked at ``requests.request`` -- no live network call.
"""
from unittest.mock import MagicMock, patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.sdlc_bosta_connector.models import bosta_state

from .test_bosta_tracking_event import TestBostaTrackingEvent

REQUESTS_PATH = 'odoo.addons.sdlc_bosta_connector.models.bosta_api.requests.request'


def _search_response(status_code=200, state_code=None, delivery_id='dlv-1',
                      tracking_number=None, extra=None):
    response = MagicMock()
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.headers = {}
    if status_code == 200:
        delivery = {'_id': delivery_id, 'trackingNumber': tracking_number, 'state': {'code': state_code}}
        if extra:
            delivery.update(extra)
        body = {
            'success': True, 'message': 'Done successfully.',
            'data': {'deliveries': [delivery] if state_code is not None else []},
        }
    else:
        body = {'message': 'error'}
    response.json.return_value = body
    return response


@tagged('post_install', '-at_install')
class TestBostaTrackingReconciliationQA014(TestBostaTrackingEvent):
    """Reuses the parent class's full fixture setup (instance, carrier,
    product, stock, partner/city) -- only the reconciliation-cron
    scenarios are new here.
    """

    def _reconcile(self, response_or_side_effect):
        if isinstance(response_or_side_effect, list):
            patcher = patch(REQUESTS_PATH, side_effect=response_or_side_effect)
        else:
            patcher = patch(REQUESTS_PATH, return_value=response_or_side_effect)
        with patcher:
            self.env['bosta.tracking.event.job'].cron_reconcile_active_shipments(stale_hours=0)
        self.env['bosta.tracking.event.job'].cron_process_tracking_event_jobs()

    def test_01_correct_endpoint_and_authentication_used(self):
        picking = self._booked_unvalidated_picking(tracking='REC-1', delivery_id='dlv-rec-1')
        with patch(REQUESTS_PATH, return_value=_search_response(200, bosta_state.STATE_PICKED_UP, 'dlv-rec-1', tracking_number='REC-1')) as mocked:
            self.env['bosta.tracking.event.job'].cron_reconcile_active_shipments(stale_hours=0)
        args, kwargs = mocked.call_args
        self.assertEqual(args[0], 'post')
        self.assertTrue(args[1].endswith('/deliveries/search'))
        self.assertEqual(kwargs['json'], {'trackingNumbers': ['REC-1']})
        self.assertEqual(kwargs['headers']['Authorization'], 'tracking-test-key')
        self.assertNotIn('Bearer', kwargs['headers']['Authorization'])

    def test_02_successful_response_is_parsed_and_applied(self):
        picking = self._booked_unvalidated_picking(tracking='REC-2', delivery_id='dlv-rec-2')
        self._reconcile(_search_response(200, bosta_state.STATE_PICKED_UP, 'dlv-rec-2', tracking_number='REC-2'))
        self.assertEqual(picking.bosta_shipment_state, 'in_transit')
        log = self.env['bosta.sync.log'].search([
            ('instance_id', '=', self.instance.id), ('operation', '=', 'tracking_poll'),
        ], order='id desc', limit=1)
        self.assertEqual(log.state, 'success')

    def test_03_http_404_is_logged_and_does_not_crash_the_cron(self):
        picking = self._booked_unvalidated_picking(tracking='REC-3', delivery_id='dlv-rec-3')
        self._reconcile(_search_response(404))
        picking.invalidate_recordset()
        self.assertEqual(picking.bosta_shipment_state, 'booked')  # unchanged
        log = self.env['bosta.sync.log'].search([
            ('instance_id', '=', self.instance.id), ('operation', '=', 'tracking_poll'),
        ], order='id desc', limit=1)
        self.assertEqual(log.state, 'failed')
        self.assertEqual(log.http_status, 404)

    def test_03b_malformed_response_is_logged_and_does_not_crash_the_cron(self):
        picking = self._booked_unvalidated_picking(tracking='REC-3b', delivery_id='dlv-rec-3b')
        response = MagicMock(status_code=200, ok=True, headers={})
        response.json.return_value = {'success': True, 'data': {'deliveries': 'not-a-list'}}
        self._reconcile(response)
        picking.invalidate_recordset()
        self.assertEqual(picking.bosta_shipment_state, 'booked')
        log = self.env['bosta.sync.log'].search([
            ('instance_id', '=', self.instance.id), ('operation', '=', 'tracking_poll'),
        ], order='id desc', limit=1)
        self.assertEqual(log.state, 'failed')

    def test_04_timeout_and_connection_failure_do_not_crash_the_cron(self):
        import requests
        picking = self._booked_unvalidated_picking(tracking='REC-4', delivery_id='dlv-rec-4')
        with patch('odoo.addons.sdlc_bosta_connector.models.bosta_api.time.sleep'), \
             patch(REQUESTS_PATH, side_effect=requests.Timeout('slow')):
            self.env['bosta.tracking.event.job'].cron_reconcile_active_shipments(stale_hours=0)
        picking.invalidate_recordset()
        self.assertEqual(picking.bosta_shipment_state, 'booked')
        log = self.env['bosta.sync.log'].search([
            ('instance_id', '=', self.instance.id), ('operation', '=', 'tracking_poll'),
        ], order='id desc', limit=1)
        self.assertEqual(log.state, 'failed')
        self.assertTrue(log.retryable)

    def test_05_unknown_status_is_recorded_not_guessed(self):
        picking = self._booked_unvalidated_picking(tracking='REC-5', delivery_id='dlv-rec-5')
        self._reconcile(_search_response(200, 999, 'dlv-rec-5', tracking_number='REC-5'))
        picking.invalidate_recordset()
        self.assertEqual(picking.bosta_shipment_state, 'booked')
        job = self.env['bosta.tracking.event.job'].search([
            ('bosta_delivery_id', '=', 'dlv-rec-5'),
        ])
        self.assertEqual(job.state, 'ignored')

    def test_06_duplicate_poll_of_the_same_state_does_not_duplicate_the_event(self):
        """Two polls landing on the same state produce exactly one
        tracking-event row: ``queue_event``'s own exact-duplicate dedup
        (delivery id + state code + the constant 'poll' timestamp)."""
        picking = self._booked_unvalidated_picking(tracking='REC-6', delivery_id='dlv-rec-6')
        self._reconcile(_search_response(200, bosta_state.STATE_PICKED_UP, 'dlv-rec-6', tracking_number='REC-6'))
        self._reconcile(_search_response(200, bosta_state.STATE_PICKED_UP, 'dlv-rec-6', tracking_number='REC-6'))
        jobs = self.env['bosta.tracking.event.job'].search([
            ('bosta_delivery_id', '=', 'dlv-rec-6'),
        ])
        self.assertEqual(len(jobs), 1)

    def test_07_missed_webhook_is_recovered_by_the_poller(self):
        """The primary scenario this fix exists for: a webhook never
        arrived, but the poller discovers the shipment is Delivered."""
        picking = self._booked_unvalidated_picking(tracking='REC-7', delivery_id='dlv-rec-7')
        self.assertEqual(picking.state, 'assigned')
        self._reconcile(_search_response(200, bosta_state.STATE_DELIVERED, 'dlv-rec-7', tracking_number='REC-7'))
        picking.invalidate_recordset()
        self.assertEqual(picking.bosta_shipment_state, 'delivered')
        self.assertEqual(picking.state, 'done')

    def test_08_delivered_via_poll_validates_the_fully_reserved_picking(self):
        picking = self._booked_unvalidated_picking(tracking='REC-8', delivery_id='dlv-rec-8')
        self._reconcile(_search_response(200, bosta_state.STATE_DELIVERED, 'dlv-rec-8', tracking_number='REC-8'))
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'done')
        for move in picking.move_ids:
            self.assertEqual(move.state, 'done')
            self.assertEqual(move.quantity, move.product_uom_qty)

    def test_09_no_premature_validation_on_a_non_delivered_poll(self):
        picking = self._booked_unvalidated_picking(tracking='REC-9', delivery_id='dlv-rec-9')
        self._reconcile(_search_response(200, bosta_state.STATE_IN_TRANSIT, 'dlv-rec-9', tracking_number='REC-9'))
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'assigned')
        self.assertEqual(picking.bosta_shipment_state, 'in_transit')

    def test_10_no_duplicate_stock_deduction_on_repeated_delivered_polls(self):
        picking = self._booked_unvalidated_picking(tracking='REC-10', delivery_id='dlv-rec-10', qty=1)
        product = picking.move_ids.product_id
        before = sum(self.env['stock.quant'].search([
            ('product_id', '=', product.id), ('location_id', '=', self.warehouse.lot_stock_id.id),
        ]).mapped('quantity'))

        self._reconcile(_search_response(200, bosta_state.STATE_DELIVERED, 'dlv-rec-10', tracking_number='REC-10'))
        self._reconcile(_search_response(200, bosta_state.STATE_DELIVERED, 'dlv-rec-10', tracking_number='REC-10'))

        after = sum(self.env['stock.quant'].search([
            ('product_id', '=', product.id), ('location_id', '=', self.warehouse.lot_stock_id.id),
        ]).mapped('quantity'))
        self.assertEqual(before - after, 1.0)  # exactly one unit deducted, not two
        done_moves = self.env['stock.move'].search([
            ('picking_id', '=', picking.id), ('state', '=', 'done'),
        ])
        self.assertEqual(len(done_moves), 1)

    def test_11_returned_state_via_poll_still_cancels_an_unvalidated_picking(self):
        picking = self._booked_unvalidated_picking(tracking='REC-11', delivery_id='dlv-rec-11')
        order = picking.sale_id
        self._reconcile(_search_response(200, bosta_state.STATE_TERMINATED, 'dlv-rec-11', tracking_number='REC-11'))
        picking.invalidate_recordset()
        self.assertEqual(picking.state, 'cancel')
        self.assertEqual(order.state, 'cancel')
