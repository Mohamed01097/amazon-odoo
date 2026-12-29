import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Re-derive line categories for settlements that have no entry yet.

    Settlements imported before the V8/V9 classification fixes keep stale
    categories (for example a removal return fee as a generic Amazon fee).
    Only settlements WITHOUT any accounting entry are touched: reclassifying
    a settlement that already has an entry is refused by the model itself.
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    settlements = env['amazon.settlement.report'].with_context(
        active_test=False).search([])
    changed = 0
    for settlement in settlements:
        try:
            with cr.savepoint():
                if not settlement._all_moves():
                    changed += settlement.action_reclassify_lines()
        except Exception:  # pragma: no cover - never block an upgrade
            _logger.exception(
                'Could not reclassify settlement %s', settlement.settlement_id)
    _logger.info('Reclassified %s settlement line(s) without an entry', changed)
