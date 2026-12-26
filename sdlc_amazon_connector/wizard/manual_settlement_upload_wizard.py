import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Generous but finite -- real Amazon flat files for a 2-week settlement are a
# few MB at most; this exists to reject something clearly wrong (e.g. a
# different file picked by mistake) rather than to tune for a specific size.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_EXTENSIONS = ('.txt', '.tsv', '.csv')


class AmazonManualSettlementUploadWizard(models.TransientModel):
    """Manual upload of an Amazon settlement flat file.

    Reuses ``amazon.settlement.report.import_flat_file()`` verbatim -- the
    same engine the automatic report-download cron uses -- so manually
    uploaded and automatically fetched settlements are parsed identically
    and dedupe against each other for free (both key on settlement-id).

    Deliberately does not call ``action_create_accounting_entry()``: this
    wizard only imports and reconciles; posting an accounting entry stays a
    separate, explicit, human action on the resulting settlement record.

    No Amazon API call is made anywhere in this wizard -- it only reads the
    uploaded file and calls the local import engine.
    """

    _name = 'amazon.manual.settlement.upload.wizard'
    _description = 'Manually Upload an Amazon Settlement File'

    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company,
    )
    instance_id = fields.Many2one(
        'amazon.instance', string='Amazon Instance', required=True,
        domain="[('company_id', '=', company_id)]",
    )
    settlement_file = fields.Binary('Settlement File', required=True, attachment=False)
    filename = fields.Char('Filename', required=True)

    @api.onchange('company_id')
    def _onchange_company_id(self):
        if self.instance_id and self.instance_id.company_id != self.company_id:
            self.instance_id = False

    def _check_settlement_upload_access(self):
        self.ensure_one()
        user = self.env.user
        if (
            self.env.su
            or user.has_group('base.group_system')
            or user.has_group('sdlc_amazon_connector.group_amazon_manager')
            or user.has_group('account.group_account_manager')
        ):
            return
        raise UserError(_(
            'Only an Amazon Connector Manager, an Accounting Manager, or a '
            'Technical Administrator can upload a settlement file.'
        ))

    def _decode_file(self):
        self.ensure_one()
        import base64
        if not self.settlement_file:
            raise UserError(_('Attach a settlement file.'))
        name = (self.filename or '').strip()
        if not name:
            raise UserError(_('A filename is required.'))
        if not name.lower().endswith(ALLOWED_EXTENSIONS):
            raise UserError(_(
                'Unsupported file type %(name)s. Upload the Amazon settlement '
                'flat file as .txt, .tsv or .csv.',
                name=name,
            ))
        try:
            raw_bytes = base64.b64decode(self.settlement_file, validate=True)
        except Exception as exc:  # noqa: BLE001 - any malformed base64 is a clear user error
            raise UserError(_('The uploaded file could not be read: %s') % exc) from exc
        if not raw_bytes:
            raise UserError(_('The uploaded file is empty.'))
        if len(raw_bytes) > MAX_UPLOAD_BYTES:
            raise UserError(_(
                'The file is too large (%(size)s bytes; maximum is %(max)s bytes).',
                size=len(raw_bytes), max=MAX_UPLOAD_BYTES,
            ))
        for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
            try:
                return raw_bytes.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise UserError(_(
            'Could not decode the file as text (tried UTF-8 and common fallback encodings).'
        ))

    def action_import(self):
        self.ensure_one()
        self._check_settlement_upload_access()
        if self.instance_id.company_id != self.company_id:
            raise UserError(_(
                'The selected Amazon instance does not belong to the selected company.'
            ))
        raw_text = self._decode_file()

        # _check_settlement_upload_access() above is the real authorization
        # gate for this wizard (Amazon Manager / Accounting Manager /
        # Technical Administrator). import_flat_file() writes an internal
        # diagnostic field restricted to Technical Administrator only --
        # previously only ever exercised by sudo'd cron calls, never by an
        # ordinary manager -- so run the import itself as sudo now that the
        # wizard's own access check has already passed.
        Settlement = self.env['amazon.settlement.report'].sudo().with_company(self.company_id)
        try:
            rows = Settlement._flat_file_rows(raw_text)
        except Exception as exc:  # noqa: BLE001 - surface as a clear, actionable error
            raise UserError(_('The file does not look like an Amazon settlement '
                               'flat file: %s') % exc) from exc

        settlement_ids_in_file = {
            str(row.get('settlement-id') or '').strip() for row in rows
        } - {''}
        if not settlement_ids_in_file:
            raise UserError(_('No settlement-id was found in the uploaded file.'))

        # import_flat_file() upserts by (instance, settlement-id) -- re-running
        # it against an already-imported settlement would silently rewrite
        # that settlement's lines, desynchronizing any accounting entry
        # already generated from them. Block that here, before the engine
        # ever runs, rather than inside the shared import engine itself.
        existing = Settlement.sudo().search([
            ('instance_id', '=', self.instance_id.id),
            ('settlement_id', 'in', list(settlement_ids_in_file)),
        ])
        if existing:
            # Block on ANY posted entry, not only when every one of a
            # multi-month settlement's entries is posted -- re-importing
            # would desynchronize whichever entry already is, even if a
            # later month's is still draft.
            posted = existing.filtered(lambda s: any(move.state == 'posted' for move in s._all_moves()))
            if posted:
                raise UserError(_(
                    'Settlement(s) %(ids)s already have a POSTED accounting entry. '
                    'Re-importing is blocked to avoid desynchronizing posted figures.',
                    ids=', '.join(posted.mapped('settlement_id')),
                ))
            raise UserError(_(
                'Settlement(s) %(ids)s already exist for this instance. Re-uploading '
                'the same settlement is blocked to prevent silently overwriting '
                'existing data. Review or remove the existing record first if a '
                'genuine correction is intended.',
                ids=', '.join(existing.mapped('settlement_id')),
            ))

        log = self.env['amazon.sync.log'].sudo().log_start(
            self.instance_id, 'settlement_import',
            request_data={
                'source': 'manual_upload', 'filename': self.filename,
                'size_bytes': len(raw_text.encode('utf-8')),
            },
        )
        try:
            result = Settlement.import_flat_file(self.instance_id, raw_text, {'reportId': False})
        except Exception as exc:  # noqa: BLE001 - log then re-raise as a clear user error
            log.log_fail(str(exc))
            if isinstance(exc, UserError):
                raise
            raise UserError(_('Import failed: %s') % exc) from exc

        settlements = result.get('settlements') or Settlement.browse()
        if not settlements:
            log.log_fail(_('The file was read but produced no settlement records.'))
            raise UserError(_('The file was read but produced no settlement records.'))

        log.log_success(
            summary=_(
                'Manually imported %(count)s settlement(s) from %(filename)s '
                '(%(processed)s rows processed, %(failed)s rows failed).',
                count=len(settlements), filename=self.filename,
                processed=result.get('processed', 0), failed=result.get('failed', 0),
            ),
            records_processed=result.get('processed', 0),
            records_created=len(settlements),
        )

        action = {
            'type': 'ir.actions.act_window',
            'res_model': 'amazon.settlement.report',
            'name': _('Imported Settlement(s)'),
            'context': {'create': False},
        }
        if len(settlements) == 1:
            action.update({
                'view_mode': 'form', 'res_id': settlements.id, 'target': 'current',
            })
        else:
            action.update({
                'view_mode': 'list,form',
                'domain': [('id', 'in', settlements.ids)],
            })
        return action
