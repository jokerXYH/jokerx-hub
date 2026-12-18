# -*- coding: utf-8 -*-
"""提交参数策略：拒绝名单中不存在的学号；提交请求必须是校管家要求的表单格式。"""

import http.cookiejar
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import parse as urlparse
from urllib import request as urlrequest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from attendance import BrowserWorker  # noqa: E402
from attendance_api import ApiConflict, ApiError, ApiWorker, EMPTY_GUID  # noqa: E402


class _MockXiaogjHandler(BaseHTTPRequestHandler):
    """模拟校管家接口：GetAttendance / Dictionary / SetAttendance。"""

    requests = []

    def log_message(self, *args):
        pass

    def _send_json(self, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/Course/GetAttendance"):
            self._send_json({
                "ErrorCode": 200,
                "Data": {
                    # 真实 GetAttendance 的 Data 不含 ID / StartTime / EndTime。
                    "updateTime": "2026-11-01T09:55:00",
                    "describe": "",
                    "content": "",
                    "shiftAmount": "",
                    "shiftScheduleList": [],
                    "Teacher": [
                        {
                            "ID": "teacher-1",
                            "Role": 1,
                            "TeacherCommissionIDs": "role-1",
                        }
                    ],
                    "students": [
                        {
                            "ID": "student-1",
                            "Name": "张三",
                            "IsAttend": 0,
                            "IsCost": 0,
                            "AbsentCauseID": "",
                            "AbsentCauseName": "",
                            "Photo": "display-only",
                            "IsDayFeeCost": 0,
                            "StudentStatus": 0,
                        },
                        {
                            "ID": "student-2",
                            "Name": "李四",
                            "IsAttend": 0,
                            "IsCost": 0,
                            "AbsentCauseID": "",
                            "AbsentCauseName": "",
                            "Photo": "display-only",
                            "IsDayFeeCost": 0,
                            "StudentStatus": 0,
                        },
                    ],
                },
            })
        elif self.path.startswith("/api/Dictionary/Get"):
            self._send_json({
                "ErrorCode": 200,
                "Data": [{"ID": "cause-1", "Value": "01-事假", "Status": 1}],
            })
        else:
            self._send_json({"ErrorCode": 200, "Data": {}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        _MockXiaogjHandler.requests.append(
            (self.path, self.headers.get("Content-Type") or "", raw)
        )
        if self.path.startswith("/api/Course/Query"):
            self._send_json({
                "ErrorCode": 200,
                "TotalCount": 1,
                "Data": [{
                    "ID": "course-1",
                    "Finished": 0,
                    "StartTime": "2026-11-01T10:20:00",
                    "EndTime": "2026-11-01T11:50:00",
                    "UpdateTime": "2026-11-01T09:00:00",
                }],
            })
        else:
            self._send_json({"ErrorCode": 200, "Data": {}})


class SubmitRequestFormatTest(unittest.TestCase):
    """回归：SetAttendance 必须把 JSON 放进表单字段 data。

    校管家前端是 $.ajax({data: {data: JSON.stringify(payload)}})，
    即 application/x-www-form-urlencoded；改成裸 JSON 会被服务端 400。
    """

    def setUp(self):
        _MockXiaogjHandler.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockXiaogjHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _worker(self):
        port = self.server.server_address[1]
        worker = ApiWorker()
        opener, jar = ApiWorker._opener(http.cookiejar.CookieJar())
        worker._sessions["test-token"] = {
            "opener": opener,
            "jar": jar,
            "lock": threading.RLock(),
            "username": "tester",
            "last_used": time.time(),
            "base_url": f"http://127.0.0.1:{port}",
            "user": {"ID": "user-1", "CampusList": [{"ID": "campus-1"}]},
        }
        return worker

    def test_submit_uses_form_field_data(self):
        worker = self._worker()
        result = worker.submit_attendance(
            "test-token", "course-1", ["student-1"], False, {},
        )
        self.assertTrue(result["ok"])

        posts = [
            item for item in _MockXiaogjHandler.requests
            if item[0].startswith("/api/Course/SetAttendance")
        ]
        self.assertEqual(len(posts), 1, "应提交一次 SetAttendance")
        path, content_type, raw = posts[0]
        self.assertIn("application/x-www-form-urlencoded", content_type)
        form = urlparse.parse_qs(raw)
        self.assertIn("data", form, "提交内容必须是表单字段 data")
        payload = json.loads(form["data"][0])
        self.assertEqual(payload["CourseID"], "course-1")
        self.assertEqual(payload["ShiftScheduleID"], EMPTY_GUID)
        self.assertEqual(payload["shiftAmount"], 0)
        self.assertTrue(payload["LastClasstime"].startswith("2026-11-0110:20-11:50"))
        self.assertEqual(payload["Action"], 1)
        self.assertEqual(len(payload["Students"]), 2)
        students = {item["ID"]: item for item in payload["Students"]}
        self.assertEqual(students["student-1"]["IsAttend"], 1)
        self.assertEqual(students["student-2"]["IsAttend"], 0)
        self.assertNotIn("Photo", students["student-1"])


class _FakeApiWorker(ApiWorker):
    """复用 ApiWorker 的幂等/无变化逻辑，但不连接网络。"""

    def __init__(self, attend_state=(0, 0), finished=0, finish_in_roster=True):
        super().__init__()
        self._attend_state = list(attend_state)
        self.finished = finished
        self.finish_in_roster = finish_in_roster
        self.set_calls = 0
        self._submitted_students = None

    def _session(self, token):
        return {"username": "tester", "base_url": "http://test"}

    def _attendance(self, session, key):
        students = []
        for index, attended in enumerate(self._attend_state, start=1):
            students.append({
                "ID": f"student-{index}",
                "Name": f"学员{index}",
                "IsAttend": attended,
                "IsCost": attended,
                "AbsentCauseID": "",
                "AbsentCauseName": "",
                "IsDayFeeCost": 0,
                "StudentStatus": 0,
            })
        return {
            **({"Finished": self.finished} if self.finish_in_roster else {}),
            "students": self._submitted_students if self._submitted_students is not None else students,
            "updateTime": "2026-11-01T09:55:00",
            "content": "",
            "describe": "",
            "shiftAmount": "0",
            "Teacher": [
                {"ID": "teacher-1", "Role": 1, "TeacherCommissionIDs": "role-1"}
            ],
        }

    def _find_course_row(self, session, key, refresh=False):
        return {"Finished": self.finished if refresh else 0}

    def _absent_causes(self, session):
        return [{"ID": "cause-1", "Value": "事假", "Status": 1}]

    def _json_request(self, session, method, url, data=None, headers=None, retries=None):
        self.set_calls += 1
        if data:
            form = urlparse.parse_qs(data.decode("utf-8"))
            payload = json.loads(form["data"][0])
            self._submitted_students = payload["Students"]
            self.finished = 1
            for student in payload.get("Students") or []:
                parts = str(student.get("ID") or "").rsplit("-", 1)
                if len(parts) == 2 and parts[1].isdigit():
                    index = int(parts[1]) - 1
                    if 0 <= index < len(self._attend_state):
                        self._attend_state[index] = int(student.get("IsAttend") or 0)
        return {"ErrorCode": 200}


class SubmitDeterminismTest(unittest.TestCase):
    """重复执行、幂等、无变化和已点名边界。"""

    def test_noop_does_not_call_set_attendance(self):
        worker = _FakeApiWorker(attend_state=(1, 1), finished=1)
        result = worker.submit_attendance(
            "t", "course-1", ["student-1", "student-2"], False, {},
            request_id="noop-1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["changed"], 0)
        self.assertTrue(result["unchanged"])
        self.assertEqual(worker.set_calls, 0)

    def test_same_request_id_returns_cached_result(self):
        worker = _FakeApiWorker(attend_state=(0, 0))
        first = worker.submit_attendance(
            "t", "course-1", ["student-1"], False, {}, request_id="idem-1")
        second = worker.submit_attendance(
            "t", "course-1", ["student-1"], False, {}, request_id="idem-1")
        self.assertEqual(first["changed"], 1)
        self.assertEqual(second["changed"], 1)
        self.assertTrue(second["cached"])
        self.assertEqual(worker.set_calls, 1)

    def test_same_request_id_with_different_payload_conflicts(self):
        worker = _FakeApiWorker(attend_state=(0, 0))
        worker.submit_attendance(
            "t", "course-1", ["student-1"], False, {}, request_id="idem-2")
        with self.assertRaises(ApiConflict):
            worker.submit_attendance(
                "t", "course-1", ["student-2"], False, {}, request_id="idem-2")

    def test_unknown_present_id_rejected_before_set(self):
        worker = _FakeApiWorker(attend_state=(0, 0))
        with self.assertRaisesRegex(ApiError, "名单中不存在学号"):
            worker.submit_attendance(
                "t", "course-1", ["student-999"], False, {})
        self.assertEqual(worker.set_calls, 0)

    def test_finished_but_unchanged_returns_success(self):
        worker = _FakeApiWorker(attend_state=(1, 1), finished=1)
        result = worker.submit_attendance(
            "t", "course-1", ["student-1", "student-2"], False, {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["changed"], 0)
        self.assertEqual(worker.set_calls, 0)

    def test_finished_with_changes_is_rejected(self):
        worker = _FakeApiWorker(attend_state=(0, 0), finished=1, finish_in_roster=False)
        with self.assertRaisesRegex(ApiError, "已经考勤"):
            worker.submit_attendance(
                "t", "course-1", ["student-1"], False, {})
        self.assertEqual(worker.set_calls, 0)

    def test_duplicate_present_ids_are_normalized(self):
        worker = _FakeApiWorker(attend_state=(0, 0))
        result = worker.submit_attendance(
            "t", "course-1", ["student-1", "student-1"], False, {})
        self.assertEqual(result["changed"], 1)
        self.assertEqual(worker.set_calls, 1)

    def test_stale_expected_update_time_conflicts(self):
        worker = _FakeApiWorker(attend_state=(0, 0))
        with self.assertRaises(ApiConflict):
            worker.submit_attendance(
                "t", "course-1", ["student-1"], False, {},
                expected_update_time="2026-11-01T09:00:00")
        self.assertEqual(worker.set_calls, 0)

    def test_matching_expected_update_time_succeeds(self):
        worker = _FakeApiWorker(attend_state=(0, 0), finish_in_roster=False)
        result = worker.submit_attendance(
            "t", "course-1", ["student-1"], False, {},
            expected_update_time="2026-11-01T09:55:00")
        self.assertEqual(result["changed"], 1)
        self.assertTrue(result["verified"])
        self.assertEqual(worker.set_calls, 1)

    def test_noop_ignores_stale_update_time(self):
        worker = _FakeApiWorker(attend_state=(1, 1), finished=1)
        result = worker.submit_attendance(
            "t", "course-1", ["student-1", "student-2"], False, {},
            expected_update_time="2026-11-01T09:00:00")
        self.assertTrue(result["unchanged"])
        self.assertEqual(worker.set_calls, 0)

    def test_repeated_runs_with_new_request_ids_are_stable(self):
        worker = _FakeApiWorker(attend_state=(0, 0))
        first = worker.submit_attendance(
            "t", "course-1", ["student-1"], False, {}, request_id="run-1")
        repeats = [
            worker.submit_attendance(
                "t", "course-1", ["student-1"], False, {}, request_id=f"run-{index}")
            for index in range(2, 11)
        ]
        self.assertEqual(first["changed"], 1)
        self.assertTrue(all(item["changed"] == 0 for item in repeats))
        self.assertTrue(all(item["unchanged"] for item in repeats))
        self.assertEqual(worker.set_calls, 1)


def main():
    students = [{"id": "001"}, {"id": "002"}]
    unknown = BrowserWorker._unknown_present_ids
    assert unknown(students, ["001", "002"]) == []
    assert unknown(students, ["001", "999"]) == ["999"]
    assert unknown(students, []) == []
    assert unknown([], ["001"]) == ["001"]
    print("OK：提交学号必须属于当前名单")


if __name__ == "__main__":
    main()
    unittest.main()
