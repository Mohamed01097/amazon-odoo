"""PROD-009: automated tests for the manual settlement upload wizard.

Exercises only the wizard layer (file handling, access control, duplicate/
posted protection, company isolation) -- the underlying import_flat_file()
engine's own parsing/classification correctness is already covered
exhaustively by test_settlement_flat_file_fixes.py and
test_patch_classification_fees_reserved.py and is not re-tested here.

No network call is made anywhere in this file; the wizard itself never
calls any external API.
"""
import base64

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

SETTLEMENT_HEADER = [
    'settlement-id', 'settlement-start-date', 'settlement-end-date', 'deposit-date',
    'total-amount', 'currency', 'transaction-type', 'order-id', 'merchant-order-id',
    'adjustment-id', 'shipment-id', 'marketplace-name', 'amount-type',
    'amount-description', 'amount', 'fulfillment-id', 'posted-date',
    'posted-date-time', 'order-item-code', 'merchant-order-item-id',
    'merchant-adjustment-item-id', 'sku', 'quantity-purchased', 'promotion-id',
]


def _valid_file(settlement_id='WIZ-SETTLE-1', total=100.0):
    head = dict.fromkeys(SETTLEMENT_HEADER, '')
    head.update({
        'settlement-id': settlement_id,
        'settlement-start-date': '2026-09-01T00:00:00+00:00',
        'settlement-end-date': '2026-09-04T23:59:59+00:00',
        'deposit-date': '2026-09-05T00:00:00+00:00',
        'total-amount': '%.2f' % total, 'currency': 'EGP',
    })
    row = dict.fromkeys(SETTLEMENT_HEADER, '')
    row.update({
        'settlement-id': settlement_id, 'transaction-type': 'Order',
        'amount-type': 'ItemPrice', 'amount-description': 'Principal',
        'amount': '%.2f' % total, 'marketplace-name': 'Amazon.eg',
        'posted-date': '2026-09-02',
    })
    lines = [
        '\t'.join(SETTLEMENT_HEADER),
        '\t'.join(head[k] for k in SETTLEMENT_HEADER),
        '\t'.join(row[k] for k in SETTLEMENT_HEADER),
    ]
    return ('\n'.join(lines) + '\n').encode('utf-8')


@tagged('post_install', '-at_install', 'amazon_manual_settlement_upload')
class TestManualSettlementUploadWizard(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env['res.company'].sudo().create({'name': 'Wizard Test Co'})
        self.other_company = self.env['res.company'].sudo().create({'name': 'Wizard Other Co'})
        self.journal = self.env['account.journal'].sudo().with_company(self.company).create({
            'name': 'Amazon Settlements', 'code': 'AMZW', 'type': 'general',
            'company_id': self.company.id,
        })
        clearing = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '729001', 'name': 'Wizard Clearing', 'account_type': 'asset_current',
            'company_ids': [Command.set([self.company.id])],
        })
        sales = self.env['account.account'].sudo().with_company(self.company).create({
            'code': '729002', 'name': 'Wizard Sales', 'account_type': 'income',
            'company_ids': [Command.set([self.company.id])],
        })
        self.instance = self.env['amazon.instance'].sudo().create({
            'name': 'Wizard Test Instance', 'company_id': self.company.id,
            'seller_id': 'WIZ-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU', 'region': 'eu',
            'settlement_journal_id': self.journal.id,
            'settlement_accounting_cutoff_date': fields.Date.from_string('2026-09-01'),
            'amazon_clearing_account_id': clearing.id,
            'amazon_sales_account_id': sales.id,
        })
        self.other_instance = self.env['amazon.instance'].sudo().create({
            'name': 'Other Co Instance', 'company_id': self.other_company.id,
            'seller_id': 'OTHER-SELLER', 'marketplace_id': 'ARBP9OOSHTCHU', 'region': 'eu',
        })
        self.manager_user = self.env['res.users'].sudo().create({
            'name': 'Amazon Manager', 'login': 'wiz_amazon_manager',
            'company_id': self.company.id,
            'company_ids': [Command.set([self.company.id, self.other_company.id])],
            'group_ids': [Command.set([
                self.env.ref('sdlc_amazon_connector.group_amazon_manager').id,
                self.env.ref('base.group_user').id,
            ])],
        })
        self.plain_user = self.env['res.users'].sudo().create({
            'name': 'Plain User', 'login': 'wiz_plain_user',
            'company_id': self.company.id,
            'company_ids': [Command.set([self.company.id, self.other_company.id])],
            'group_ids': [Command.set([self.env.ref('base.group_user').id])],
        })

    def _wizard(self, user, **kwargs):
        values = {
            'company_id': self.company.id, 'instance_id': self.instance.id,
            'filename': 'settlement.txt',
            'settlement_file': base64.b64encode(_valid_file()),
        }
        values.update(kwargs)
        return self.env['amazon.manual.settlement.upload.wizard'].with_user(user).create(values)

    def test_01_valid_file_imports_and_returns_a_reconciliation_preview(self):
        wizard = self._wizard(user=self.manager_user)
        action = wizard.action_import()
        self.assertEqual(action['res_model'], 'amazon.settlement.report')
        settlement = self.env['amazon.settlement.report'].browse(action['res_id'])
        self.assertEqual(settlement.settlement_id, 'WIZ-SETTLE-1')
        self.assertFalse(settlement.account_move_id)  # never auto-posts/auto-creates an entry

    def test_02_duplicate_settlement_is_blocked(self):
        wizard1 = self._wizard(user=self.manager_user)
        wizard1.action_import()
        wizard2 = self._wizard(user=self.manager_user)
        with self.assertRaises(UserError):
            wizard2.action_import()

    def test_03_settlement_with_posted_entry_cannot_be_reimported(self):
        wizard1 = self._wizard(user=self.manager_user)
        action = wizard1.action_import()
        settlement = self.env['amazon.settlement.report'].browse(action['res_id'])
        settlement.sudo().action_create_accounting_entry()
        settlement.account_move_id.sudo().action_post()
        wizard2 = self._wizard(user=self.manager_user)
        with self.assertRaises(UserError) as ctx:
            wizard2.action_import()
        self.assertIn('POSTED', str(ctx.exception).upper())

    def test_04_malformed_file_is_rejected_clearly(self):
        wizard = self._wizard(
            user=self.manager_user,
            settlement_file=base64.b64encode(b'this is not a settlement file at all'),
        )
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_04b_blank_file_is_rejected(self):
        """A Binary field with required=True already refuses a literally
        empty value at the ORM level before this wizard's own code ever
        runs; exercise the next-weakest case instead -- content that
        decodes fine but carries no settlement-id at all."""
        wizard = self._wizard(
            user=self.manager_user,
            settlement_file=base64.b64encode(b'\n   \n\t\n'),
        )
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_04c_wrong_extension_is_rejected(self):
        wizard = self._wizard(user=self.manager_user, filename='settlement.pdf')
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_04d_oversized_file_is_rejected(self):
        from odoo.addons.sdlc_amazon_connector.wizard.manual_settlement_upload_wizard import (
            MAX_UPLOAD_BYTES,
        )
        oversized = b'x' * (MAX_UPLOAD_BYTES + 1)
        wizard = self._wizard(user=self.manager_user, settlement_file=base64.b64encode(oversized))
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_05_unauthorized_user_is_rejected(self):
        wizard = self._wizard(user=self.plain_user)
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_06_cross_company_instance_is_rejected(self):
        wizard = self._wizard(user=self.manager_user, instance_id=self.other_instance.id)
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_07_no_external_api_call_is_made(self):
        """The wizard must never touch the network -- patch requests.request
        to explode if anything tries, and confirm the import still succeeds."""
        from unittest.mock import patch

        def _boom(*args, **kwargs):
            raise AssertionError('The manual upload wizard must not make any HTTP request.')

        with patch('odoo.addons.sdlc_amazon_connector.models.amazon_api.requests.request', side_effect=_boom):
            wizard = self._wizard(user=self.manager_user)
            wizard.action_import()
