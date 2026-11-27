# -*- coding: utf-8 -*-
"""批量考勤任务进度回归：不连接真实校管家，不写入任何真实数据。"""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from attendance_api import ApiError  # noqa: E402


class _FakeBatchWorker:
    def __init__(self, fail_keys=(), pending_keys=()):
        self.fail_keys = set(fail_keys)
        self.pending_keys = set(pending_keys)
        self.calls = []

    def username_of(self, token):
        return "tester" if token == "test-token" else ""

    def list_courses(self, token):
        return [dict(course, done=False) for course in COURSES]

    def complete_all_present(self, token, key, notify_parents=False, request_id=""):
        self.calls.append((token, key, notify_parents, request_id))
        time.sleep(0.05)
        if key in self.fail_keys:
            raise ApiError("模拟失败")
        return {"ok": True, "changed": 2, "total": 2, "verified": key not in self.pending_keys}


COURSES = [
    {"key": "course-1", "classCode": "数学 A 班", "total": 2},
    {"key": "course-2", "classCode": "数学 B 班", "total": 3},
]


class _QuietApiHandler(server.ApiHandler):
    def log_message(self, *args):
        pass


class BatchJobTests(unittest.TestCase):
    def setUp(self):
        self.original_worker = server.WORKER
        self.addCleanup(setattr, server, "WORKER", self.original_worker)
    def test_progress_moves_from_queued_to_done(self):
        worker = _FakeBatchWorker()
        server.WORKER = worker
        job = server.BatchJob("token-1", "tester", COURSES, False)

        server._run_batch_job(job)
        snapshot = job.snapshot()

        self.assertTrue(snapshot["done"])
        self.assertEqual(snapshot["total"], 2)
        self.assertEqual(snapshot["processed"], 2)
        self.assertEqual(snapshot["succeeded"], 2)
        self.assertEqual(snapshot["failed"], 0)
        self.assertEqual(snapshot["percent"], 100)
        self.assertEqual([item["state"] for item in snapshot["items"]], ["done", "done"])
        self.assertEqual([call[1] for call in worker.calls], ["course-1", "course-2"])
        self.assertTrue(all(call[3].startswith("batch-") for call in worker.calls))

    def test_one_failure_does_not_stop_following_courses(self):
        server.WORKER = _FakeBatchWorker(fail_keys={"course-1"})
        job = server.BatchJob("token-1", "tester", COURSES, True)

        server._run_batch_job(job)
        snapshot = job.snapshot()

        self.assertEqual(snapshot["items"][0]["state"], "failed")
        self.assertEqual(snapshot["items"][0]["message"], "模拟失败")
        self.assertEqual(snapshot["items"][1]["state"], "done")
        self.assertEqual(snapshot["failed"], 1)
        self.assertEqual(snapshot["succeeded"], 1)
        self.assertIn("失败 1 门", snapshot["message"])

    def test_snapshot_is_a_copy(self):
        job = server.BatchJob("token-1", "tester", COURSES, False)
        snapshot = job.snapshot()
        snapshot["items"][0]["state"] = "failed"
        self.assertEqual(job.snapshot()["items"][0]["state"], "queued")

    def test_unverified_result_is_pending_and_never_counted_as_success_or_failure(self):
        server.WORKER = _FakeBatchWorker(pending_keys={"course-1"})
        job = server.BatchJob("token-1", "tester", COURSES, False)
        server._run_batch_job(job)
        snapshot = job.snapshot()
        self.assertEqual([item["state"] for item in snapshot["items"]], ["pending", "done"])
        self.assertTrue(snapshot["done"])
        self.assertEqual(snapshot["processed"], 2)
        self.assertEqual(snapshot["percent"], 100)
        self.assertEqual(snapshot["succeeded"], 1)
        self.assertEqual(snapshot["pending"], 1)
        self.assertEqual(snapshot["failed"], 0)
        self.assertIn("待确认 1 门", snapshot["message"])
        self.assertNotIn("全部完成", snapshot["message"])

    def test_unverified_takes_precedence_over_unchanged(self):
        job = server.BatchJob("token-1", "tester", COURSES[:1], False)
        job.set_result(0, {"verified": False, "unchanged": True})
        job.finish()
        self.assertEqual(job.snapshot()["items"][0]["state"], "pending")
        self.assertIn("待确认", job.snapshot()["items"][0]["message"])


class BatchApiTests(unittest.TestCase):
    """HTTP 层：启动任务后能轮询到逐课程进度。"""

    def setUp(self):
        self.original_worker = server.WORKER
        self.original_sessions = server.SESSIONS
        self.addCleanup(setattr, server, "WORKER", self.original_worker)
        self.addCleanup(setattr, server, "SESSIONS", self.original_sessions)
        self.worker = _FakeBatchWorker()
        server.WORKER = self.worker
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        server.SESSIONS = server.SessionRegistry(
            self.worker, tokens_file=Path(self.tempdir.name) / "tokens.json")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietApiHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.token = "test-token"

    def test_batch_api_reports_progress(self):
        start = self._request(
            "POST", "/api/batch",
            {"keys": ["course-1", "course-2"], "notifyParents": False},
        )
        self.assertEqual(start["status"], 202)
        self.assertFalse(start["body"]["done"])
        self.assertEqual(start["body"]["total"], 2)
        job_id = start["body"]["jobId"]

        deadline = time.time() + 5
        snapshot = start["body"]
        while time.time() < deadline:
            result = self._request(
                "GET", f"/api/batch/status?jobId={job_id}", None)
            self.assertEqual(result["status"], 200)
            snapshot = result["body"]
            if snapshot["done"]:
                break
            time.sleep(0.02)
        self.assertTrue(snapshot["done"], "任务未在超时内完成")
        self.assertEqual(snapshot["processed"], 2)
        self.assertEqual(snapshot["succeeded"], 2)
        self.assertEqual([item["state"] for item in snapshot["items"]],
                         ["done", "done"])
        self.assertEqual(len(self.worker.calls), 2)

    def _request(self, method, path, body):
        data = None
        headers = {"X-Session-Token": self.token}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return {
                    "status": response.status,
                    "body": json.loads(response.read().decode("utf-8")),
                }
        except urllib.error.HTTPError as error:
            return {
                "status": error.code,
                "body": json.loads(error.read().decode("utf-8")),
            }


if __name__ == "__main__":
    unittest.main()
