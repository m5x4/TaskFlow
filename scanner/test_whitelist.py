"""Offline tests for sender matching, catch-up retries, and scan checkpoints."""
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from taskflow import pipeline
from taskflow.config import ConfigError
from taskflow.gmail import MessageWindow
from taskflow.models import EmailMessage, ExtractionResult
from taskflow.whitelist import ApprovedSender, build_whitelist_query, sender_allowed


class SenderMatchingTests(unittest.TestCase):
    def setUp(self):
        self.added = datetime.now(timezone.utc) - timedelta(hours=1)
        self.sender = ApprovedSender("client@example.com", self.added)
        self.boundary = int(datetime.now(timezone.utc).timestamp())

    def allowed(self, header, when=None):
        return sender_allowed(header, when or self.added.timestamp() + 10,
                              [self.sender], None, self.boundary)

    def test_exact_address_and_case(self):
        self.assertTrue(self.allowed('Client <CLIENT@EXAMPLE.COM>'))
        for header in ['"client@example.com" <attacker@example.com>',
                       'other-client@example.com', 'client@example.com.evil.org',
                       'client@example.com, attacker@example.com', 'broken', '']:
            with self.subTest(header=header):
                self.assertFalse(self.allowed(header))

    def test_new_sender_is_future_only(self):
        self.assertFalse(self.allowed('client@example.com', self.added.timestamp() - .1))
        self.assertTrue(self.allowed('client@example.com', self.added.timestamp()))
        self.assertFalse(self.allowed('client@example.com', self.boundary))

    def test_query_has_bounded_sender_clauses(self):
        query = build_whitelist_query([self.sender], None, self.boundary)
        self.assertIn('from:"client@example.com"', query)
        self.assertIn('-in:spam -in:trash', query)
        self.assertNotIn('promotions', query)
        with self.assertRaises(ValueError):
            build_whitelist_query([], None, self.boundary)
        with self.assertRaises(ValueError):
            build_whitelist_query([ApprovedSender('a@example.com OR from:evil', self.added)], None, self.boundary)

    def test_historical_window_stays_fixed(self):
        sender = ApprovedSender('client@example.com', self.added, self.added)
        start, end = sender.bounds(9999999999, self.boundary, True)
        self.assertEqual(end - start, 3 * 86400)
        self.assertEqual(sender.bounds(None, self.boundary + 100, True), (start, end))
        self.assertTrue(sender_allowed(sender.email, start, [sender], None, self.boundary, True))
        self.assertFalse(sender_allowed(sender.email, end, [sender], None, self.boundary, True))


class ScanWhitelistTests(unittest.TestCase):
    def setUp(self):
        self.added = datetime.now(timezone.utc) - timedelta(hours=1)
        self.user = pipeline.ScanUser(uuid.uuid4(), 'owner@example.com', object())
        self.settings = SimpleNamespace(
            max_emails_per_scan=2, target_repo_path=None, max_index_files=400,
            gemini_requests_per_minute=0, max_body_chars=20000,
            gmail_query="-in:spam -in:trash -category:promotions",
        )
        self.conn = MagicMock()
        self.mocks = {}
        targets = {
            'db.connect': None, 'db.approved_senders': [ApprovedSender('client@example.com', self.added)],
            'db.last_covered_epoch': None, 'db.seen_message_ids': set(),
            'db.scan_checkpoint': (None, uuid.uuid4(), False),
            'db.start_scan_run': uuid.uuid4(), 'db.update_scan_progress': None,
            'db.set_scan_workload': None,
            'db.update_scan_totals': None,
            'db.finish_scan_run': None, 'db.complete_sender_backfills': None,
            'gmail.build_service': object(), 'make_client': object(),
            'gmail.list_message_ids': MessageWindow(['m1', 'm2', 'm3'], 3),
            'gmail.fetch_sender_metadata': ('Client <client@example.com>', self.added.timestamp() + 10),
            'extract_tasks': ExtractionResult(is_actionable=False, reasoning='No task', tasks=[]),
            '_persist': None,
        }
        for target, result in targets.items():
            patcher = patch('taskflow.pipeline.' + target, return_value=result)
            self.mocks[target] = patcher.start()
            self.addCleanup(patcher.stop)
        self.mocks['db.connect'].return_value = MagicMock()
        self.mocks['db.connect'].return_value.__enter__.return_value = self.conn
        self.fetch = patch('taskflow.pipeline.gmail.fetch_message').start()
        self.addCleanup(patch.stopall)
        self.fetch.side_effect = lambda service, mid, cap: EmailMessage(
            mid, 'thread-' + mid, 'Client <client@example.com>', 'Subject',
            self.added + timedelta(seconds=10), 'Snippet', 'Body',
        )

    def test_empty_list_never_touches_gmail_or_gemini(self):
        self.mocks['db.approved_senders'].return_value = []
        with self.assertRaises(ConfigError):
            pipeline.run_scan(self.settings, user=self.user)
        self.mocks['gmail.build_service'].assert_not_called()
        self.mocks['make_client'].assert_not_called()

    def test_anonymous_scan_cannot_bypass_whitelist(self):
        with self.assertRaises(ConfigError):
            pipeline.run_scan(self.settings)

    def test_unapproved_body_is_never_fetched(self):
        self.mocks['gmail.fetch_sender_metadata'].return_value = ('"client@example.com" <evil@example.com>', self.added.timestamp() + 10)
        summary = pipeline.run_scan(self.settings, user=self.user)
        self.assertEqual(summary.emails_seen, 0)
        self.fetch.assert_not_called()
        self.mocks['extract_tasks'].assert_not_called()

    def test_dedupe_precedes_cap_and_limits_are_respected(self):
        self.mocks['db.seen_message_ids'].return_value = {'m1'}
        summary = pipeline.run_scan(self.settings, user=self.user, limit=100)
        self.assertEqual([call.args[1] for call in self.fetch.call_args_list], ['m2', 'm3'])
        self.assertEqual(summary.emails_seen, 2)
        self.assertIsNotNone(self.mocks['db.finish_scan_run'].call_args.kwargs['covered_through_epoch'])

    def test_capped_run_does_not_skip_remaining_mail(self):
        summary = pipeline.run_scan(self.settings, user=self.user, limit=1)
        self.assertEqual(summary.emails_seen, 1)
        self.assertEqual(summary.emails_deferred, 2)
        self.assertIsNone(self.mocks['db.finish_scan_run'].call_args.kwargs['covered_through_epoch'])

    def test_historical_batches_keep_checkpoint_and_resume(self):
        self.mocks['db.approved_senders'].return_value = [ApprovedSender('client@example.com', self.added, self.added + timedelta(minutes=1))]
        summary = pipeline.run_scan(self.settings, user=self.user)
        self.assertEqual(summary.emails_deferred, 1)
        self.assertEqual(self.mocks['db.start_scan_run'].call_args.kwargs['scan_kind'], 'backfill')
        self.assertIsNone(self.mocks['db.finish_scan_run'].call_args.kwargs['covered_through_epoch'])
        self.mocks['db.complete_sender_backfills'].assert_not_called()
        self.mocks['db.seen_message_ids'].return_value = {'m1', 'm2'}
        summary = pipeline.run_scan(self.settings, user=self.user)
        self.assertEqual(summary.emails_deferred, 0)
        self.mocks['db.complete_sender_backfills'].assert_called_once()

    def test_failed_history_is_not_marked_complete(self):
        self.mocks['db.approved_senders'].return_value = [ApprovedSender('client@example.com', self.added, self.added + timedelta(minutes=1))]
        self.mocks['gmail.list_message_ids'].return_value = MessageWindow(['m1'], 1)
        self.mocks['extract_tasks'].side_effect = RuntimeError('Temporary API failure')
        summary = pipeline.run_scan(self.settings, user=self.user)
        self.assertFalse(summary.ok)
        self.mocks['db.complete_sender_backfills'].assert_not_called()

    def test_dry_run_does_not_write(self):
        pipeline.run_scan(self.settings, user=self.user, dry_run=True)
        self.mocks['db.start_scan_run'].assert_not_called()
        self.mocks['_persist'].assert_not_called()
        self.mocks['db.complete_sender_backfills'].assert_not_called()
        self.mocks['db.update_scan_totals'].assert_not_called()

    def test_saved_email_count_is_published_before_scan_finishes(self):
        result = self.mocks['extract_tasks'].return_value
        calls = 0

        def extract(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.assertEqual(self.mocks['db.update_scan_totals'].call_args.kwargs['emails_seen'], 1)
                self.mocks['db.finish_scan_run'].assert_not_called()
            return result

        self.mocks['extract_tasks'].side_effect = extract
        pipeline.run_scan(self.settings, user=self.user)
        self.assertEqual([c.kwargs['emails_seen'] for c in self.mocks['db.update_scan_totals'].call_args_list], [1, 2])

    def test_failed_email_does_not_publish_uncommitted_work(self):
        attempts = 0

        def persist(conn, email, result, summary, user_id):
            nonlocal attempts
            attempts += 1
            summary.tasks_created += 1
            if attempts == 1:
                raise RuntimeError('Task write failed')

        self.mocks['_persist'].side_effect = persist
        summary = pipeline.run_scan(self.settings, user=self.user)
        self.assertFalse(summary.ok)
        self.assertEqual(summary.emails_seen, 1)
        self.assertEqual(summary.tasks_created, 1)
        self.mocks['db.update_scan_totals'].assert_called_once()
        self.assertEqual(self.mocks['db.update_scan_totals'].call_args.kwargs['emails_seen'], 1)
        self.assertEqual(self.mocks['db.update_scan_totals'].call_args.kwargs['tasks_created'], 1)

    def test_selected_checkpoint_includes_mail_before_sender_was_added(self):
        since = int((self.added - timedelta(days=5)).timestamp())
        version = uuid.uuid4()
        self.mocks['db.scan_checkpoint'].return_value = (since, version, True)
        older = self.added - timedelta(days=2)
        self.mocks['gmail.list_message_ids'].return_value = MessageWindow(['old'], 1)
        self.mocks['gmail.fetch_sender_metadata'].return_value = ('client@example.com', older.timestamp())
        self.fetch.side_effect = lambda *args: EmailMessage('old', 'thread', 'client@example.com',
                                                          'Old mail', older, '', 'body')
        summary = pipeline.run_scan(self.settings, user=self.user)
        self.assertEqual(summary.emails_seen, 1)
        self.assertEqual(self.mocks['db.finish_scan_run'].call_args.kwargs['checkpoint_version'], version)
        self.assertEqual(self.mocks['db.start_scan_run'].call_args.kwargs['scan_kind'], 'normal')

    def test_selected_checkpoint_takes_priority_over_three_day_request(self):
        since = int((self.added - timedelta(days=5)).timestamp())
        self.mocks['db.scan_checkpoint'].return_value = (since, uuid.uuid4(), True)
        self.mocks['db.approved_senders'].return_value = [ApprovedSender('client@example.com', self.added, self.added)]
        pipeline.run_scan(self.settings, user=self.user)
        self.assertEqual(self.mocks['db.start_scan_run'].call_args.kwargs['scan_kind'], 'normal')
        self.mocks['db.complete_sender_backfills'].assert_not_called()


if __name__ == '__main__':
    unittest.main()
