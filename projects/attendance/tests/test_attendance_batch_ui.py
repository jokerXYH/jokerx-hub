# -*- coding: utf-8 -*-
"""网页端批量考勤进度回归（Playwright mock，不提交真实数据）。"""

import json
import os
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
PORT = 8767
OUT = Path(tempfile.gettempdir()) / "codex-attendance-batch-ui"
OUT.mkdir(parents=True, exist_ok=True)

COURSES = [
    {
        "room": "A101",
        "key": "course-1",
        "classCode": "数学 A 班",
        "courseName": "数学 A 班",
        "time": "09:00 · 90 分钟",
        "teacher": "王老师",
        "signed": 0,
        "total": 3,
        "status": "未点名",
        "done": False,
    },
    {
        "room": "A101",
        "key": "course-2",
        "classCode": "数学 B 班",
        "courseName": "数学 B 班",
        "time": "10:45 · 90 分钟",
        "teacher": "李老师",
        "signed": 0,
        "total": 2,
        "status": "未点名",
        "done": False,
    },
]


def job_payload(done=False, processed=0, keys=None):
    wanted = set(keys) if keys else {course["key"] for course in COURSES}
    selected = [course for course in COURSES if course["key"] in wanted]
    items = []
    for index, course in enumerate(selected):
        if done or index < processed:
            state, message = "done", "已提交"
        elif index == processed:
            state, message = "running", "正在读取名单"
        else:
            state, message = "queued", "等待处理"
        items.append({
            "key": course["key"],
            "label": course["classCode"],
            "total": course["total"],
            "state": state,
            "message": message,
            "changed": course["total"] if state == "done" else 0,
        })
    succeeded = sum(1 for item in items if item["state"] == "done")
    total = len(items)
    return {
        "jobId": "job-1",
        "state": "done" if done else "running",
        "done": done,
        "total": total,
        "processed": total if done else processed,
        "succeeded": succeeded,
        "failed": 0,
        "percent": 100 if done else round(processed * 100 / total),
        "message": f"全部完成，共 {total} 门课程" if done else "正在处理：数学 A 班",
        "items": items,
    }


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=str(ROOT), **kwargs)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    batch_requests = []
    status_calls = []
    batch_job_keys = []

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                channel=os.environ.get("ATTEND_BROWSER_CHANNEL") or "msedge",
            )
            page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def api_route(route):
                nonlocal batch_job_keys
                path = route.request.url.split("?")[0]
                if path.endswith("/batch/status"):
                    status_calls.append(route.request.url)
                    payload = job_payload(done=len(status_calls) >= 2, keys=batch_job_keys)
                elif path.endswith("/batch"):
                    batch_requests.append(route.request.post_data_json)
                    batch_job_keys = route.request.post_data_json.get("keys") or []
                    payload = job_payload(keys=batch_job_keys)
                elif path.endswith("/status"):
                    payload = {"loggedIn": True, "username": "测试账号"}
                elif path.endswith("/courses"):
                    payload = {"courses": COURSES}
                else:
                    payload = {}
                route.fulfill(
                    status=202 if path.endswith("/batch") else 200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False),
                )

            page.route("**/api/**", api_route)
            page.goto(f"http://127.0.0.1:{PORT}/", wait_until="networkidle")
            page.wait_for_selector("#workArea:not([hidden])")
            page.wait_for_selector("#courseList [data-course-card]")

            expect("请选择课程" in page.text_content("#batchPresentBtn"), "未选择时批量按钮应提示选择")
            expect(page.locator("#batchPresentBtn").is_disabled(), "未选择时批量按钮应禁用")
            expect(page.text_content("#selectedCount") == "已选 0 门", "初始选中数不正确")

            page.click("#selectAllCourses")
            expect(page.locator("[data-action='select-course']:checked").count() == 2,
                   "全选未选中全部待点名课程")
            expect(page.text_content("#selectedCount") == "已选 2 门", "全选后计数不正确")

            page.locator("[data-course-index='1'] [data-action='select-course']").click()
            expect(page.locator("[data-action='select-course']:checked").count() == 1,
                   "取消单门选择未生效")
            expect(page.text_content("#selectedCount") == "已选 1 门", "部分选中计数不正确")
            expect("已选 1 门" in page.text_content("#batchPresentBtn"), "批量按钮未显示已选数量")

            page.click("#batchPresentBtn")
            expect(page.is_visible("#confirmDialog"), "批量确认框未打开")
            page.click("#confirmSubmitBtn")
            page.wait_for_selector("#progressDialog:not([hidden])")
            page.wait_for_function(
                "() => !document.getElementById('progressDoneBtn').disabled",
                timeout=10_000,
            )
            expect(batch_requests and batch_requests[0]["keys"] == ["course-1"],
                   "批量请求未只包含选中课程")
            expect("1/1 门" in page.text_content("#progressCount"), "完成进度不正确")
            expect(page.text_content("#progressPercent") == "100%", "完成百分比不正确")
            expect(page.locator(".progress-item--done").count() == 1, "课程完成状态未显示")
            page.wait_for_function(
                "() => { const t = document.getElementById('toast');"
                " return t && !t.hidden && t.textContent.includes('已完成 1 门课程'); }",
                timeout=10_000,
            )

            page.screenshot(path=str(OUT / "desktop.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(100)
            expect(
                page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"),
                "移动端出现横向溢出",
            )
            page.screenshot(path=str(OUT / "mobile.png"), full_page=True)
            page.click("#progressDoneBtn")
            expect(page.is_hidden("#progressDialog"), "完成后进度框未关闭")
            expect(not errors, "页面脚本错误：" + "; ".join(errors))
            browser.close()
    finally:
        server.shutdown()
        server.server_close()

    print("PASS: attendance batch progress UI")
    print(f"screenshots={OUT}")


if __name__ == "__main__":
    main()
