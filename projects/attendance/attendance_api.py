# -*- coding: utf-8 -*-
"""校管家纯接口考勤客户端（不依赖 Playwright）。"""

import argparse
import hashlib
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest


LOGIN_URL = "https://tms22.xiaogj.com/login.aspx"
LOGIN_API = "https://tms22.xiaogj.com/api/login/LoginGate"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
EMPTY_GUID = "00000000-0000-0000-0000-000000000000"
ABSENCE_REASONS = ("事假", "病假", "旷课")
DATA_DIR = Path(__file__).resolve().parent / "data"
STATE_FILE = DATA_DIR / "api_session.json"

# 读请求可有限退避重试；考勤写入只尝试一次，结果不明确时只回读。
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_RETRIES = 2
RETRY_BASE_DELAY = 0.4
CAUSE_CACHE_TTL_SECONDS = 10 * 60
COURSE_CACHE_TTL_SECONDS = 90

DISPLAY_ONLY_FIELDS = {
    "canCost", "remainAmount", "MachineChecked", "canAttend", "highlight",
    "FreezeCount", "OutAmount", "RemainAmount", "AbsentCauseCount",
    "CanUseShiftRelation", "HasShiftRelationRemain", "hasShiftRelationRemain",
    "IsShiftRelation", "DefaultAttend", "FaceCreateTime", "IsSign",
    "DelayLimit", "DelayLimitList", "CustomerStudentID", "EndDate", "Unit",
    "IsDynamicConsume", "FeeCusTypesName", "IsTwins", "IsConfirmed", "SMSTel",
    "StudentStatus", "StudentType", "IsSource", "AwawType", "CreateTime",
    "Photo", "StudentPhoto", "CostDisabledByArrears", "AvailableReceipts",
}


class ApiError(Exception):
    """接口业务异常。"""


class ApiRejected(ApiError):
    """上游明确拒绝请求（不含超时/限流/网关等结果不明确的错误）。"""


class ApiLoginFailed(ApiError):
    """账号或密码错误。"""


class ApiSessionExpired(ApiError):
    """登录状态失效。"""


class ApiConflict(ApiError):
    """请求冲突：同一幂等标识被用于不同内容，或状态已变化。"""


SUBMISSION_CACHE_TTL_SECONDS = 10 * 60
SUBMISSION_CACHE_MAX = 200


def _as_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _brief(value, limit=180):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def build_course_list(rows, teacher_id):
    """把 Course/Query 原始行转换成前端课程结构。"""
    teacher_key = str(teacher_id or "").strip().lower()
    courses = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if teacher_key and teacher_key not in str(row.get("TeacherIDs") or "").lower():
            continue
        course_id = str(row.get("ID") or "").strip()
        if not course_id:
            continue
        start = str(row.get("StartTime") or "")
        end = str(row.get("EndTime") or "")
        start_hm = start[11:16] if len(start) >= 16 else ""
        end_hm = end[11:16] if len(end) >= 16 else ""
        signed = _as_int(row.get("AttendanceCount"))
        total = _as_int(row.get("StudentCount"))
        finished = _as_int(row.get("Finished")) == 1
        done = finished or (total > 0 and signed >= total)
        courses.append({
            "room": str(row.get("ClassroomName") or "未设置教室"),
            "key": course_id,
            "classCode": str(row.get("ClassName") or ""),
            "courseName": str(row.get("ShiftName") or row.get("ClassName") or ""),
            "time": "-".join(part for part in (start_hm, end_hm) if part),
            "teacher": str(row.get("TeacherNames") or ""),
            "signed": signed,
            "total": total,
            "status": "已点名" if done else "未点名",
            "done": done,
        })
    return courses


def clean_student_for_submit(student):
    """移除页面展示字段，保留 SetAttendance 所需的学生状态。"""
    return {
        key: value for key, value in (student or {}).items()
        if key not in DISPLAY_ONLY_FIELDS
    }


def _can_charge(student):
    if _as_int(student.get("IsDayFeeCost")) == 1:
        return False
    if str(student.get("AwawType") or "").strip():
        return False
    if "canCost" in student:
        return bool(student.get("canCost"))
    if student.get("CostDisabledByArrears") in (True, 1, "1", "true", "True"):
        return False
    status = student.get("StudentStatus")
    if status not in (None, "", 0, "0", 1, "1"):
        return False
    return True


def _last_class_time(course):
    start = str(course.get("StartTime") or "")
    end = str(course.get("EndTime") or "")
    if len(start) < 16 or len(end) < 16:
        return ""
    try:
        day = datetime.fromisoformat(start).strftime("%a")
    except ValueError:
        day = ""
    return f"{start[:10]}{start[11:16]}-{end[11:16]}[{day}]"


def _reason_name(value):
    """去掉字典值中的序号，只保留事假 / 病假 / 旷课。"""
    return re.sub(r"^\d+\s*[-：:]\s*", "", str(value or "").strip())


def _schedule_info(course):
    """按当前课次（shiftAmount）找到对应的排课节次 ID 与课程内容。

    校管家 classCheck.js 的 setContent() 会在 shiftScheduleList 里按
    ShiftAmount 匹配节次；匹配不到时排课 ID 用空 GUID。
    """
    course = course or {}
    amount = _as_int(course.get("shiftAmount"), 0)
    schedule_id = EMPTY_GUID
    content = ""
    for item in course.get("shiftScheduleList") or []:
        if not isinstance(item, dict):
            continue
        if _as_int(item.get("ShiftAmount"), -1) == amount:
            schedule_id = str(item.get("ID") or EMPTY_GUID)
            content = str(item.get("Content") or "")
    return schedule_id, content


def build_submit_payload(
        course, present_ids, notify_parents, absence_reasons=None, absence_causes=None):
    """构造与校管家 classCheckForm.js 一致的提交结构。"""
    course = course or {}
    students = [clean_student_for_submit(item) for item in (course.get("students") or [])]
    wanted = {str(item) for item in (present_ids or [])}
    known = {str(item.get("ID") or "") for item in students}
    unknown = sorted(wanted - known)
    if unknown:
        preview = "、".join(unknown[:3])
        more = f" 等 {len(unknown)} 个" if len(unknown) > 3 else ""
        raise ApiError(f"名单中不存在学号：{preview}{more}，请刷新课程后重试")

    reasons = {
        str(student_id): _reason_name(reason)
        for student_id, reason in (absence_reasons or {}).items()
    }
    unknown_reason_ids = sorted(set(reasons) - known)
    if unknown_reason_ids:
        preview = "、".join(unknown_reason_ids[:3])
        raise ApiError(f"缺勤原因对应了未知学号：{preview}，请刷新课程后重试")
    causes_by_name = {
        _reason_name(item.get("Value") or item.get("Name")): item
        for item in (absence_causes or [])
        if isinstance(item, dict) and _reason_name(item.get("Value") or item.get("Name"))
    }

    for index, student in enumerate(students):
        source = (course.get("students") or [])[index]
        student_id = str(student.get("ID") or "")
        present = student_id in wanted
        student["IsAttend"] = 1 if present else 0
        if present:
            student["AbsentCauseID"] = ""
            student["AbsentCauseName"] = ""
            student["IsCost"] = 1 if _can_charge(source) else 0
        else:
            student["IsCost"] = 0
            reason = reasons.get(student_id, "")
            cause = causes_by_name.get(reason) if reason else None
            if reason and not cause:
                raise ApiError(f"校管家未配置缺勤原因：{reason}")
            student["AbsentCauseID"] = str(cause.get("ID") or "") if cause else EMPTY_GUID
            student["AbsentCauseName"] = (
                str(cause.get("Value") or cause.get("Name") or reason) if cause else ""
            )

    teachers = [item for item in (course.get("Teacher") or []) if isinstance(item, dict)]
    main_teacher = next((item for item in teachers if _as_int(item.get("Role")) == 1), None)
    if main_teacher is None and teachers:
        main_teacher = teachers[0]
    main_teacher = main_teacher or {}

    schedule_id, schedule_content = _schedule_info(course)
    return {
        "Students": students,
        # GetAttendance 不返回课程 ID，调用方需用 Course/Query 的课程 ID 补进 course["ID"]。
        "CourseID": str(course.get("ID") or EMPTY_GUID),
        "Describe": str(course.get("describe") or ""),
        "Content": str(course.get("content") or schedule_content or ""),
        "shiftAmount": _as_int(course.get("shiftAmount"), 0),
        "ShiftScheduleID": schedule_id,
        "UpdateTime": str(course.get("updateTime") or ""),
        "Action": 1,
        "Weixin": 1 if notify_parents else 0,
        "LastClasstime": _last_class_time(course),
        "ComeFrom": 1,
        "Agnet": 0,
        "IsEditTeacher": 0 if main_teacher else 1,
        "TeacherID": str(main_teacher.get("ID") or EMPTY_GUID),
        "TeacherCommissionIDs": str(main_teacher.get("TeacherCommissionIDs") or ""),
    }


def _group_schedule_rows(rows, teacher_id):
    days = {}
    teacher_key = str(teacher_id or "").lower()
    for row in rows or []:
        if teacher_key and teacher_key not in str(row.get("TeacherIDs") or "").lower():
            continue
        start = str(row.get("StartTime") or "")
        end = str(row.get("EndTime") or "")
        if len(start) < 16:
            continue
        day = start[:10]
        start_hm, end_hm = start[11:16], end[11:16]
        entry = days.setdefault(day, {"count": 0, "groups": {}})
        group = entry["groups"].setdefault(
            (start_hm, end_hm),
            {"start": start_hm, "end": end_hm, "classes": []},
        )
        group["classes"].append({
            "name": str(row.get("ClassName") or ""),
            "room": str(row.get("ClassroomName") or ""),
        })
        entry["count"] += 1

    result = {}
    for day in sorted(days):
        entry = days[day]
        result[day] = {
            "count": entry["count"],
            "groups": [entry["groups"][key] for key in sorted(entry["groups"])],
        }
    return result


class ApiWorker:
    """与 BrowserWorker 同接口的纯 HTTP 考勤工作器。"""

    def __init__(self, session_ttl=7 * 24 * 3600, state_file=None):
        self.session_ttl = session_ttl
        self.state_file = Path(state_file) if state_file else STATE_FILE
        self._sessions = {}
        self._submissions = {}
        self._lock = threading.RLock()
        self._submission_lock = threading.RLock()

    def warmup(self):
        return None

    def close(self):
        with self._lock:
            self._sessions.clear()
            self._submissions.clear()

    def has_saved_state(self):
        return self.state_file.exists()

    def username_of(self, token):
        with self._lock:
            session = self._sessions.get(token)
            return str((session or {}).get("username") or "")

    def is_logged_in(self, token):
        return bool(self.username_of(token))

    def drop(self, token):
        with self._lock:
            self._sessions.pop(token, None)

    def _prune(self):
        now = time.time()
        for token, session in list(self._sessions.items()):
            if now - session.get("last_used", now) > self.session_ttl:
                self._sessions.pop(token, None)

    def _session(self, token):
        with self._lock:
            self._prune()
            session = self._sessions.get(token)
        if not session:
            raise ApiSessionExpired("未登录或会话已过期，请重新登录")
        session["last_used"] = time.time()
        return session

    @staticmethod
    def _is_loopback_url(url):
        host = (urlparse.urlsplit(str(url or "")).hostname or "").strip().lower()
        return host in ("127.0.0.1", "localhost", "::1")

    @staticmethod
    def _opener(jar=None, bypass_proxy=False):
        jar = jar or http.cookiejar.CookieJar()
        handlers = [urlrequest.HTTPCookieProcessor(jar)]
        if bypass_proxy:
            handlers.insert(0, urlrequest.ProxyHandler({}))
        return urlrequest.build_opener(*handlers), jar

    @staticmethod
    def _retry_delay(attempt, headers=None):
        """指数退避；网关给出 Retry-After 时优先遵循，但最多等 2 秒。"""
        delay = RETRY_BASE_DELAY * (2 ** attempt)
        if headers:
            raw = headers.get("Retry-After")
            try:
                delay = max(delay, min(float(raw), 2.0))
            except (TypeError, ValueError):
                pass
        return min(delay, 2.0)

    @classmethod
    def _open(
            cls, session, method, url, data=None, headers=None, timeout=30,
            retries=DEFAULT_RETRIES):
        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": session.get("base_url", LOGIN_URL) + "/",
        }
        request_headers.update(headers or {})
        attempts = max(1, int(retries) + 1)
        for attempt in range(attempts):
            request = urlrequest.Request(
                url,
                data=data,
                headers=request_headers,
                method=method,
            )
            try:
                with session["lock"]:
                    opener = session["opener"]
                    if cls._is_loopback_url(url):
                        opener = session.get("_loopback_opener")
                        if opener is None:
                            opener, _ = cls._opener(session.get("jar"), bypass_proxy=True)
                            session["_loopback_opener"] = opener
                    with opener.open(request, timeout=timeout) as response:
                        status = response.status
                        body = response.read()
                if status in RETRYABLE_HTTP_STATUS and attempt < attempts - 1:
                    time.sleep(cls._retry_delay(attempt))
                    continue
                return status, body
            except urlerror.HTTPError as exc:
                try:
                    body = exc.read()
                finally:
                    exc.close()
                if exc.code in (401, 403):
                    raise ApiSessionExpired("登录状态已失效，请重新登录") from exc
                if exc.code in RETRYABLE_HTTP_STATUS and attempt < attempts - 1:
                    time.sleep(cls._retry_delay(attempt, exc.headers))
                    continue
                return exc.code, body
            except (urlerror.URLError, TimeoutError, ConnectionError) as exc:
                if attempt < attempts - 1:
                    time.sleep(cls._retry_delay(attempt))
                    continue
                reason = getattr(exc, "reason", exc)
                raise ApiError(f"网络连接失败：{_brief(reason)}") from exc
        raise ApiError("网络连接失败，请稍后重试")

    @classmethod
    def _json_request(
            cls, session, method, url, data=None, headers=None,
            retries=DEFAULT_RETRIES):
        status, raw = cls._open(
            session, method, url, data=data, headers=headers, retries=retries)
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            if status in (401, 403):
                raise ApiSessionExpired("登录状态已失效，请重新登录")
            if 400 <= status < 500 and status not in (408, 429):
                raise ApiRejected(f"服务拒绝请求（HTTP {status}）")
            raise ApiError(f"服务返回异常（HTTP {status}）")
        if not isinstance(payload, dict):
            raise ApiError(f"服务返回异常（HTTP {status}）")
        code = _as_int(payload.get("ErrorCode"), status)
        if code in (401, 403):
            raise ApiSessionExpired("登录状态已失效，请重新登录")
        if status >= 400 or code != 200:
            error_type = ApiRejected if any(
                400 <= value < 500 and value not in (408, 429)
                for value in (status, code)) else ApiError
            raise error_type(_brief(payload.get("ErrorMsg") or f"接口请求失败（HTTP {status}）"))
        return payload

    def _login_session(self, username, password):
        opener, jar = self._opener()
        session = {
            "opener": opener,
            "jar": jar,
            "lock": threading.RLock(),
            "username": username,
            "last_used": time.time(),
            "base_url": "",
            "causes": None,
            "causes_at": 0,
            "course_rows": {},
            "course_rows_at": 0,
            "course_rows_date": "",
        }
        status, _ = self._open(session, "GET", LOGIN_URL)
        if status >= 400:
            raise ApiError(f"登录页访问失败（HTTP {status}）")
        data = urlparse.urlencode({
            "name": username,
            "pwd": password,
            "jx": "true",
        }).encode("utf-8")
        try:
            payload = self._json_request(
                session,
                "POST",
                LOGIN_API,
                data=data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Referer": LOGIN_URL,
                },
            )
        except (ApiRejected, ApiSessionExpired) as exc:
            raise ApiLoginFailed(str(exc)) from exc

        host_text = str(payload.get("ErrorMsg") or "").strip()
        host = urlparse.urlsplit(
            host_text if "://" in host_text else f"https://{host_text}"
        ).hostname or ""
        host = host.replace("xgjtms", "xiaogj")
        if host != "xiaogj.com" and not host.endswith(".xiaogj.com"):
            raise ApiLoginFailed("登录后未取得有效机构地址")
        base_url = f"https://{host}"
        session["base_url"] = base_url
        gate_query = urlparse.urlencode({
            "name": username,
            "pwd": password,
            "url": f"{host}/?pname=AppStore",
            "ssx": "undefined",
        })
        status, _ = self._open(
            session,
            "GET",
            f"{base_url}/api/login/GateReturnUrl?{gate_query}",
            headers={"Referer": LOGIN_URL},
        )
        if status >= 400:
            raise ApiError(f"机构登录失败（HTTP {status}）")
        who = self._json_request(session, "GET", f"{base_url}/api/user/whoami")
        user = who.get("Data") or {}
        if not user.get("ID"):
            raise ApiLoginFailed("登录状态校验失败")
        session["user"] = user
        return session

    def _save_state(self, session):
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            cookies = []
            for cookie in session["jar"]:
                cookies.append({
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                    "secure": bool(cookie.secure),
                    "expires": cookie.expires,
                })
            entry = {
                "username": session["username"],
                "base_url": session["base_url"],
                "cookies": cookies,
                "savedAt": datetime.now().isoformat(timespec="seconds"),
            }
            with self._lock:
                try:
                    saved = json.loads(self.state_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    saved = {}
                if not isinstance(saved, dict):
                    saved = {}
                accounts = saved.get("accounts") if saved.get("version") == 2 else None
                accounts = dict(accounts) if isinstance(accounts, dict) else {}
                if saved.get("username"):
                    accounts[str(saved["username"])] = saved
                accounts[session["username"]] = entry
                temp = self.state_file.with_suffix(f".{os.urandom(8).hex()}.tmp")
                try:
                    temp.write_text(json.dumps({"version": 2, "accounts": accounts}, ensure_ascii=False), encoding="utf-8")
                    temp.replace(self.state_file)
                finally:
                    temp.unlink(missing_ok=True)
        except OSError:
            pass

    def _load_saved_session(self, username):
        username = str(username or "").strip()
        if not username:
            return None
        try:
            with self._lock:
                saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(saved, dict):
            return None
        if saved.get("version") == 2:
            accounts = saved.get("accounts") or {}
            saved = accounts.get(username) if isinstance(accounts, dict) else None
            if not isinstance(saved, dict):
                return None
        saved_user = str(saved.get("username") or "").strip()
        if username != saved_user:
            return None
        jar = http.cookiejar.CookieJar()
        for item in saved.get("cookies") or []:
            domain = str(item.get("domain") or "")
            if not domain:
                continue
            jar.set_cookie(http.cookiejar.Cookie(
                version=0,
                name=str(item.get("name") or ""),
                value=str(item.get("value") or ""),
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=domain.startswith("."),
                domain_initial_dot=domain.startswith("."),
                path=str(item.get("path") or "/"),
                path_specified=True,
                secure=bool(item.get("secure")),
                expires=item.get("expires"),
                discard=False,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            ))
        opener, jar = self._opener(jar)
        base_url = str(saved.get("base_url") or "").rstrip("/")
        if not re.fullmatch(r"https://(?:[a-z0-9-]+\.)*xiaogj\.com", base_url):
            return None
        session = {
            "opener": opener,
            "jar": jar,
            "lock": threading.RLock(),
            "username": saved_user or username,
            "last_used": time.time(),
            "base_url": base_url,
            "causes": None,
            "causes_at": 0,
            "course_rows": {},
            "course_rows_at": 0,
            "course_rows_date": "",
        }
        try:
            who = self._json_request(session, "GET", f"{base_url}/api/user/whoami")
        except ApiError:
            return None
        user = who.get("Data") or {}
        if not user.get("ID"):
            return None
        session["user"] = user
        return session

    def restore(self, token, username):
        session = self._load_saved_session(username)
        if not session:
            raise ApiLoginFailed("登录态已失效，请重新登录")
        with self._lock:
            self._sessions[token] = session

    def login(self, token, username, password, allow_restore=False):
        if allow_restore:
            saved = self._load_saved_session(username)
            if saved:
                with self._lock:
                    self._sessions[token] = saved
                return
        session = self._login_session(username, password)
        with self._lock:
            self._sessions[token] = session
        self._save_state(session)

    def _course_query(self, session, start, end, page_size=500):
        user = session.get("user") or {}
        campus_list = user.get("CampusList") or []
        campus_id = str((campus_list[0] or {}).get("ID") or "") if campus_list else ""
        if not user.get("ID") or not campus_id:
            raise ApiError("未读到用户或校区信息")
        base = {
            "Grade": "0", "Subject": "0", "Category": "0", "teachType": "-1",
            "startDate": start, "endDate": end, "teacher": "", "shiftName": "",
            "className": "", "classroom": "", "studentId": "", "headMasterName": "",
            "headMasterId": "", "masters": "", "Year": "", "Term": "", "ClassType": "0",
            "CourseType": "0", "assistantTeacher": "", "createUserId": "",
            "teacherRoleType": "0", "PageSize": str(page_size), "PageIndex": "0",
            "TotalCount": "0", "PageCount": "0", "campus": campus_id,
            "Forenoon": "1", "Afternoon": "1", "Nightnoon": "1",
            "finishType": "0,1,2", "shiftType": "7", "isContainFinished": "0",
            "courseFlag": "", "classLabelIds": "", "desc": "0", "sort": "StartTime",
            "showField": "学员",
        }
        rows = []
        total = 0
        for page_index in range(10):
            form = dict(base, PageIndex=str(page_index))
            payload = self._json_request(
                session,
                "POST",
                f"{session['base_url']}/api/Course/Query",
                data=urlparse.urlencode(form).encode("utf-8"),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Referer": f"{session['base_url']}/",
                },
            )
            page_rows = payload.get("Data") or []
            total = _as_int(payload.get("TotalCount"), len(page_rows))
            if not isinstance(page_rows, list) or not page_rows:
                break
            rows.extend(page_rows)
            if len(rows) >= total:
                break
        return rows

    def list_courses(self, token):
        session = self._session(token)
        today = date.today().isoformat()
        rows = self._course_query(session, today, today)
        self._remember_course_rows(session, today, rows)
        return build_course_list(rows, (session.get("user") or {}).get("ID"))

    def _remember_course_rows(self, session, day, rows):
        """缓存今日课程元数据：批量提交时无需每门课重复 Course/Query。"""
        mapping = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("ID") or "").strip()
            if key:
                mapping[key] = row
        with session["lock"]:
            session["course_rows"] = mapping
            session["course_rows_at"] = time.time()
            session["course_rows_date"] = day

    def list_schedule(self, token, start, end):
        session = self._session(token)
        rows = self._course_query(session, start, end)
        user = session.get("user") or {}
        return {
            "teacher": user.get("FullName") or user.get("UserName") or "",
            "updatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "total": len(rows),
            "days": _group_schedule_rows(rows, str(user.get("ID") or "")),
        }

    def _attendance(self, session, course_id):
        course_id = str(course_id or "").strip()
        if not course_id:
            raise ApiError("缺少课程标识")
        payload = self._json_request(
            session,
            "GET",
            f"{session['base_url']}/api/Course/GetAttendance?"
            + urlparse.urlencode({"id": course_id}),
        )
        data = payload.get("Data") or {}
        if not isinstance(data, dict):
            raise ApiError("课程名单格式异常")
        return data

    def _absent_causes(self, session, refresh=False):
        """读取当前校区的缺勤原因字典，避免把中文名称误当成接口 ID。

        批量考勤会给多门课程提交，字典在会话内缓存 10 分钟，减少重复请求。
        """
        now = time.time()
        with session["lock"]:
            cached = session.get("causes")
            cached_at = session.get("causes_at", 0)
        if not refresh and cached is not None and now - cached_at < CAUSE_CACHE_TTL_SECONDS:
            return cached
        user = session.get("user") or {}
        campus_list = user.get("CampusList") or []
        campus_id = str((campus_list[0] or {}).get("ID") or "") if campus_list else ""
        if not campus_id:
            raise ApiError("登录信息中缺少校区标识")
        payload = self._json_request(
            session,
            "GET",
            f"{session['base_url']}/api/Dictionary/Get?"
            + urlparse.urlencode({"type": "ABSENT_CAUSE", "campus": campus_id}),
        )
        causes = [
            item for item in (payload.get("Data") or [])
            if isinstance(item, dict) and _as_int(item.get("Status"), 1) == 1
        ]
        with session["lock"]:
            session["causes"] = causes
            session["causes_at"] = time.time()
        return causes

    def read_roster(self, token, key):
        session = self._session(token)
        data = self._attendance(session, key)
        causes = self._absent_causes(session)
        students = []
        for student in data.get("students") or []:
            if not isinstance(student, dict) or not student.get("ID"):
                continue
            students.append({
                "id": str(student.get("ID") or ""),
                "name": str(student.get("Name") or ""),
                "phone": str(student.get("SMSTel") or ""),
                "present": _as_int(student.get("IsAttend")) == 1,
                "reason": _reason_name(student.get("AbsentCauseName")),
            })
        return {
            "students": students,
            "meta": {"updateTime": str(data.get("updateTime") or "")},
            "absenceReasons": [
                {
                    "id": str(cause.get("ID") or ""),
                    "name": _reason_name(cause.get("Value") or cause.get("Name")),
                    "value": str(cause.get("Value") or ""),
                }
                for cause in causes
            ],
        }

    def _find_course_row(self, session, key, refresh=False):
        """在今日课程行里按课程 ID 找到原始行（GetAttendance 不回传 StartTime）。"""
        today = date.today().isoformat()
        with session["lock"]:
            cached = session.get("course_rows") or {}
            cached_day = str(session.get("course_rows_date") or "")
            cached_at = session.get("course_rows_at", 0)
        if (
                not refresh and cached_day == today
                and str(key) in cached
                and time.time() - cached_at < COURSE_CACHE_TTL_SECONDS):
            return cached[str(key)]
        try:
            rows = self._course_query(session, today, today)
        except ApiSessionExpired:
            raise
        except ApiError:
            return {}
        self._remember_course_rows(session, today, rows)
        for row in rows or []:
            if isinstance(row, dict) and str(row.get("ID") or "") == str(key):
                return row
        return {}

    def _with_attendance_finished(self, session, key, data):
        if data.get("Finished") in (None, ""):
            row = self._find_course_row(session, key, refresh=True)
            return {**data, "Finished": row.get("Finished")}
        return data

    @staticmethod
    def _submission_fingerprint(key, present_ids, notify_parents, reasons):
        """规范化请求指纹：相同业务输入必须得到相同哈希。"""
        canonical = {
            "key": str(key),
            "presentIds": sorted({str(item) for item in (present_ids or [])}),
            "notifyParents": bool(notify_parents),
            "absenceReasons": sorted(
                (str(student_id), str(reason))
                for student_id, reason in (reasons or {}).items()
            ),
        }
        raw = json.dumps(
            canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _prune_submission_cache(self):
        now = time.time()
        for cache_key, item in list(self._submissions.items()):
            ttl = 12 * 3600 if item["result"].get("verified") is False else SUBMISSION_CACHE_TTL_SECONDS
            if now - item.get("at", now) > ttl:
                self._submissions.pop(cache_key, None)
        while len(self._submissions) > SUBMISSION_CACHE_MAX:
            confirmed = [name for name, item in self._submissions.items()
                         if item["result"].get("verified") is not False]
            if not confirmed:
                confirmed = list(self._submissions)
            oldest = min(
                confirmed,
                key=lambda name: self._submissions[name].get("at", 0),
            )
            self._submissions.pop(oldest, None)

    def _cache_submission(self, cache_key, fingerprint, result, expected=None):
        if not cache_key:
            return
        with self._lock:
            self._prune_submission_cache()
            self._submissions[cache_key] = {
                "fingerprint": fingerprint,
                "result": dict(result),
                "at": time.time(),
                "expected": expected,
            }

    @staticmethod
    def _state_matches(data, expected):
        """只有课程已完成且学生出勤、扣费、缺勤原因均一致才确认。"""
        if _as_int((data or {}).get("Finished"), -1) != 1:
            return False
        students = [
            item for item in ((data or {}).get("students") or [])
            if isinstance(item, dict) and item.get("ID")
        ]
        wanted = {str(item["ID"]): item for item in expected.get("Students") or []}
        actual = {str(item["ID"]): item for item in students}
        if not students or set(actual) != set(wanted) or len(actual) != len(students):
            return False
        for student_id, target in wanted.items():
            item = actual[student_id]
            for field in ("IsAttend", "IsCost", "IsDayFeeCost"):
                if field in target and _as_int(item.get(field), -1) != _as_int(target[field], -1):
                    return False
            for field in ("AbsentCauseID", "AbsentCauseName"):
                value, wanted_value = str(item.get(field) or ""), str(target.get(field) or "")
                if field == "AbsentCauseID":
                    value = "" if value == EMPTY_GUID else value
                    wanted_value = "" if wanted_value == EMPTY_GUID else wanted_value
                else:
                    value, wanted_value = _reason_name(value), _reason_name(wanted_value)
                if value != wanted_value:
                    return False
        return True

    def _read_submitted_state(self, session, key, expected, attempts=2):
        """提交结果不明确时回读名单；返回 True/False，读不到返回 None。"""
        for attempt in range(max(1, attempts)):
            try:
                data = self._attendance(session, key)
                data = self._with_attendance_finished(session, key, data)
            except ApiSessionExpired:
                raise
            except ApiError:
                data = None
            if data is not None:
                matched = self._state_matches(data, expected)
                if matched or attempt + 1 == attempts:
                    return matched
            if attempt + 1 < attempts:
                time.sleep(0.2)
        return None

    def _submit_loaded(
            self, session, key, present_ids, notify_parents, absence_reasons,
            request_id, expected_update_time, data=None):
        # 整个“检查 -> 写一次 -> 回读 -> 缓存”串行，跨设备的相同账号请求也不能重复写。
        with self._submission_lock:
            return self._submit_matching(
                session, key, present_ids, notify_parents, absence_reasons,
                request_id, expected_update_time, data)

    def _submit_matching(
            self, session, key, present_ids, notify_parents, absence_reasons,
            request_id, expected_update_time, data=None):
        """提交已读取（或现读）的名单；批量与单课程共用同一条写入路径。"""
        wanted = sorted({str(item) for item in (present_ids or [])})
        reasons = {
            str(student_id): str(reason)
            for student_id, reason in (absence_reasons or {}).items()
        }
        request_id = str(request_id or "").strip()[:128]
        fingerprint = self._submission_fingerprint(
            key, wanted, notify_parents, reasons)
        cache_key = None
        if request_id:
            cache_key = (str(session.get("username") or key), request_id)
            with self._lock:
                self._prune_submission_cache()
                cached = self._submissions.get(cache_key)
            if cached:
                if cached["fingerprint"] != fingerprint:
                    raise ApiConflict(
                        "同一请求标识的提交内容不一致，请刷新后重试")
                result = dict(cached["result"])
                if result.get("verified") is False:
                    result["verified"] = self._read_submitted_state(
                        session, key, cached["expected"]) is True
                    self._cache_submission(cache_key, fingerprint, result, cached["expected"])
                result["cached"] = True
                return result

        if cache_key is None:
            # 兼容旧客户端未传 requestId：仍记录未知结果，避免再次发起同课程写入。
            cache_key = (str(session.get("username") or key), f"implicit:{fingerprint}")

        # 用户刷新/批量重试可能生成新 requestId；未确认的同课程写入也只允许回读。
        with self._lock:
            pending = next(((name, item) for name, item in self._submissions.items()
                            if name[0] == str(session.get("username") or key)
                            and item["result"].get("verified") is False
                            and str((item.get("expected") or {}).get("CourseID")) == str(key)), None)
        if pending:
            pending_key, item = pending
            if item["fingerprint"] != fingerprint:
                raise ApiConflict("上次提交仍待确认，请刷新核实后再操作")
            result = dict(item["result"])
            result["verified"] = self._read_submitted_state(session, key, item["expected"]) is True
            self._cache_submission(pending_key, fingerprint, result, item["expected"])
            result.update(cached=True, requestId=request_id)
            return result

        if data is None:
            data = self._attendance(session, key)
        data = self._with_attendance_finished(session, key, data)
        original = {
            str(item.get("ID") or ""): _as_int(item.get("IsAttend"))
            for item in (data.get("students") or []) if isinstance(item, dict)
        }
        wanted_set = set(wanted)
        unknown = sorted(wanted_set - set(original))
        if unknown:
            preview = "、".join(unknown[:3])
            more = f" 等 {len(unknown)} 个" if len(unknown) > 3 else ""
            raise ApiError(
                f"名单中不存在学号：{preview}{more}，请刷新课程后重试")
        unknown_reason_ids = sorted(set(reasons) - set(original))
        if unknown_reason_ids:
            preview = "、".join(unknown_reason_ids[:3])
            raise ApiError(
                f"缺勤原因对应了未知学号：{preview}，请刷新课程后重试")

        causes = self._absent_causes(session) if reasons else []
        payload = build_submit_payload(
            data, wanted, notify_parents, absence_reasons=reasons, absence_causes=causes)
        # 首次全缺勤也必须写入以完成课程；已完成且业务状态一致才跳过。
        if self._state_matches(data, payload):
            result = {
                "ok": True,
                "changed": 0,
                "total": len(original),
                "unchanged": True,
                "verified": True,
                "requestId": request_id,
            }
            self._cache_submission(cache_key, fingerprint, result)
            return result

        expected_update_time = str(expected_update_time or "").strip()
        if expected_update_time and expected_update_time != str(
                data.get("updateTime") or "").strip():
            raise ApiConflict("名单已发生变化，请刷新后重试")

        finished = _as_int(data.get("Finished"), -1)
        if finished == -1:
            raise ApiError("暂时无法确认课程考勤状态，请刷新课程后重试")
        if finished != 0:
            raise ApiError("该课程已经考勤，请刷新课程列表")
        # GetAttendance 的 Data 不含课程 ID 与起止时间：补上，提交结构才与校管家前端一致。
        row = self._find_course_row(session, key)
        data = dict(data)
        data["ID"] = str(key)
        if row:
            if not data.get("StartTime"):
                data["StartTime"] = row.get("StartTime")
            if not data.get("EndTime"):
                data["EndTime"] = row.get("EndTime")
            if not data.get("updateTime"):
                data["updateTime"] = row.get("UpdateTime")
        payload = build_submit_payload(
            data,
            wanted,
            notify_parents,
            absence_reasons=reasons,
            absence_causes=causes,
        )
        # 校管家前端用 jQuery $.ajax({data: {data: JSON.stringify(payload)}}) 提交，
        # 即 JSON 放在表单字段 data 里（application/x-www-form-urlencoded），
        # 不是裸 JSON 请求体；传错格式服务端拿不到 data，会直接 400。
        form = urlparse.urlencode({"data": json.dumps(payload, ensure_ascii=False)})
        changed = sum(
            1 for student_id, before in original.items()
            if before != (1 if student_id in wanted_set else 0)
        )
        recovered = False
        warning = ""
        # Record intent before writing: even an expired readback must not permit
        # a second charge/notification after the user signs in again.
        self._cache_submission(cache_key, fingerprint, {
            "ok": True, "changed": changed, "total": len(original),
            "unchanged": False, "verified": False, "recovered": False,
            "requestId": request_id,
        }, payload)
        try:
            # 写操作可能触发扣费/通知；超时或网关失败也不能盲重试。
            self._json_request(
                session,
                "POST",
                f"{session['base_url']}/api/Course/SetAttendance",
                data=form.encode("utf-8"),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Referer": f"{session['base_url']}/",
                },
                retries=0,
            )
        except ApiSessionExpired:
            raise
        except ApiRejected:
            with self._lock:
                self._submissions.pop(cache_key, None)
            raise
        except ApiError as error:
            matched = self._read_submitted_state(session, key, payload)
            recovered = matched is True
            warning = str(error)

        verified = True
        if not recovered and not warning:
            matched = self._read_submitted_state(session, key, payload)
            verified = matched is True
        elif not recovered:
            verified = False

        result = {
            "ok": True,
            "changed": changed,
            "total": len(original),
            "unchanged": False,
            "verified": verified,
            "recovered": recovered,
            "requestId": request_id,
        }
        if warning:
            result["warning"] = warning
        self._cache_submission(cache_key, fingerprint, result, payload)
        return result

    def submit_attendance(
            self, token, key, present_ids, notify_parents,
            absence_reasons=None, request_id="", expected_update_time=""):
        session = self._session(token)
        return self._submit_loaded(
            session, key, present_ids, notify_parents, absence_reasons,
            request_id, expected_update_time)

    def complete_all_present(
            self, token, key, notify_parents=False, request_id=""):
        with self._submission_lock:
            return self._complete_all_present(token, key, notify_parents, request_id)

    def _complete_all_present(self, token, key, notify_parents=False, request_id=""):
        """批量考勤单门课：一次读取名单后全部出勤，避免重复 GetAttendance。"""
        session = self._session(token)
        data = self._attendance(session, key)
        students = [
            item for item in (data.get("students") or [])
            if isinstance(item, dict) and item.get("ID")
        ]
        if not students:
            raise ApiError("该课程没有学员")
        present_ids = [str(item.get("ID")) for item in students]
        return self._submit_loaded(
            session, key, present_ids, notify_parents, {}, request_id, "",
            data=data)


def _load_config(path):
    config_path = Path(path or (Path(__file__).resolve().parent / "config.json"))
    config = json.loads(config_path.read_text(encoding="utf-8"))
    account = config.get("xiaogj") or {}
    username = str(account.get("username") or "").strip()
    password = str(account.get("password") or "")
    if not username or not password:
        raise ApiError("config.json 未配置校管家账号")
    return username, password


def _course_at(courses, selector):
    if str(selector).isdigit():
        index = int(selector)
        if 0 <= index < len(courses):
            return courses[index]
        raise ApiError(f"课程序号超出范围：0-{max(0, len(courses) - 1)}")
    for course in courses:
        if course.get("key") == str(selector):
            return course
    return {"key": str(selector), "courseName": str(selector)}


def _print_courses(courses):
    for index, course in enumerate(courses):
        print(
            f"[{index}] {course['time']} {course['room']} "
            f"{course['classCode']} / {course['courseName']} "
            f"{course['signed']}/{course['total']} {course['status']}"
        )
    if not courses:
        print("今日没有课程")


def _cli():
    parser = argparse.ArgumentParser(description="校管家纯接口考勤（默认只读）")
    parser.add_argument("--config", default="")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("courses", help="读取今日课程")
    roster_parser = sub.add_parser("roster", help="读取课程名单")
    roster_parser.add_argument("course", help="课程序号或课程 ID")
    submit_parser = sub.add_parser("submit", help="提交点名")
    submit_parser.add_argument("course", help="课程序号或课程 ID")
    submit_parser.add_argument("--present", default="", help="出勤学号，逗号分隔")
    submit_parser.add_argument("--all", action="store_true", help="全部出勤")
    submit_parser.add_argument("--notify", action="store_true", help="通知家长")
    submit_parser.add_argument("--yes", action="store_true", help="跳过确认")
    args = parser.parse_args()

    try:
        username, password = _load_config(args.config)
        worker = ApiWorker()
        worker.login("cli", username, password)
        courses = worker.list_courses("cli")
        if args.command == "courses":
            _print_courses(courses)
            return 0

        course = _course_at(courses, args.course)
        roster = worker.read_roster("cli", course["key"])
        students = roster.get("students") or []
        if args.command == "roster":
            print(f"{course.get('classCode') or ''} / {course.get('courseName') or ''}")
            for student in students:
                mark = "出勤" if student.get("present") else "未出勤"
                print(f"{student['id']} {student['name']} {mark}")
            return 0

        present_ids = [item.strip() for item in args.present.split(",") if item.strip()]
        if args.all:
            present_ids = [student["id"] for student in students]
        if not present_ids:
            raise ApiError("请用 --all 或将 --present 指定出勤学号")
        if not args.yes:
            answer = input(
                f"将提交 {course.get('classCode') or course['key']}，"
                f"出勤 {len(present_ids)}/{len(students)} 人。输入 yes 继续："
            )
            if answer.strip().lower() not in ("yes", "y"):
                print("已取消")
                return 1
        result = worker.submit_attendance(
            "cli", course["key"], present_ids, args.notify)
        print(f"提交成功：{result['changed']}/{result['total']} 人状态已更新")
        return 0
    except (ApiError, OSError, ValueError) as exc:
        print(f"错误：{_brief(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
