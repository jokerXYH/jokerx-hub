# -*- coding: utf-8 -*-
"""
一键考勤 · 解析函数单元测试（无依赖，直接 python 运行）
============================================================
覆盖 2026-10-17 校管家改版前后的点名状态文案，防止解析回退：
  旧版：「未点名 · 0/1人」          间隔号分隔
  新版：「已点名：13/13 人」        冒号分隔
        「超时-未点名：0/0 人」     冒号分隔 + 超时前缀

运行（projects/attendance 目录下）：
    python tests/test_parsers.py
============================================================
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from attendance import BrowserWorker  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got={got!r} want={want!r}")


def main():
    parse = BrowserWorker._parse_attendance
    status_of = BrowserWorker._parse_status
    attended = BrowserWorker._is_attended
    teacher_of = BrowserWorker._parse_teacher

    # ---------- _parse_attendance（两种文案共用 数字/数字） ----------
    check("旧版未点名 0/1", parse("未点名 · 0/1人"), (0, 1))
    check("新版已点名 13/13", parse("已点名：13/13 人"), (13, 13))
    check("新版超时 0/0", parse("超时-未点名：0/0 人"), (0, 0))
    check("空文本", parse(""), (0, 0))
    check("无数字", parse("已点名"), (0, 0))

    # ---------- _parse_status（间隔号 / 冒号都要断开） ----------
    check("旧版状态头", status_of("未点名 · 0/1人"), "未点名")
    check("新版已点名头", status_of("已点名：13/13 人"), "已点名")
    check("新版超时头", status_of("超时-未点名：0/0 人"), "超时-未点名")
    check("英文冒号也断", status_of("已点名: 3/3 人"), "已点名")

    # ---------- _is_attended（是否已点名的判定） ----------
    check("新版已点名=完成", attended("已点名", 13, 13), True)
    check("旧版未点名=待办", attended("未点名", 0, 1), False)
    check("新版超时=待办", attended("超时-未点名", 0, 0), False)
    check("待办文案=待办", attended("待点名", 0, 9), False)
    check("文案缺失+满员=完成", attended("", 9, 9), True)
    check("文案缺失+缺勤=待办", attended("", 8, 9), False)
    check("已点名但有缺勤=完成", attended("已点名", 8, 9), True)   # 关键回归：缺勤不误判为待点名

    # ---------- _parse_teacher ----------
    check("教师抽取", teacher_of("任课老师：数形许 助教：- 班主任：-"), "数形许")
    check("教师英文冒号", teacher_of("任课老师: 数形许 助教：-"), "数形许")
    check("无教师", teacher_of(""), "")

    # ---------- _build_course（新表格行 → 课程结构） ----------
    course = BrowserWorker._build_course(
        "虚拟教室",
        {"time": "07:50", "code": "2026027MAA12α1", "duration": "120分钟",
         "teachers": "任课老师：数形许 助教：- 班主任：-",
         "attendance": "超时-未点名：0/0 人"})
    check("课程key格式", course["key"], "虚拟教室\u241f2026027MAA12α1\u241f07:50")
    check("课程时间合并", course["time"], "07:50 · 120分钟")
    check("课程教师", course["teacher"], "数形许")
    check("课程人数", (course["signed"], course["total"]), (0, 0))
    check("课程未完成", course["done"], False)

    course2 = BrowserWorker._build_course(
        "老师通知",
        {"time": "07:50", "code": "2026027MAA12β2", "duration": "120分钟",
         "teachers": "任课老师：数形许 助教：- 班主任：-",
         "attendance": "已点名：13/13 人"})
    check("已点名课程完成", course2["done"], True)
    check("已点名课程人数", (course2["signed"], course2["total"]), (13, 13))

    if FAILURES:
        print("FAILED:")
        for item in FAILURES:
            print("  -", item)
        sys.exit(1)
    print("OK：解析函数全部用例通过")


if __name__ == "__main__":
    main()
