# -*- coding: utf-8 -*-
"""
一键考勤 · 排课日期分组单元测试（无浏览器依赖）
================================================
覆盖待办 App 使用的 /api/schedule 数据整形逻辑。

运行（projects/attendance 目录下）：
    python tests/test_schedule.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from attendance import BrowserWorker  # noqa: E402

FAILURES = []
TEACHER = "F98194CB-026C-445B-A736-727811F9A0B3"


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got={got!r} want={want!r}")


def row(day, start, end, class_name, teacher_ids=TEACHER, room="线上教室"):
    return {
        "StartTime": f"{day}T{start}:00",
        "EndTime": f"{day}T{end}:00",
        "ClassName": class_name,
        "ClassroomName": room,
        "TeacherIDs": teacher_ids,
    }


def main():
    group = BrowserWorker._group_schedule_rows

    # 只保留当前老师的课
    days = group([
        row("2026-10-24", "07:50", "09:50", "Aβ1"),
        row("2026-10-24", "07:50", "09:50", "Aβ2", teacher_ids="other-teacher"),
        row("2026-10-24", "13:20", "15:20", "Aβ3", teacher_ids=f"x,{TEACHER},y"),
    ], TEACHER)
    check("只保留本人课程", days["2026-10-24"]["count"], 2)
    check("同时间段合并", len(days["2026-10-24"]["groups"]), 2)
    check("时间段排序", days["2026-10-24"]["groups"][0]["start"], "07:50")
    check("班级名保留", days["2026-10-24"]["groups"][0]["classes"][0]["name"], "Aβ1")

    # 多天排序
    days = group([
        row("2026-10-25", "10:20", "12:20", "Bβ1"),
        row("2026-10-24", "07:50", "09:50", "Aβ1"),
    ], TEACHER)
    check("日期排序", list(days), ["2026-10-24", "2026-10-25"])

    # 空 / 畸形数据
    check("空数据", group([], TEACHER), {})
    check("缺时间", group([{"ClassName": "x", "TeacherIDs": TEACHER}], TEACHER), {})
    check("老师ID大小写", group([
        row("2026-10-24", "07:50", "09:50", "Aβ1", teacher_ids=TEACHER.lower()),
    ], TEACHER)["2026-10-24"]["count"], 1)

    # count 由班级条目自动累计
    days = group([
        row("2026-10-24", "07:50", "09:50", "Aβ1"),
        row("2026-10-24", "07:50", "09:50", "Aβ2"),
        row("2026-10-24", "07:50", "09:50", "Aβ3"),
    ], TEACHER)
    check("count 累计", days["2026-10-24"]["count"], 3)
    check("同组班级数", len(days["2026-10-24"]["groups"][0]["classes"]), 3)

    if FAILURES:
        print("FAILED")
        for item in FAILURES:
            print(" -", item)
        return 1
    print("OK  排课日期分组 9 项断言全绿")
    return 0


if __name__ == "__main__":
    sys.exit(main())
