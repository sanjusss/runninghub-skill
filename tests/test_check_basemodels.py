#!/usr/bin/env python3
"""Offline tests for scripts/check_basemodel_keys.py."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_basemodel_keys as checker  # noqa: E402


class FakeResponse:
    def __init__(self, payload=None, status=200, read_error=None):
        if payload is None:
            payload = {"code": 0, "data": ["model-a", "model-b"]}
        self.body = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload
        self.status = status
        self.read_error = read_error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        if self.read_error is not None:
            raise self.read_error
        return self.body


class FetchRetryTests(unittest.TestCase):
    def test_two_failures_then_success(self):
        rate_limit = urllib.error.HTTPError(
            "https://www.runninghub.cn/api/resource/baseModels",
            429, "Too Many Requests", {}, None)
        self.addCleanup(rate_limit.close)
        responses = [urllib.error.URLError("temporary network error"), rate_limit,
                     FakeResponse()]
        with mock.patch.object(checker.urllib.request, "urlopen",
                               side_effect=responses) as urlopen, \
                mock.patch.object(checker.time, "sleep") as sleep:
            models = checker.fetch_base_models("www.runninghub.cn")
        self.assertEqual(models, ["model-a", "model-b"])
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"{}")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], checker.REQUEST_TIMEOUT)

    def test_5xx_responses_retry_then_succeed(self):
        responses = [FakeResponse(status=500), FakeResponse(status=503), FakeResponse()]
        with mock.patch.object(checker.urllib.request, "urlopen",
                               side_effect=responses) as urlopen, \
                mock.patch.object(checker.time, "sleep") as sleep:
            models = checker.fetch_base_models("www.runninghub.cn")
        self.assertEqual(models, ["model-a", "model-b"])
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_interrupted_response_read_retries(self):
        responses = [
            FakeResponse(read_error=http.client.IncompleteRead(b"partial", 5)),
            FakeResponse(),
        ]
        with mock.patch.object(checker.urllib.request, "urlopen",
                               side_effect=responses) as urlopen, \
                mock.patch.object(checker.time, "sleep") as sleep:
            models = checker.fetch_base_models("www.runninghub.cn")
        self.assertEqual(models, ["model-a", "model-b"])
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_permanent_http_error_does_not_retry(self):
        not_found = urllib.error.HTTPError(
            "https://www.runninghub.cn/api/resource/baseModels",
            404, "Not Found", {}, None)
        self.addCleanup(not_found.close)
        with mock.patch.object(checker.urllib.request, "urlopen",
                               side_effect=not_found) as urlopen, \
                mock.patch.object(checker.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
                checker.fetch_base_models("www.runninghub.cn")
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_persistent_network_failure_stops_after_finite_attempts(self):
        with mock.patch.object(checker.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("offline")) as urlopen, \
                mock.patch.object(checker.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "network error"):
                checker.fetch_base_models("www.runninghub.cn")
        self.assertEqual(urlopen.call_count, checker.REQUEST_ATTEMPTS)
        self.assertEqual(sleep.call_count, checker.REQUEST_ATTEMPTS - 1)

    def test_parse_failure_does_not_retry(self):
        with mock.patch.object(checker.urllib.request, "urlopen",
                               return_value=FakeResponse(b"not json")) as urlopen, \
                mock.patch.object(checker.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "non-JSON response"):
                checker.fetch_base_models("www.runninghub.cn")
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_main_returns_exit_2_after_permanent_failure(self):
        argv = ["check_basemodel_keys.py", "--host", "www.runninghub.cn"]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(checker, "fetch_base_models",
                                  side_effect=RuntimeError("still offline")), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = checker.main()
        self.assertEqual(result, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("still offline", stderr.getvalue())


class MapValidationTests(unittest.TestCase):
    def test_valid_map_and_committed_map(self):
        checker.validate_basemodel_map({
            "_meta": {},
            "RH": {"allow": ["A", "B"], "weight": {"A": 0.5}, "note": "test"},
            "Empty": {"allow": []},
        })
        raw = json.loads(checker.BASEMODEL_MAP_PATH.read_text(encoding="utf-8"))
        checker.validate_basemodel_map(raw)
        self.assertEqual(len([key for key in raw if not key.startswith("_")]), 50)

    def test_invalid_allow_weight_and_metadata_are_rejected(self):
        invalid = [
            [],
            {"_meta": []},
            {"RH": {"allow": "A"}},
            {"RH": {"allow": ["A", "a"]}},
            {"RH": {"allow": ["A"], "weight": {"B": 1}}},
            {"RH": {"allow": ["A"], "weight": {"A": -1}}},
            {"RH": {"allow": ["A"], "weight": {"A": True}}},
            {"RH": {"allow": ["A"], "weight": {"A": float("nan")}}},
            {"RH": {"allow": ["A"], "note": 1}},
        ]
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                checker.validate_basemodel_map(raw)


class DiffSemanticsTests(unittest.TestCase):
    def test_dual_host_union_and_host_diff_are_unchanged(self):
        enums = {
            "www.runninghub.cn": ["model-a", "model-b"],
            "www.runninghub.ai": ["model-b", "model-c"],
        }
        self.assertEqual(
            checker.diff_lines(enums, {"model-b", "model-d"}),
            [
                "added: model-a, model-c",
                "removed: model-d",
                "host mismatch: cn-only=[model-a] ai-only=[model-c]",
            ],
        )

    def test_single_host_diff_still_uses_its_enum(self):
        enums = {"www.runninghub.cn": ["model-a"]}
        self.assertEqual(checker.diff_lines(enums, {"model-a"}), [])
        self.assertEqual(
            checker.diff_lines(enums, {"model-b"}),
            ["added: model-a", "removed: model-b"])


if __name__ == "__main__":
    unittest.main()
