# -*- coding: utf-8 -*-
"""纯接口考勤稳定性回归：重试、提交回读、重复执行不重复写入。"""

import http.cookiejar
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import attendance_api  # noqa: E402
from attendance_api import ApiWorker, ApiError  # noqa: E402


class _MockHandler(BaseHTTPRequestHandler):
    """模拟校管家接口，并在 SetAttendance 后真实切换学员状态。"""

    state = {}
    counts = {}
    fail_set_after_apply = False
    finished = 0
    students = []
    reject_set = False

    def log_message(self, *args):
        pass

    @classmethod
    def reset(cls):
        cls.state = {"student-1": 0, "student-2": 0}
        cls.counts = {"attendance": 0, "dictionary": 0, "query": 0, "set": 0}
        cls.fail_set_after_apply = False
        cls.finished = 0
        cls.students = []
        cls.reject_set = False

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/Course/GetAttendance"):
            self.counts["attendance"] += 1
            self._json({
                "ErrorCode": 200,
                "Data": {
                    "updateTime": "2026-11-01T09:55:00",
                    "Finished": self.finished,
                    "Teacher": [{"ID": "teacher-1", "Role": 1}],
                    "students": self.students or [
                        {
                            "ID": student_id,
                            "Name": student_id,
                            "IsAttend": value,
                            "AbsentCauseID": "",
                            "AbsentCauseName": "",
                        }
                        for student_id, value in self.state.items()
                    ],
                },
            })
        elif self.path.startswith("/api/Dictionary/Get"):
            self.counts["dictionary"] += 1
            self._json({
                "ErrorCode": 200,
                "Data": [{"ID": "cause-1", "Value": "01-事假", "Status": 1}],
            })
        elif self.path.startswith("/api/flaky"):
            self.counts["flaky"] = self.counts.get("flaky", 0) + 1
            if self.counts["flaky"] < 3:
                self._json({"ErrorCode": 503}, status=503)
            else:
                self._json({"ErrorCode": 200, "Data": {"ok": True}})
        else:
            self._json({"ErrorCode": 200, "Data": {}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.path.startswith("/api/Course/Query"):
            self.counts["query"] += 1
            self._json({
                "ErrorCode": 200,
                "TotalCount": 1,
                "Data": [{
                    "ID": "course-1",
                    "StartTime": "2026-11-01T10:20:00",
                    "EndTime": "2026-11-01T11:50:00",
                    "UpdateTime": "2026-11-01T09:00:00",
                }],
            })
        elif self.path.startswith("/api/Course/SetAttendance"):
            self.counts["set"] += 1
            if self.reject_set:
                self._json({"ErrorCode": 400, "ErrorMsg": "invalid attendance"}, status=400)
                return
            payload = json.loads(parse_qs(raw.decode())["data"][0])
            type(self).students = payload["Students"]
            type(self).finished = 1
            for key in self.state:
                self.state[key] = 1
            if self.fail_set_after_apply:
                self._json({"ErrorCode": 500, "ErrorMsg": "gateway"}, status=500)
            else:
                self._json({"ErrorCode": 200, "Data": {}})
        else:
            self._json({"ErrorCode": 200, "Data": {}})


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        _MockHandler.reset()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.original_delay = attendance_api.RETRY_BASE_DELAY
        attendance_api.RETRY_BASE_DELAY = 0.01
        self.addCleanup(setattr, attendance_api, "RETRY_BASE_DELAY", self.original_delay)

    def _worker(self):
        worker = ApiWorker()
        opener, jar = ApiWorker._opener(http.cookiejar.CookieJar())
        worker._sessions["test-token"] = {
            "opener": opener,
            "jar": jar,
            "lock": threading.RLock(),
            "username": "tester",
            "last_used": time.time(),
            "base_url": f"http://127.0.0.1:{self.port}",
            "user": {"ID": "user-1", "CampusList": [{"ID": "campus-1"}]},
            "causes": None,
            "causes_at": 0,
            "course_rows": {},
            "course_rows_at": 0,
            "course_rows_date": "",
        }
        return worker

    def test_idempotent_requests_retry_transient_gateway_errors(self):
        worker = self._worker()
        payload = worker._json_request(
            worker._sessions["test-token"], "GET",
            f"http://127.0.0.1:{self.port}/api/flaky")
        self.assertTrue(payload["Data"]["ok"])
        self.assertEqual(_MockHandler.counts["flaky"], 3)

    def test_all_present_is_stable_when_repeated(self):
        worker = self._worker()
        first = worker.complete_all_present("test-token", "course-1", False, "batch-1")
        self.assertTrue(first["ok"])
        self.assertEqual(first["changed"], 2)
        self.assertTrue(first["verified"])
        counts_after_first = dict(_MockHandler.counts)

        second = worker.complete_all_present("test-token", "course-1", False, "batch-2")
        self.assertTrue(second["ok"])
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["changed"], 0)
        self.assertEqual(_MockHandler.counts["set"], counts_after_first["set"])
        self.assertEqual(_MockHandler.counts["dictionary"], counts_after_first["dictionary"])
        self.assertEqual(_MockHandler.counts["query"], counts_after_first["query"])

    def test_ambiguous_submit_failure_recovers_after_reading_back(self):
        _MockHandler.fail_set_after_apply = True
        worker = self._worker()
        result = worker.complete_all_present("test-token", "course-1", False, "batch-3")
        self.assertTrue(result["ok"])
        self.assertTrue(result["recovered"])
        self.assertEqual(_MockHandler.state["student-1"], 1)
        self.assertEqual(_MockHandler.state["student-2"], 1)
        self.assertEqual(_MockHandler.counts["set"], 1, "ambiguous writes must not be retried")

    def test_explicit_rejection_does_not_leave_course_pending(self):
        _MockHandler.reject_set = True
        worker = self._worker()
        with self.assertRaisesRegex(ApiError, "invalid attendance"):
            worker.complete_all_present("test-token", "course-1", False, "rejected")
        self.assertEqual(_MockHandler.counts["set"], 1)
        _MockHandler.reject_set = False
        self.assertTrue(worker.complete_all_present("test-token", "course-1", False, "rejected")["verified"])
        self.assertEqual(_MockHandler.counts["set"], 2)


if __name__ == "__main__":
    unittest.main()
