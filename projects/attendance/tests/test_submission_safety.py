"""Submit safety against complete business state, ambiguous writes and races."""
import copy
import json
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from attendance_api import ApiWorker, ApiError, ApiConflict, ApiSessionExpired, EMPTY_GUID


class StatefulWorker(ApiWorker):
    def __init__(self, finished=0):
        super().__init__()
        self.data = {"Finished": finished, "students": [{
            "ID": "s1", "IsAttend": 0, "IsCost": 0,
            "AbsentCauseID": EMPTY_GUID, "AbsentCauseName": "", "IsDayFeeCost": 0,
        }], "updateTime": "v1"}
        self.posts = 0
        self.apply = True
        self.fail = False
        self.payload = None

    def _session(self, token):
        return {"username": "alice", "base_url": "https://mock.invalid"}

    def _attendance(self, session, key):
        return copy.deepcopy(self.data)

    def _find_course_row(self, session, key):
        return {}

    def _absent_causes(self, session):
        return [{"ID": "cause1", "Value": "01-事假"}]

    def _json_request(self, session, method, url, data=None, headers=None, retries=None):
        self.posts += 1
        time.sleep(0.03)
        self.payload = json.loads(parse_qs(data.decode())["data"][0])
        if self.apply:
            self.data["students"] = copy.deepcopy(self.payload["Students"])
            self.data["Finished"] = 1
        if self.fail:
            raise ApiError("ambiguous gateway failure")
        return {"ErrorCode": 200}

    def submit(self, present=(), reasons=None, request_id="request-1"):
        return self.submit_attendance("token", "course", present, False, reasons or {}, request_id=request_id)


class SubmissionSafetyTests(unittest.TestCase):
    def test_expired_readback_keeps_pending_write_after_relogin(self):
        worker = StatefulWorker()
        worker.apply = False
        original = worker._attendance
        def expired_after_write(*args):
            if worker.posts:
                raise ApiSessionExpired("expired during readback")
            return original(*args)
        worker._attendance = expired_after_write
        with self.assertRaises(ApiSessionExpired):
            worker.submit(["s1"])
        worker._attendance = original
        self.assertFalse(worker.submit(["s1"], request_id="after-login")["verified"])
        self.assertEqual(worker.posts, 1)

    def test_first_all_absent_still_finishes_course(self):
        worker = StatefulWorker()
        result = worker.submit()
        self.assertEqual(worker.posts, 1)
        self.assertEqual(worker.data["Finished"], 1)
        self.assertTrue(result["verified"])
        self.assertFalse(result["unchanged"])

    def test_finished_different_absence_reason_or_billing_is_rejected(self):
        for present, field, value, reasons in (([], "AbsentCauseName", "病假", {"s1": "事假"}),
                                              (["s1"], "IsCost", 0, {})):
            with self.subTest(field=field):
                worker = StatefulWorker(finished=1)
                worker.data["students"][0].update(IsAttend=int(bool(present)))
                worker.data["students"][0][field] = value
                with self.assertRaisesRegex(ApiError, "已经考勤"):
                    worker.submit(present, reasons)
                self.assertEqual(worker.posts, 0)

    def test_finished_identical_full_state_skips_write(self):
        worker = StatefulWorker(finished=1)
        result = worker.submit()
        self.assertTrue(result["unchanged"])
        self.assertEqual(worker.posts, 0)

    def test_equivalent_reason_names_with_dictionary_prefix_are_identical(self):
        worker = StatefulWorker(finished=1)
        worker.data["students"][0].update(AbsentCauseID="cause1", AbsentCauseName="事假")
        try:
            result = worker.submit([], {"s1": "事假"})
        except ApiError as error:
            self.fail(f"Equivalent dictionary reason must match: {error}")
        self.assertTrue(result["verified"])
        self.assertEqual(worker.posts, 0)

    def test_same_request_id_concurrent_posts_once(self):
        worker = StatefulWorker()
        barrier = threading.Barrier(2)
        def submit():
            barrier.wait()
            return worker.submit(["s1"])
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertTrue(all(result["verified"] for result in results))
        self.assertEqual(worker.posts, 1)

    def test_unverified_retry_only_rereads_then_promotes_result(self):
        worker = StatefulWorker()
        worker.apply = False
        first = worker.submit(["s1"])
        self.assertFalse(first["verified"])
        again = worker.submit(["s1"])
        self.assertFalse(again["verified"])
        worker.data.update(Finished=1, students=copy.deepcopy(worker.payload["Students"]))
        final = worker.submit(["s1"])
        self.assertTrue(final["verified"])
        self.assertEqual(worker.posts, 1)

    def test_readback_requires_reason_billing_and_finished(self):
        for field, value in (("Finished", 0), ("IsCost", 0), ("AbsentCauseID", "wrong"),
                             ("AbsentCauseName", "wrong")):
            with self.subTest(field=field):
                worker = StatefulWorker()
                original = worker._json_request
                def corrupt(*args, **kwargs):
                    response = original(*args, **kwargs)
                    target = worker.data if field == "Finished" else worker.data["students"][0]
                    target[field] = value
                    return response
                worker._json_request = corrupt
                result = worker.submit(["s1"])
                self.assertFalse(result["verified"])

    def test_pending_write_with_new_request_id_only_rereads(self):
        worker = StatefulWorker()
        worker.apply = False
        worker.fail = True
        first = worker.submit(["s1"])
        self.assertFalse(first["verified"])
        second = worker.submit(["s1"], request_id="new-id")
        self.assertFalse(second["verified"])
        self.assertEqual(worker.posts, 1)
        with self.assertRaises(ApiConflict):
            worker.submit([], request_id="different-intent")
        worker.data.update(Finished=1, students=copy.deepcopy(worker.payload["Students"]))
        self.assertTrue(worker.submit(["s1"], request_id="third-id")["verified"])
        self.assertEqual(worker.posts, 1)

    def test_legacy_request_without_id_does_not_repeat_uncertain_write(self):
        worker = StatefulWorker()
        worker.apply = False
        self.assertFalse(worker.submit(["s1"], request_id="")["verified"])
        self.assertFalse(worker.submit(["s1"], request_id="")["verified"])
        self.assertEqual(worker.posts, 1)


if __name__ == "__main__":
    unittest.main()
