# -*- coding: utf-8 -*-
"""登录策略回归：手动登录不得复用已保存登录态。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from attendance import BrowserWorker  # noqa: E402


def make_worker(restore_result=False):
    worker = object.__new__(BrowserWorker)
    worker.restore_calls = []
    worker.drop_calls = []

    def drop(token):
        worker.drop_calls.append(token)

    def restore(token, username):
        worker.restore_calls.append((token, username))
        return restore_result

    def no_browser():
        raise RuntimeError("form-login-path")

    worker._drop_in_thread = drop
    worker._try_restore_in_thread = restore
    worker._ensure_browser_in_thread = no_browser
    return worker


def main():
    # 手动登录（默认 allow_restore=False）必须直接进入表单登录，不调用恢复。
    worker = make_worker(restore_result=True)
    try:
        worker._login_in_thread("token", "teacher", "wrong-password")
    except RuntimeError as error:
        assert str(error) == "form-login-path", error
    else:
        raise AssertionError("手动登录不应成功恢复旧会话")
    assert worker.restore_calls == [], worker.restore_calls
    assert worker.drop_calls == ["token"], worker.drop_calls

    # 一键登录（allow_restore=True）仍允许先走恢复。
    worker = make_worker(restore_result=True)
    worker._login_in_thread("token", "teacher", "saved-password", allow_restore=True)
    assert worker.restore_calls == [("token", "teacher")], worker.restore_calls

    print("OK：手动登录不复用旧登录态；一键登录仍可恢复")


if __name__ == "__main__":
    main()
