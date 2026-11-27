# -*- coding: utf-8 -*-
"""纯接口考勤客户端回归：不启动浏览器、不连接真实校管家。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from attendance_api import (  # noqa: E402
    ApiError,
    build_course_list,
    build_submit_payload,
    clean_student_for_submit,
)


TEACHER = "F98194CB-026C-445B-A736-727811F9A0B3"


class ApiCourseTests(unittest.TestCase):
    def test_course_list_uses_query_counts_and_finished_state(self):
        rows = [
            {
                "ID": "course-1",
                "StartTime": "2026-10-31T10:00:00",
                "EndTime": "2026-10-31T11:30:00",
                "ClassName": "A班",
                "ShiftName": "数学",
                "ClassroomName": "101",
                "TeacherNames": "许老师",
                "TeacherIDs": TEACHER,
                "StudentCount": "5",
                "AttendanceCount": "4",
                "Finished": 1,
            },
            {
                "ID": "course-2",
                "StartTime": "2026-10-31T13:00:00",
                "EndTime": "2026-10-31T14:00:00",
                "ClassName": "B班",
                "ShiftName": "英语",
                "ClassroomName": "102",
                "TeacherNames": "其他老师",
                "TeacherIDs": "other",
                "StudentCount": "3",
                "AttendanceCount": "0",
                "Finished": 0,
            },
        ]

        courses = build_course_list(rows, TEACHER)

        self.assertEqual(len(courses), 1)
        self.assertEqual(courses[0]["key"], "course-1")
        self.assertEqual(courses[0]["room"], "101")
        self.assertEqual(courses[0]["courseName"], "数学")
        self.assertEqual(courses[0]["time"], "10:00-11:30")
        self.assertEqual(courses[0]["signed"], 4)
        self.assertEqual(courses[0]["total"], 5)
        self.assertEqual(courses[0]["status"], "已点名")
        self.assertTrue(courses[0]["done"])


class ApiSubmitTests(unittest.TestCase):
    def fixture(self):
        return {
            "ID": "course-1",
            "StartTime": "2026-10-31T10:00:00",
            "EndTime": "2026-10-31T11:30:00",
            "Finished": 0,
            "updateTime": "2026-10-31T09:55:00",
            "shiftAmount": "2",
            "shiftScheduleList": [],
            "content": "",
            "describe": "",
            "Teacher": [
                {
                    "ID": "teacher-1",
                    "Name": "许老师",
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
                    "RemainAmount": 10,
                },
                {
                    "ID": "student-2",
                    "Name": "李四",
                    "IsAttend": 0,
                    "IsCost": 0,
                    "AbsentCauseID": "",
                    "AbsentCauseName": "",
                    "Photo": "display-only",
                    "RemainAmount": 10,
                },
            ],
        }

    def test_present_students_are_attended_and_billed(self):
        payload = build_submit_payload(
            self.fixture(),
            ["student-1"],
            notify_parents=False,
        )

        students = {item["ID"]: item for item in payload["Students"]}
        self.assertEqual(students["student-1"]["IsAttend"], 1)
        self.assertEqual(students["student-1"]["IsCost"], 1)
        self.assertEqual(students["student-1"]["AbsentCauseID"], "")
        self.assertEqual(students["student-2"]["IsAttend"], 0)
        self.assertEqual(students["student-2"]["IsCost"], 0)
        self.assertEqual(payload["Action"], 1)
        self.assertEqual(payload["Weixin"], 0)
        self.assertEqual(payload["CourseID"], "course-1")
        self.assertEqual(payload["TeacherID"], "teacher-1")
        self.assertEqual(payload["TeacherCommissionIDs"], "role-1")

    def test_submit_payload_drops_display_only_fields(self):
        student = clean_student_for_submit(
            {
                "ID": "student-1",
                "Name": "张三",
                "Photo": "display-only",
                "RemainAmount": 10,
                "IsAttend": 1,
            }
        )

        self.assertEqual(student["ID"], "student-1")
        self.assertNotIn("Photo", student)
        self.assertNotIn("RemainAmount", student)

    def test_present_student_without_billing_permission_stays_unbilled(self):
        course = self.fixture()
        course["students"][0]["canCost"] = False

        payload = build_submit_payload(
            course,
            ["student-1"],
            notify_parents=False,
        )

        students = {item["ID"]: item for item in payload["Students"]}
        self.assertEqual(students["student-1"]["IsAttend"], 1)
        self.assertEqual(students["student-1"]["IsCost"], 0)

    def test_absent_students_are_not_billed(self):
        payload = build_submit_payload(
            self.fixture(),
            [],
            notify_parents=False,
            absence_reasons={"student-1": "事假"},
            absence_causes=[{"ID": "cause-1", "Value": "01-事假"}],
        )

        students = {item["ID"]: item for item in payload["Students"]}
        self.assertEqual(students["student-1"]["IsAttend"], 0)
        self.assertEqual(students["student-1"]["IsCost"], 0)
        self.assertEqual(students["student-1"]["AbsentCauseName"], "01-事假")

    def test_unknown_student_is_rejected_before_submit(self):
        with self.assertRaisesRegex(ApiError, "名单中不存在学号"):
            build_submit_payload(
                self.fixture(),
                ["student-999"],
                notify_parents=False,
            )


if __name__ == "__main__":
    unittest.main()
