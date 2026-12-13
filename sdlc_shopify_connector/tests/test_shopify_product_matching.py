"""Unit tests for shopify.order.import.job._resolve_product: SKU and/or
barcode matching, per SHOPIFY-004. Each test calls _resolve_product directly
against a line-item dict shaped like the GraphQL ORDER_QUERY's lineItems
nodes, so the matching rules are tested in isolation from the rest of the
import pipeline.
"""

from odoo.tests.common import TransactionCase, tagged


def line(sku=None, barcode=None, name='Test Line'):
    variant = {'id': 'gid://shopify/ProductVariant/1', 'sku': sku}
    if barcode is not None:
        variant['barcodes'] = {'nodes': [{'value': barcode}]} if barcode else {'nodes': []}
    return {'name': name, 'sku': sku, 'variant': variant}


@tagged('post_install', '-at_install')
class TestShopifyProductMatching(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['shopify.instance'].create({
            'name': 'Matching Test Store',
            'shop_domain': 'matching-test.myshopify.com',
            'client_id': 'cid', 'client_secret': 'csecret',
        })
        cls.job = cls.env['shopify.order.import.job'].create({
            'instance_id': cls.instance.id,
            'shopify_order_id': 'matching-test-order',
        })

    def _product(self, **vals):
        vals.setdefault('is_storable', True)
        return self.env['product.product'].create(vals)

    def _product_with_duplicate_barcode(self, name, barcode, default_code=None):
        """Create a product, then set its barcode via raw SQL.

        Odoo's own ``product.product._check_barcode_uniqueness`` constraint
        refuses to let two products in the same company share a barcode
        through the ORM -- which is correct for normal use, but means a
        genuine duplicate-barcode *data* state (e.g. imported from a system
        that didn't enforce this) can't be constructed via ``create()``/
        ``write()`` to test this connector's own defensive handling of it.
        Writing the column directly bypasses only that ORM-level guard, not
        anything this connector relies on.
        """
        vals = {'name': name, 'is_storable': True}
        if default_code:
            vals['default_code'] = default_code
        product = self.env['product.product'].create(vals)
        self.env.cr.execute(
            "UPDATE product_product SET barcode = %s WHERE id = %s", (barcode, product.id),
        )
        product.invalidate_recordset(['barcode'])
        return product

    # 1. SKU only
    def test_match_by_sku_only(self):
        p = self._product(name='P1', default_code='SKU-A')
        result = self.job._resolve_product(line(sku='SKU-A'))
        self.assertEqual(result, p)

    # 2. Barcode only
    def test_match_by_barcode_only(self):
        p = self._product(name='P2', barcode='1234567890123')
        result = self.job._resolve_product(line(barcode='1234567890123'))
        self.assertEqual(result, p)

    # 3. Both identifiers, agreeing
    def test_match_by_both_identifiers_agreeing(self):
        p = self._product(name='P3', default_code='SKU-B', barcode='2222222222222')
        result = self.job._resolve_product(line(sku='SKU-B', barcode='2222222222222'))
        self.assertEqual(result, p)

    # 4. Missing barcode, valid SKU -> fallback to SKU
    def test_missing_barcode_falls_back_to_sku(self):
        p = self._product(name='P4', default_code='SKU-C')
        result = self.job._resolve_product(line(sku='SKU-C', barcode=''))
        self.assertEqual(result, p)

    # 5. Missing SKU, valid barcode -> fallback to barcode
    def test_missing_sku_falls_back_to_barcode(self):
        p = self._product(name='P5', barcode='3333333333333')
        result = self.job._resolve_product(line(sku=None, barcode='3333333333333'))
        self.assertEqual(result, p)

    # 6. Unmatched barcode, valid SKU -> no conflict (barcode matched nothing), use SKU
    def test_unmatched_barcode_with_valid_sku_uses_sku(self):
        p = self._product(name='P6', default_code='SKU-D')
        result = self.job._resolve_product(line(sku='SKU-D', barcode='9999999999999'))
        self.assertEqual(result, p)

    # 7. Unmatched SKU, valid barcode -> no conflict (SKU matched nothing), use barcode
    def test_unmatched_sku_with_valid_barcode_uses_barcode(self):
        p = self._product(name='P7', barcode='4444444444444')
        result = self.job._resolve_product(line(sku='NO-SUCH-SKU', barcode='4444444444444'))
        self.assertEqual(result, p)

    # 8. SKU and barcode resolve to DIFFERENT products, SKU match HAS its
    # own (disagreeing) barcode -> genuine conflict, still blocked
    def test_sku_and_barcode_resolve_to_different_products_conflicts(self):
        self._product(name='P8a', default_code='SKU-E', barcode='5555555555556')
        self._product(name='P8b', barcode='5555555555555')
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku='SKU-E', barcode='5555555555555'))
        self.assertIn('resolve to different Odoo products', str(ctx.exception))
        self.assertIn('SKU-E', str(ctx.exception))
        self.assertIn('5555555555555', str(ctx.exception))

    # 8b. UNIFIED-005: SKU uniquely matches a product with NO barcode of its
    # own -> SKU wins even though the incoming barcode belongs elsewhere
    def test_sku_fallback_when_sku_matched_product_has_no_barcode(self):
        p8a = self._product(name='P8a-fallback', default_code='SKU-E2')
        self._product(name='P8b-fallback', barcode='5555555555557')
        result = self.job._resolve_product(line(sku='SKU-E2', barcode='5555555555557'))
        self.assertEqual(result, p8a)

    # 8c. UNIFIED-005 does not apply when the SKU itself is ambiguous: even
    # if every SKU-sharing product has no barcode, nothing disambiguates
    # which one is "the" match, so this must still be blocked
    def test_sku_fallback_does_not_apply_when_sku_itself_is_ambiguous(self):
        self._product(name='P8d1', default_code='SKU-DUP-NOBARCODE')
        self._product(name='P8d2', default_code='SKU-DUP-NOBARCODE')
        self._product(name='P8d3', barcode='5555555555558')
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku='SKU-DUP-NOBARCODE', barcode='5555555555558'))
        self.assertIn('resolve to different Odoo products', str(ctx.exception))

    # 9. Duplicate SKU, no barcode given -> ambiguous
    def test_duplicate_sku_without_barcode_is_ambiguous(self):
        self._product(name='P9a', default_code='SKU-DUP')
        self._product(name='P9b', default_code='SKU-DUP')
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku='SKU-DUP'))
        self.assertIn('more than one product', str(ctx.exception))

    # 10. Duplicate barcode, no SKU given -> ambiguous
    def test_duplicate_barcode_without_sku_is_ambiguous(self):
        self._product(name='P10a', default_code='P10A-ONLY')
        self._product_with_duplicate_barcode('P10b', '6666666666666')
        self._product_with_duplicate_barcode('P10c', '6666666666666')
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(barcode='6666666666666'))
        self.assertIn('more than one product', str(ctx.exception))

    # 11. Ambiguous alone, resolved by intersection to exactly one common product
    def test_ambiguous_identifiers_resolved_by_unique_common_product(self):
        common = self._product_with_duplicate_barcode('Common', '7777777777777', default_code='SKU-SHARED')
        # Another product shares the SKU (making SKU alone ambiguous)...
        self._product(name='SkuSibling', default_code='SKU-SHARED', barcode='0000000000001')
        # ...and another shares the barcode (making barcode alone ambiguous).
        self._product_with_duplicate_barcode('BarcodeSibling', '7777777777777', default_code='SKU-OTHER')
        result = self.job._resolve_product(line(sku='SKU-SHARED', barcode='7777777777777'))
        self.assertEqual(result, common)

    # 12. Both identifiers missing
    def test_both_identifiers_missing_fails(self):
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku=None, barcode=None))
        self.assertIn('no SKU and no barcode', str(ctx.exception))

    # 13. Neither identifier matches anything
    def test_neither_identifier_matches_fails(self):
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku='NOPE-SKU', barcode='NOPE-BARCODE'))
        self.assertIn('No Odoo product matches', str(ctx.exception))

    # 14. Variant-level matching: two variants of the "same" product line, distinguished by SKU
    def test_matches_at_variant_level_not_template_level(self):
        template = self.env['product.template'].create({'name': 'Shared Template'})
        variant_a = self.env['product.product'].create({
            'product_tmpl_id': template.id, 'default_code': 'VAR-A',
        })
        self.env['product.product'].create({
            'product_tmpl_id': template.id, 'default_code': 'VAR-B',
        })
        result = self.job._resolve_product(line(sku='VAR-A'))
        self.assertEqual(result, variant_a)
        self.assertEqual(len(result), 1)

    # 15. Leading zeros preserved exactly
    def test_barcode_with_leading_zeros_is_preserved_exactly(self):
        p = self._product(name='P15', barcode='00012345')
        result = self.job._resolve_product(line(barcode='00012345'))
        self.assertEqual(result, p)
        # A barcode that differs only by the leading zero must NOT match.
        with self.assertRaises(ValueError):
            self.job._resolve_product(line(barcode='12345'))

    # 16. Company isolation
    def test_company_isolation(self):
        other_company = self.env['res.company'].create({'name': 'Other Co (Matching Test)'})
        self._product(name='WrongCompanyProduct', default_code='SKU-OTHERCO', company_id=other_company.id)
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku='SKU-OTHERCO'))
        self.assertIn('No Odoo product matches', str(ctx.exception))

    # 17. No automatic product creation
    def test_no_product_is_auto_created_on_failure(self):
        count_before = self.env['product.product'].search_count([])
        with self.assertRaises(ValueError):
            self.job._resolve_product(line(sku='DOES-NOT-EXIST'))
        self.assertEqual(self.env['product.product'].search_count([]), count_before)

    # 18. Existing product identifiers are never modified to force a match.
    # by_sku is given its OWN (disagreeing) barcode so this remains a real,
    # blocked conflict under UNIFIED-005's fallback rule -- the fallback only
    # trusts a SKU match whose product has NO barcode at all (see test 8b).
    def test_existing_product_identifiers_never_modified(self):
        by_sku = self._product(name='P18-by-sku', default_code='SKU-STABLE', barcode='8888888888889')
        by_barcode = self._product(name='P18-by-barcode', barcode='8888888888888')
        with self.assertRaises(ValueError):
            # SKU and barcode point at two disjoint products, and the SKU
            # match's own barcode disagrees -- a real conflict, not
            # something this method may "fix" by rewriting either
            # product's identifiers to make them agree.
            self.job._resolve_product(line(sku='SKU-STABLE', barcode='8888888888888'))
        by_sku.invalidate_recordset()
        by_barcode.invalidate_recordset()
        self.assertEqual(by_sku.default_code, 'SKU-STABLE')
        self.assertEqual(by_sku.barcode, '8888888888889')
        self.assertEqual(by_barcode.barcode, '8888888888888')
        self.assertFalse(by_barcode.default_code)

    # Not eligible for sale -> treated as no match (product eligibility rule)
    def test_product_not_eligible_for_sale_is_not_matched(self):
        self._product(name='NotForSale', default_code='SKU-NOTFORSALE', sale_ok=False)
        with self.assertRaises(ValueError) as ctx:
            self.job._resolve_product(line(sku='SKU-NOTFORSALE'))
        self.assertIn('No Odoo product matches', str(ctx.exception))

    # Never cross-match SKU against the barcode field or vice versa
    def test_sku_never_matched_against_barcode_field(self):
        self._product(name='BarcodeOnly', barcode='SHARED-VALUE')
        with self.assertRaises(ValueError):
            self.job._resolve_product(line(sku='SHARED-VALUE'))

    def test_barcode_never_matched_against_sku_field(self):
        self._product(name='SkuOnly', default_code='SHARED-VALUE-2')
        with self.assertRaises(ValueError):
            self.job._resolve_product(line(barcode='SHARED-VALUE-2'))
