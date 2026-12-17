"""Offline regression tests for Gmail permission failures in the worker."""
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from google.auth.exceptions import RefreshError

from taskflow.worker import is_missing_gmail_scope, scan_one


class GmailPermissionTests(unittest.TestCase):
    def test_missing_scope_requires_consent(self):
        for message in ("invalid_scope: Bad Request", "insufficientPermissions",
                        "ACCESS_TOKEN_SCOPE_INSUFFICIENT"):
            self.assertTrue(is_missing_gmail_scope(Exception(message)))
        self.assertFalse(is_missing_gmail_scope(Exception("503 Service Unavailable")))

    @patch("taskflow.worker._record_failed_run")
    @patch("taskflow.worker.db.set_needs_reconsent")
    @patch("taskflow.worker.run_scan", side_effect=RefreshError("invalid_scope: Bad Request"))
    @patch("taskflow.worker.gmail.credentials_from_refresh_token", return_value=object())
    @patch("taskflow.worker.decrypt_token", return_value="dummy-token")
    @patch("taskflow.worker.db.emails_scanned_recently", return_value=0)
    def test_scope_failure_flags_account_and_records_recovery(self, spent, decrypt,
                                                            credentials, scan, flag, record):
        uid = uuid.uuid4()
        candidate = SimpleNamespace(
            user_id=uid, email="test@example.com", refresh_token_enc="dummy",
            scan_requested_at=None, gmail_query=None, initial_lookback_days=None,
            max_emails_per_scan=None,
        )
        settings = SimpleNamespace(gemini_daily_emails_per_user=100, gmail_token_enc_key="dummy")
        conn = object()
        self.assertTrue(scan_one(settings, conn, candidate, object()))
        flag.assert_called_once_with(conn, uid)
        self.assertIn("Reconnect Gmail", record.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
