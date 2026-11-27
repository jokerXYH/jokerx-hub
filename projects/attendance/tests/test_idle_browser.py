# -*- coding: utf-8 -*-
"""
一键考勤 · Chromium 空闲回收回归测试（本地真实走一遍登录→注销→回收→再登录）
============================================================
背景：headless Chromium 空闲常驻会占数百 MB 内存，1.6GB 小服务器上必须
      用完即回收。本测试验证 attendance.py 的懒启动 / 空闲关闭策略：
        1. 登录（触发浏览器启动）→ 存在 headless 浏览器进程
        2. 注销 → 空闲巡检在 30 秒内回收浏览器 → 进程归零
        3. 再次登录 → 懒启动成功（功能不受影响）

用法（projects/attendance 目录下，需本机 config.json 含账号）：
    $env:ATTEND_BROWSER_CHANNEL="msedge"; python tests/test_idle_browser.py

注意：全程只调用 /api/status、/api/login、/api/logout（只读 / 会话管理），
      不读名单、不提交任何考勤数据。
============================================================
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("IDLE_TEST_PORT", "8990"))
BASE = f"http://127.0.0.1:{PORT}"
IDLE_WAIT_SECONDS = 40     # 覆盖「任务结束后立即回收 + 30 秒空闲巡检」两条路径


def call(method, path, token=None, body=None, timeout=240):
    """请求本地服务；返回 (status_code, data)。"""
    request = urllib.request.Request(BASE + path, method=method)
    if token:
        request.add_header("X-Session-Token", token)
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, data=payload, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


def headless_browser_count():
    """当前系统里 headless Chromium / Edge 进程数（Windows 用 CIM，Linux 用 pgrep）。"""
    if os.name == "nt":
        command = [
            "powershell", "-NoProfile", "-Command",
            "(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            "Where-Object { $_.CommandLine -match '--headless' }).Count",
        ]
    else:
        command = ["bash", "-lc",
                   "pgrep -fc 'chrome-headless|chrome.*--headless' || true"]
    result = subprocess.run(command, capture_output=True, text=True)
    try:
        return int((result.stdout or "0").strip() or 0)
    except ValueError:
        return -1


def main():
    env = dict(os.environ)
    env.update({
        "ATTEND_PORT": str(PORT),
        "ATTEND_NO_BROWSER": "1",
        "ATTEND_BROWSER_CHANNEL": os.environ.get("ATTEND_BROWSER_CHANNEL", "msedge"),
        "PYTHONIOENCODING": "utf-8",
    })
    process = subprocess.Popen(
        [sys.executable, "server.py"], cwd=str(PROJECT_DIR), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # 等服务就绪
        ready = False
        for _ in range(60):
            try:
                status, _ = call("GET", "/api/status", token="probe-token-123")
                if status == 200:
                    ready = True
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        assert ready, "本地服务未在 30 秒内就绪"

        token = "idle-test-" + uuid.uuid4().hex[:12]
        status, data = call("POST", "/api/login", token=token, body={"mode": "saved"})
        assert status == 200 and data.get("username"), f"登录失败：{status} {data}"
        time.sleep(3)
        after_login = headless_browser_count()
        assert after_login > 0, f"登录后应有 headless 浏览器进程，实际 {after_login}"

        status, _ = call("POST", "/api/logout", token=token)
        assert status == 200, f"注销失败：{status}"
        time.sleep(IDLE_WAIT_SECONDS)
        after_idle = headless_browser_count()
        assert after_idle == 0, f"注销 + 空闲巡检后浏览器应被回收，实际 {after_idle}"

        token2 = "idle-test2-" + uuid.uuid4().hex[:12]
        status, data2 = call("POST", "/api/login", token=token2, body={"mode": "saved"})
        assert status == 200 and data2.get("username"), f"二次登录（懒启动）失败：{status} {data2}"
        call("POST", "/api/logout", token=token2)

        print(f"OK：登录后 {after_login} 个浏览器进程 → 注销 + {IDLE_WAIT_SECONDS}s 后 0 个"
              f" → 再登录懒启动成功")
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except Exception:  # noqa: BLE001
            process.kill()


if __name__ == "__main__":
    main()
