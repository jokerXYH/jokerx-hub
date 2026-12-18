"""Device restore isolation; only temporary saved states and fake upstream calls."""
import http.cookiejar
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
from attendance_api import ApiWorker


class RestoreBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "known.json"
        self.worker = unittest.mock.Mock()
        self.worker.username_of.return_value = "alice"

    def test_restore_uses_verified_binding_even_for_forged_or_empty_username(self):
        registry = server.SessionRegistry(self.worker, tokens_file=self.path)
        registry.remember("device-token")
        registry = server.SessionRegistry(self.worker, tokens_file=self.path)
        handler = object.__new__(server.ApiHandler)
        handler._send_json = unittest.mock.Mock()
        handler._run_worker = lambda token, action: (True, action())
        with patch.object(server, "SESSIONS", registry), patch.object(server, "WORKER", self.worker):
            for supplied in ("bob", "", None):
                handler._handle_restore_login("device-token", {"username": supplied})
        self.assertEqual(self.worker.restore.call_args_list,
                         [unittest.mock.call("device-token", "alice")] * 3)
        self.assertNotIn("device-token", self.path.read_text())

    def test_legacy_unbound_devices_must_login_again(self):
        for version, token in ((1, "device-token"), (2, server.SessionRegistry._token_hash("device-token"))):
            with self.subTest(version=version):
                self.path.write_text(json.dumps({"version": version, "tokens": [token]}))
                registry = server.SessionRegistry(self.worker, tokens_file=self.path)
                self.assertFalse(registry.is_known("device-token"))
                self.assertNotIn("device-token", self.path.read_text())
                registry.remember("device-token")
                self.assertTrue(server.SessionRegistry(self.worker, tokens_file=self.path).is_known("device-token"))

    def test_unverified_or_logged_out_token_cannot_gain_restore(self):
        registry = server.SessionRegistry(self.worker, tokens_file=self.path)
        self.worker.username_of.return_value = ""
        registry.remember("device-token")
        self.assertFalse(registry.is_known("device-token"))
        self.worker.username_of.return_value = "alice"
        registry.remember("device-token")
        registry.forget("device-token")
        self.assertFalse(server.SessionRegistry(self.worker, tokens_file=self.path).is_known("device-token"))

    def test_saved_session_requires_explicit_matching_account(self):
        self.path.write_text(json.dumps({"username": "bob", "base_url": "https://mock.xiaogj.com", "cookies": []}))
        worker = ApiWorker(state_file=self.path)
        with patch.object(worker, "_json_request", return_value={"Data": {"ID": "bob-id"}}) as upstream:
            self.assertIsNone(worker._load_saved_session(""))
            self.assertIsNone(worker._load_saved_session("alice"))
            self.assertEqual(upstream.call_count, 0)
            self.assertEqual(worker._load_saved_session("bob")["username"], "bob")

    def test_saving_other_account_keeps_each_account_isolated(self):
        worker = ApiWorker(state_file=self.path)
        for username in ("alice", "bob"):
            worker._save_state({"username": username, "base_url": "https://mock.xiaogj.com", "jar": http.cookiejar.CookieJar()})
        with patch.object(worker, "_json_request", return_value={"Data": {"ID": "mock-id"}}):
            alice = worker._load_saved_session("alice")
            self.assertIsNotNone(alice)
            self.assertEqual(alice["username"], "alice")
            self.assertEqual(worker._load_saved_session("bob")["username"], "bob")

    def test_non_object_saved_json_does_not_break_successful_login(self):
        self.path.write_text("[]")
        worker = ApiWorker(state_file=self.path)
        with patch.object(worker, "_login_session", return_value={
                "username": "alice", "base_url": "https://mock.xiaogj.com", "jar": http.cookiejar.CookieJar()}):
            try:
                worker.login("device-token", "alice", "fake-password")
            except Exception as error:
                self.fail(f"Malformed saved metadata must not break verified login: {error}")
        self.assertEqual(worker.username_of("device-token"), "alice")


if __name__ == "__main__":
    unittest.main()
