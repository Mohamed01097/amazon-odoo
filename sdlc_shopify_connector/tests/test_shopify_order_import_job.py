"""End-to-end tests for shopify.order.import.job: GraphQL order fetch
(mocked), partner/address resolution, SKU matching, discounts/shipping/tax
totals, retry/backoff, and idempotency. No network call ever reaches a real
Shopify endpoint -- every GraphQL response is a canned dict matching the
2026-10 schema verified during analysis.
"""

from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

TOKEN_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.request_access_token'
GRAPHQL_PATCH_TARGET = 'odoo.addons.sdlc_shopify_connector.models.shopify_instance.graphql_request'


def money_set(amount, currency='EGP'):
    return {'shopMoney': {'amount': str(amount), 'currencyCode': currency}}


def build_line_item(sku='SHOP-SKU-1', qty=2, original=50.0, discounted=None, name='Test Product'):
    return {
        'id': f'gid://shopify/LineItem/{sku}',
        'name': name,
        'quantity': qty,
        'sku': sku,
        'variant': {'id': f'gid://shopify/ProductVariant/{sku}', 'sku': sku},
        'originalUnitPriceSet': money_set(original),
        'discountedUnitPriceSet': money_set(discounted if discounted is not None else original),
    }


def build_order_payload(
    order_id=3001, name=None, line_items=None, total=None, shipping=0.0, discount=0.0,
    tax=0.0, email='buyer@example.com', first_name='Test', last_name='Buyer', phone='+201000000000',
    address=None, currency='EGP', financial_status='PAID', customer=True,
):
    line_items = line_items if line_items is not None else [build_line_item()]
    subtotal = sum(
        li['quantity'] * float(li['discountedUnitPriceSet']['shopMoney']['amount'])
        for li in line_items
    )
    if total is None:
        # ``discount`` is Shopify's totalDiscountsSet: the sum of EVERY
        # discount, including line-level ones already netted into
        # discountedUnitPriceSet above. Only the remainder on top of that
        # (the order-level portion) should still reduce the total here --
        # mirrors _build_discount_line's own arithmetic exactly, so a test
        # that doesn't explicitly force a mismatch doesn't get one by
        # accident from the synthetic fixture's own math.
        line_level_discount = sum(
            li['quantity'] * max(0.0, float(li['originalUnitPriceSet']['shopMoney']['amount'])
                                  - float(li['discountedUnitPriceSet']['shopMoney']['amount']))
            for li in line_items
        )
        order_level_discount = max(0.0, discount - line_level_discount)
        total = subtotal + shipping - order_level_discount + tax
    address = address if address is not None else {
        'firstName': first_name, 'lastName': last_name, 'name': f'{first_name} {last_name}',
        'address1': '167 Valera Garden St', 'address2': None, 'city': 'Giza',
        'provinceCode': None, 'countryCodeV2': 'EG', 'zip': None, 'phone': phone, 'company': None,
    }
    order = {
        'id': f'gid://shopify/Order/{order_id}',
        'legacyResourceId': str(order_id),
        'name': name or f'#{order_id}',
        'createdAt': '2026-12-08T12:00:00Z',
        'cancelledAt': None,
        'note': None,
        'currencyCode': currency,
        'displayFinancialStatus': financial_status,
        'displayFulfillmentStatus': 'UNFULFILLED',
        'paymentGatewayNames': ['manual'],
        'tags': [],
        'customer': ({'firstName': first_name, 'lastName': last_name, 'email': email, 'phone': phone}
                     if customer else None),
        'billingAddress': address,
        'shippingAddress': address,
        'totalPriceSet': money_set(total, currency),
        'subtotalPriceSet': money_set(subtotal, currency),
        'totalTaxSet': money_set(tax, currency),
        'totalDiscountsSet': money_set(discount, currency),
        'totalShippingPriceSet': money_set(shipping, currency),
        'lineItems': {'pageInfo': {'hasNextPage': False}, 'nodes': line_items},
    }
    return {'order': order}


@tagged('post_install', '-at_install')
class TestShopifyOrderImportJob(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1,
        )
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'Test Shopify Store',
            'shop_domain': 'shop.myshopify.com',
            'client_id': 'cid',
            'client_secret': 'csecret',
            'order_import_enabled': True,
            'default_warehouse_id': cls.warehouse.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Shopify Test Product',
            'default_code': 'SHOP-SKU-1',
            'is_storable': True,
            'list_price': 50.0,
        })

    def _create_job(self, order_id=3001, gid=None, webhook_id='wh-1'):
        return self.env['shopify.order.import.job'].create({
            'instance_id': self.instance.id,
            'shopify_order_id': str(order_id),
            'shopify_order_gid': gid or f'gid://shopify/Order/{order_id}',
            'shopify_webhook_id': webhook_id,
        })

    def _run(self, payload):
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders,read_customers', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, return_value=payload):
            self.env['shopify.order.import.job'].cron_process_order_import_jobs()

    # -- successful import -------------------------------------------

    def test_successful_import_creates_confirmed_order(self):
        job = self._create_job(order_id=3001)
        self._run(build_order_payload(order_id=3001))

        self.assertEqual(job.state, 'done')
        order = job.sale_order_id
        self.assertTrue(order)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(order.partner_id.email, 'buyer@example.com')
        self.assertEqual(order.warehouse_id, self.warehouse)
        self.assertEqual(order.shopify_order_id, '3001')
        self.assertFalse(order.carrier_id)  # no Bosta/default carrier this phase

    def test_multiple_order_lines(self):
        lines = [
            build_line_item(sku='SHOP-SKU-1', qty=1, original=50.0),
            build_line_item(sku='SHOP-SKU-1', qty=3, original=50.0),
        ]
        job = self._create_job(order_id=3002)
        self._run(build_order_payload(order_id=3002, line_items=lines))

        self.assertEqual(job.state, 'done')
        self.assertEqual(len(job.sale_order_id.order_line), 2)

    def test_variant_sku_fallback_when_line_sku_blank(self):
        line = build_line_item(sku='SHOP-SKU-1')
        line['sku'] = None  # only variant.sku carries it
        job = self._create_job(order_id=3003)
        self._run(build_order_payload(order_id=3003, line_items=[line]))
        self.assertEqual(job.state, 'done')
        self.assertEqual(job.sale_order_id.order_line.product_id, self.product)

    # -- SKU failures ---------------------------------------------------

    def test_missing_sku_fails_job_and_creates_no_order(self):
        line = build_line_item(sku='')
        line['variant'] = {'id': 'gid://x', 'sku': None}
        job = self._create_job(order_id=3004)
        self._run(build_order_payload(order_id=3004, line_items=[line]))

        self.assertEqual(job.state, 'draft')  # first failure, retry scheduled
        self.assertIn('no SKU', job.last_error_message)
        self.assertFalse(job.sale_order_id)
        self.assertFalse(self.env['sale.order'].search([('shopify_order_id', '=', '3004')]))

    def test_duplicate_sku_fails_job_and_creates_no_order(self):
        self.env['product.product'].create({
            'name': 'Duplicate SKU Product', 'default_code': 'SHOP-SKU-1', 'is_storable': True,
        })
        job = self._create_job(order_id=3005)
        self._run(build_order_payload(order_id=3005))

        self.assertEqual(job.state, 'draft')
        self.assertIn('matches more than one product', job.last_error_message)
        self.assertFalse(job.sale_order_id)

    # -- customer / address mapping --------------------------------------

    def test_new_customer_created_with_address(self):
        job = self._create_job(order_id=3006)
        self._run(build_order_payload(order_id=3006, email='newbuyer@example.com'))
        partner = job.sale_order_id.partner_id
        self.assertEqual(partner.email, 'newbuyer@example.com')
        self.assertEqual(partner.street, '167 Valera Garden St')
        self.assertEqual(partner.city, 'Giza')
        self.assertEqual(partner.country_id.code, 'EG')

    def test_existing_contact_address_is_not_overwritten(self):
        existing = self.env['res.partner'].create({
            'name': 'Curated Contact', 'email': 'curated@example.com', 'street': 'Manually Set Street',
        })
        job = self._create_job(order_id=3007)
        self._run(build_order_payload(order_id=3007, email='curated@example.com'))
        self.assertEqual(job.sale_order_id.partner_id, existing)
        self.assertEqual(existing.street, 'Manually Set Street')  # untouched

    def test_protected_customer_data_null_hard_fails(self):
        job = self._create_job(order_id=3008)
        payload = build_order_payload(order_id=3008, customer=False)
        payload['order']['billingAddress'] = None
        payload['order']['shippingAddress'] = None
        self._run(payload)

        self.assertEqual(job.state, 'draft')
        self.assertIn('protected customer data', job.last_error_message.lower())
        self.assertFalse(job.sale_order_id)

    # -- discounts / shipping / tax / totals -----------------------------

    def test_shipping_charge_added_as_own_line(self):
        job = self._create_job(order_id=3009)
        self._run(build_order_payload(order_id=3009, shipping=25.0))
        order = job.sale_order_id
        shipping_lines = order.order_line.filtered(lambda l: l.product_id.default_code == 'SHOPIFY-SHIPPING')
        self.assertEqual(len(shipping_lines), 1)
        self.assertEqual(shipping_lines.price_unit, 25.0)

    def test_order_level_discount_remainder_added_as_negative_line(self):
        # Line-level discount already nets to 45 (via discountedUnitPriceSet);
        # Shopify reports a bigger totalDiscountsSet of 15 total, so an
        # order-level remainder of 15 - (50-45)*2=10 -> 5 should appear.
        line = build_line_item(sku='SHOP-SKU-1', qty=2, original=50.0, discounted=45.0)
        job = self._create_job(order_id=3010)
        self._run(build_order_payload(order_id=3010, line_items=[line], discount=15.0))
        order = job.sale_order_id
        discount_lines = order.order_line.filtered(lambda l: l.product_id.default_code == 'SHOPIFY-DISCOUNT')
        self.assertEqual(len(discount_lines), 1)
        self.assertAlmostEqual(discount_lines.price_unit, -5.0, places=2)

    def test_fully_line_level_discount_creates_no_extra_line(self):
        line = build_line_item(sku='SHOP-SKU-1', qty=2, original=50.0, discounted=45.0)
        job = self._create_job(order_id=3011)
        self._run(build_order_payload(order_id=3011, line_items=[line], discount=10.0))
        order = job.sale_order_id
        discount_lines = order.order_line.filtered(lambda l: l.product_id.default_code == 'SHOPIFY-DISCOUNT')
        self.assertEqual(len(discount_lines), 0)

    def test_no_tax_line_applied_by_default(self):
        job = self._create_job(order_id=3012)
        self._run(build_order_payload(order_id=3012, tax=7.0))
        self.assertFalse(job.sale_order_id.order_line.tax_ids)

    def test_total_mismatch_flags_for_review_by_default(self):
        job = self._create_job(order_id=3013)
        payload = build_order_payload(order_id=3013)
        payload['order']['totalPriceSet'] = money_set(999999.0)  # force a mismatch
        self._run(payload)
        self.assertEqual(job.state, 'done')  # imported anyway, flagged
        self.assertTrue(job.sale_order_id.shopify_review_needed)

    def test_total_mismatch_fails_when_policy_is_fail(self):
        self.instance.write({'total_mismatch_policy': 'fail'})
        job = self._create_job(order_id=3014)
        payload = build_order_payload(order_id=3014)
        payload['order']['totalPriceSet'] = money_set(999999.0)
        self._run(payload)
        self.instance.write({'total_mismatch_policy': 'flag'})
        self.assertEqual(job.state, 'draft')
        self.assertFalse(job.sale_order_id)

    # -- failure / retry --------------------------------------------------

    def test_failed_import_retries_with_backoff_then_fails(self):
        job = self._create_job(order_id=3015)
        with patch(TOKEN_PATCH_TARGET, return_value=('tok', 'read_orders', 86399)), \
             patch(GRAPHQL_PATCH_TARGET, return_value={'order': None}):  # order() returns null -> hard error
            for _ in range(5):
                self.env['shopify.order.import.job'].cron_process_order_import_jobs()
                job.sudo().write({'next_run_at': False})  # bypass backoff delay for the test
        self.assertEqual(job.state, 'failed')
        self.assertEqual(job.retry_count, 5)

    def test_manual_retry_requeues_a_failed_job(self):
        job = self._create_job(order_id=3016)
        job.sudo().write({'state': 'failed', 'retry_count': 5, 'last_error_message': 'boom'})
        job.action_retry()
        self.assertEqual(job.state, 'draft')
        self.assertEqual(job.retry_count, 0)
        self.assertFalse(job.last_error_message)

    def test_disabled_import_defers_without_consuming_a_retry(self):
        self.instance.write({'order_import_enabled': False})
        job = self._create_job(order_id=3017)
        self.env['shopify.order.import.job'].cron_process_order_import_jobs()
        self.instance.write({'order_import_enabled': True})
        self.assertEqual(job.state, 'draft')
        self.assertEqual(job.retry_count, 0)

    # -- idempotency / duplicate prevention --------------------------------

    def test_redelivery_of_same_order_is_idempotent(self):
        job1 = self._create_job(order_id=3018, webhook_id='wh-a')
        self._run(build_order_payload(order_id=3018))
        order = job1.sale_order_id
        self.assertTrue(order)

        # A redelivery of the same order's creation event, under a brand new
        # webhook delivery id (as a real Shopify redelivery would carry),
        # must be recognized as the same order via the order-id constraint
        # and must not queue a second job at all.
        Job = self.env['shopify.order.import.job']
        queued_again = Job._queue_job(
            self.instance, '3018', 'gid://shopify/Order/3018', 'wh-b',
        )
        self.assertFalse(queued_again)
        self.assertEqual(Job.search_count([('shopify_order_id', '=', '3018')]), 1)
        self.assertEqual(self.env['sale.order'].search_count([('shopify_order_id', '=', '3018')]), 1)

    def test_duplicate_webhook_id_blocked_at_db_level(self):
        self._create_job(order_id=3019, webhook_id='wh-dup')
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                self._create_job(order_id=3020, webhook_id='wh-dup')

    def test_duplicate_order_id_blocked_at_db_level(self):
        self._create_job(order_id=3021, webhook_id='wh-x')
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                self._create_job(order_id=3021, webhook_id='wh-y')

    def test_duplicate_sale_order_blocked_at_db_level(self):
        """Defense-in-depth: the UNIQUE constraint on sale.order itself
        (shopify_instance_id, shopify_order_id) refuses a second order for
        the same Shopify order, independent of the job table's own
        constraints -- proven here by writing directly to sale.order,
        bypassing the job pipeline entirely.
        """
        Order = self.env['sale.order']
        vals = {
            'partner_id': self.env.ref('base.public_partner').id,
            'shopify_instance_id': self.instance.id,
            'shopify_order_id': '9999',
        }
        Order.create(vals)
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                Order.create(dict(vals))

    def test_normal_non_shopify_orders_are_unaffected_by_the_constraint(self):
        """Every plain sale order has shopify_instance_id/shopify_order_id
        both NULL -- the UNIQUE constraint must never fire between them,
        since SQL treats each NULL as distinct from every other NULL.
        """
        Order = self.env['sale.order']
        partner = self.env.ref('base.public_partner')
        order_a = Order.create({'partner_id': partner.id})
        order_b = Order.create({'partner_id': partner.id})  # must not raise
        self.assertNotEqual(order_a.id, order_b.id)
        self.assertFalse(order_a.shopify_order_id)
        self.assertFalse(order_b.shopify_order_id)

    def test_concurrent_duplicate_queue_call_is_a_no_op(self):
        Job = self.env['shopify.order.import.job']
        job_a = Job._queue_job(self.instance, '3022', 'gid://shopify/Order/3022', 'wh-c1')
        job_b = Job._queue_job(self.instance, '3022', 'gid://shopify/Order/3022', 'wh-c2')
        self.assertTrue(job_a)
        self.assertFalse(job_b)
        self.assertEqual(Job.search_count([('shopify_order_id', '=', '3022')]), 1)

    # -- no side effects outside scope --------------------------------------

    def test_no_accounting_side_effects(self):
        move_count_before = self.env['account.move'].search_count([])
        payment_count_before = self.env['account.payment'].search_count([])
        job = self._create_job(order_id=3023)
        self._run(build_order_payload(order_id=3023))
        self.assertEqual(job.state, 'done')
        self.assertEqual(self.env['account.move'].search_count([]), move_count_before)
        self.assertEqual(self.env['account.payment'].search_count([]), payment_count_before)
        self.assertFalse(job.sale_order_id.invoice_ids)

    def test_no_bosta_shipment_job_created(self):
        # default_carrier_id is left unset (the recommended default), so even
        # if sdlc_bosta_connector were installed, action_assign would have
        # nothing to act on. Confirmed here structurally, not by assuming
        # the module is absent.
        self.assertFalse(self.instance.default_carrier_id)
        job = self._create_job(order_id=3024)
        self._run(build_order_payload(order_id=3024))
        order = job.sale_order_id
        self.assertFalse(order.carrier_id)
        if 'bosta.shipment.job' in self.env:
            self.assertFalse(self.env['bosta.shipment.job'].search([('picking_id', 'in', order.picking_ids.ids)]))

    def test_payment_status_stored_as_informational_only(self):
        job = self._create_job(order_id=3025)
        self._run(build_order_payload(order_id=3025, financial_status='PAID'))
        order = job.sale_order_id
        self.assertEqual(order.shopify_payment_status, 'PAID')
        self.assertEqual(order.shopify_payment_gateway, 'manual')
        self.assertFalse(order.invoice_ids)
