from datetime import datetime
from unittest.mock import patch

from odoo.tests import tagged

from .test_order_import_cron_hardening import TestOrderImportCronHardening as _Base


@tagged('post_install', '-at_install', 'amazon_v1121_cursor')
class TestV1121OrderCursor(_Base):
    """11.21.0: the import cursor must move forward and never re-run a drained window."""

    def test_window_starts_at_initial_instant_on_first_run(self):
        self.instance.write({'initial_order_import_from': datetime(2026, 12, 31, 21, 40, 24)})
        date_from, _to = self.instance._get_order_import_window()
        self.assertEqual(date_from, datetime(2026, 12, 31, 21, 40, 24))

    def test_window_follows_last_sync_after_first_drain(self):
        self.instance.write({
            'initial_order_import_from': datetime(2026, 12, 31, 21, 40, 24),
            'last_order_sync': datetime(2027, 1, 1, 8, 30, 0),
        })
        date_from, _to = self.instance._get_order_import_window()
        self.assertEqual(date_from, datetime(2027, 1, 1, 8, 20, 0))   # minus 10 min overlap

    def test_bounded_backfill_keeps_exact_window(self):
        self.instance.write({
            'initial_order_import_from': datetime(2026, 10, 24, 22, 0, 0),
            'initial_order_import_to': datetime(2026, 10, 31, 22, 0, 0),
            'last_order_sync': datetime(2026, 10, 31, 22, 0, 0),
        })
        date_from, date_to = self.instance._get_order_import_window()
        self.assertEqual(date_from, datetime(2026, 10, 24, 22, 0, 0))
        self.assertEqual(date_to, datetime(2026, 10, 31, 22, 0, 0))

    def test_drained_continuation_retires_capped_parents(self):
        self.instance.last_order_sync = datetime(2026, 7, 1, 0, 0, 0)
        pool = [self._order('V21-%02d' % i, sku='UNMAPPED-SKU', channel='MFN') for i in range(25)]
        job = self._drive(self._new_job(max_orders=10), pool)
        chain = [job]
        for _ in range(5):
            if job.state != 'capped':
                break
            with (patch.object(type(self.instance), '_auto_fix_region', return_value=True),
                  patch.object(type(self.instance), '_check_required_fields', return_value=True)):
                job, _c, _w = self.instance._queue_order_import_job()
            self._drive(job, pool)
            chain.append(job)
        self.assertIn(job.state, ('done', 'partial'))
        for parent in chain[:-1]:
            self.assertEqual(parent.state, 'continued')
            self.assertFalse(parent.next_token)
        # next queue opens a brand-new window, not another continuation
        with (patch.object(type(self.instance), '_auto_fix_region', return_value=True),
              patch.object(type(self.instance), '_check_required_fields', return_value=True)):
            fresh, created, _w = self.instance._queue_order_import_job()
        self.assertTrue(created)
        self.assertFalse(fresh.continuation_of_id)


@tagged('post_install', '-at_install', 'amazon_v1121_cron')
class TestV1121Phase7CronBudget(_Base):
    def test_cron_processes_at_most_limit_jobs_per_run(self):
        Job = self.env['amazon.phase7.job'].sudo()
        calls = []
        with patch.object(type(Job), '_run_one_turn', lambda rec: calls.append(rec.id)):
            for _i in range(5):
                Job.create({'instance_id': self.instance.id, 'operation_type': 'customer_returns',
                            'state': 'pending'})
            done = Job.cron_process_jobs()
        self.assertLessEqual(done, 3)


@tagged('post_install', '-at_install', 'amazon_v1121_onebox')
class TestV1121OneBoxWizard(_Base):
    def test_packing_group_is_selectable_when_option_has_several_groups(self):
        """The action only pre-fills the group when there is exactly one, so the
        field must stay editable for options that carry several packing groups."""
        field = self.env['amazon.fba.packing.group.one.box.wizard']._fields['packing_group_id']
        self.assertFalse(field.readonly)
        self.assertTrue(field.required)
