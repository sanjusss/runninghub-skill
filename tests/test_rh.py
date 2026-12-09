import concurrent.futures
import http.client
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("rh_under_test", ROOT / "scripts" / "rh.py")
rh = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rh
SPEC.loader.exec_module(rh)


class StubResponse:
    def __init__(self, body=b"{}", *, status=200, read_error=None, headers=None):
        self.body = body
        self.status = status
        self.read_error = read_error
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, *args):
        if self.read_error is not None:
            raise self.read_error
        return self.body


def model_args(params=None, *, prompt=None, no_coerce=False):
    return SimpleNamespace(
        endpoint="test-endpoint",
        prompt=prompt,
        param=params,
        no_coerce=no_coerce,
        wait=False,
        timeout=30,
        quiet=True,
        outdir=None,
        overwrite=False,
    )


def model_registry(params):
    return {"endpoints": [{"endpoint": "test-endpoint", "params": params}]}


class ModelParameterTests(unittest.TestCase):
    def test_invalid_required_default_exits_before_any_network(self):
        params = [{
            "key": "mode", "type": "LIST", "required": True,
            "default": "unexpected", "options": ["fast", "slow"],
        }]
        with mock.patch.object(rh, "load_registry", return_value=model_registry(params)), \
                mock.patch.object(rh, "resolve_key", return_value="key"), \
                mock.patch.object(rh, "resolve_host", return_value="www.runninghub.cn"), \
                mock.patch.object(rh, "api_v2") as submit, \
                mock.patch.object(rh, "upload_media") as upload, \
                mock.patch.object(rh.urllib.request, "urlopen") as network, \
                mock.patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                rh.cmd_model_run(model_args())
        self.assertEqual(raised.exception.code, 2)
        submit.assert_not_called()
        upload.assert_not_called()
        network.assert_not_called()

    def test_invalid_default_does_not_upload_an_explicit_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.txt"
            source.write_text("input", encoding="utf-8")
            params = [
                {"key": "mode", "type": "LIST", "required": True,
                 "default": "bad", "options": ["good"]},
                {"key": "asset", "type": "FILE", "required": False},
            ]
            with mock.patch.object(rh, "load_registry", return_value=model_registry(params)), \
                    mock.patch.object(rh, "resolve_key", return_value="key"), \
                    mock.patch.object(rh, "resolve_host", return_value="www.runninghub.cn"), \
                    mock.patch.object(rh, "api_v2") as submit, \
                    mock.patch.object(rh, "upload_media") as upload, \
                    mock.patch.object(rh.urllib.request, "urlopen") as network:
                with self.assertRaises(SystemExit) as raised:
                    rh.cmd_model_run(model_args([f"asset=@{source}"]))
            self.assertEqual(raised.exception.code, 2)
            submit.assert_not_called()
            upload.assert_not_called()
            network.assert_not_called()

    def test_explicit_value_overrides_an_invalid_registry_default(self):
        params = [{
            "key": "mode", "type": "LIST", "required": True,
            "default": "unexpected", "options": ["fast", "slow"],
        }]
        submit = mock.Mock(return_value={"taskId": "task"})
        with mock.patch.object(rh, "load_registry", return_value=model_registry(params)), \
                mock.patch.object(rh, "resolve_key", return_value="key"), \
                mock.patch.object(rh, "resolve_host", return_value="www.runninghub.cn"), \
                mock.patch.object(rh, "api_v2", submit), \
                mock.patch.object(rh, "emit"):
            rh.cmd_model_run(model_args(["mode=fast"]))
        self.assertEqual(submit.call_args.args[3], {"mode": "fast"})

    def test_default_options_use_string_comparison_without_partial_fill(self):
        payload = {}
        rh.autofill_required_defaults(payload, [{
            "key": "size", "type": "LIST", "required": True,
            "default": 1, "options": ["1", "2"],
        }])
        self.assertEqual(payload, {"size": "1"})

        payload = {}
        params = [
            {"key": "first", "type": "LIST", "required": True,
             "default": "a", "options": ["a"]},
            {"key": "second", "type": "LIST", "required": True,
             "default": "2", "options": [1]},
        ]
        with self.assertRaisesRegex(ValueError, "second"):
            rh.autofill_required_defaults(payload, params)
        self.assertEqual(payload, {})

    def test_every_required_type_is_checked_before_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.txt"
            source.write_text("input", encoding="utf-8")
            for param_type in ("LIST", "BOOL", "NUMBER", "STRING", "FILE", "ARRAY"):
                with self.subTest(param_type=param_type):
                    params = [
                        {"key": "required_value", "type": param_type, "required": True},
                        {"key": "asset", "type": "FILE", "required": False},
                    ]
                    with mock.patch.object(
                            rh, "load_registry", return_value=model_registry(params)), \
                            mock.patch.object(rh, "resolve_key", return_value="key"), \
                            mock.patch.object(
                                rh, "resolve_host", return_value="www.runninghub.cn"), \
                            mock.patch.object(rh, "api_v2") as submit, \
                            mock.patch.object(rh, "upload_media") as upload, \
                            mock.patch.object(rh.urllib.request, "urlopen") as network:
                        with self.assertRaises(SystemExit) as raised:
                            rh.cmd_model_run(model_args([f"asset=@{source}"]))
                    self.assertEqual(raised.exception.code, 2)
                    submit.assert_not_called()
                    upload.assert_not_called()
                    network.assert_not_called()

    def test_string_list_number_and_exponent_conversion(self):
        string_value = rh.coerce_model_value("001", "STRING")
        list_value = rh.coerce_model_value("5", "LIST")
        exponent = rh.coerce_model_value("1e3", "NUMBER")
        negative_exponent = rh.coerce_model_value("-2.5E-2", "NUMBER")
        integer = rh.coerce_model_value("-12", "NUMBER")

        self.assertEqual(string_value, "001")
        self.assertIsInstance(string_value, str)
        self.assertEqual(list_value, "5")
        self.assertIsInstance(list_value, str)
        self.assertEqual(exponent, 1000.0)
        self.assertIsInstance(exponent, float)
        self.assertEqual(negative_exponent, -0.025)
        self.assertIsInstance(negative_exponent, float)
        self.assertEqual(integer, -12)
        self.assertIsInstance(integer, int)

    def test_invalid_number_has_a_clear_error(self):
        for value in ("abc", "01", ".5", "1.", "1e", "NaN", "Infinity", "1e9999"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "NUMBER|finite"):
                    rh.coerce_model_value(value, "NUMBER")

    def test_no_coerce_keeps_numbers_as_strings_and_bool_semantics(self):
        number = rh.coerce_model_value("1e3", "NUMBER", no_coerce=True)
        unknown = rh.coerce_model_value("12", None, no_coerce=True)
        self.assertEqual(number, "1e3")
        self.assertIsInstance(number, str)
        self.assertEqual(unknown, "12")
        self.assertIs(rh.coerce_model_value("true", "BOOL", no_coerce=True), True)
        with self.assertRaisesRegex(ValueError, "NUMBER"):
            rh.coerce_model_value("not-a-number", "NUMBER", no_coerce=True)

    def test_command_uses_registry_types_for_payload(self):
        params = [
            {"key": "text_value", "type": "STRING", "required": True},
            {"key": "duration", "type": "LIST", "required": True},
            {"key": "scale", "type": "NUMBER", "required": True},
            {"key": "enabled", "type": "BOOL", "required": True},
        ]
        submit = mock.Mock(return_value={"taskId": "task"})
        with mock.patch.object(rh, "load_registry", return_value=model_registry(params)), \
                mock.patch.object(rh, "resolve_key", return_value="key"), \
                mock.patch.object(rh, "resolve_host", return_value="www.runninghub.cn"), \
                mock.patch.object(rh, "api_v2", submit), \
                mock.patch.object(rh, "emit"):
            rh.cmd_model_run(model_args([
                "text_value=123", "duration=5", "scale=1e-2", "enabled=false",
            ]))
        payload = submit.call_args.args[3]
        self.assertEqual(payload, {
            "text_value": "123", "duration": "5", "scale": 0.01, "enabled": False,
        })
        self.assertIsInstance(payload["text_value"], str)
        self.assertIsInstance(payload["duration"], str)
        self.assertIsInstance(payload["scale"], float)


class ArgumentValidationTests(unittest.TestCase):
    def setUp(self):
        self.parser = rh.build_parser()

    def parse_quietly(self, argv):
        with mock.patch("sys.stderr", new=io.StringIO()):
            return self.parser.parse_args(argv)

    def test_timeout_rejects_non_finite_and_non_positive_values(self):
        with mock.patch.object(rh.urllib.request, "urlopen") as network:
            for value in ("nan", "NaN", "inf", "-inf", "0", "0.0", "-1", "bad"):
                with self.subTest(value=value):
                    with self.assertRaises(SystemExit) as raised:
                        self.parse_quietly(["task-wait", "task", "--timeout", value])
                    self.assertEqual(raised.exception.code, 2)
        network.assert_not_called()

    def test_timeout_accepts_positive_finite_exponent(self):
        args = self.parser.parse_args(["task-wait", "task", "--timeout", "1e-3"])
        self.assertEqual(args.timeout, 0.001)

    def test_hidden_key_flag_is_removed(self):
        with self.assertRaises(SystemExit) as raised:
            self.parse_quietly(["account", "--key", "secret"])
        self.assertEqual(raised.exception.code, 2)

    def test_key_comes_only_from_environment(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    rh.resolve_key(SimpleNamespace(key="flag-secret"))
            self.assertEqual(raised.exception.code, 2)
        with mock.patch.dict(os.environ, {"RUNNINGHUB_API_KEY": " env-secret "}, clear=True):
            self.assertEqual(rh.resolve_key(SimpleNamespace(key="flag-secret")), "env-secret")


class HttpRetryTests(unittest.TestCase):
    def test_response_read_errors_become_retryable_api_errors(self):
        errors = (
            http.client.IncompleteRead(b"partial", 100),
            http.client.HTTPException("broken response"),
            ConnectionResetError("reset"),
            TimeoutError("timed out"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                response = StubResponse(read_error=error)
                with mock.patch.object(rh.urllib.request, "urlopen", return_value=response):
                    with self.assertRaises(rh.ApiError) as raised:
                        rh.http_request("POST", "https://www.runninghub.cn/openapi/v2/query")
                self.assertTrue(raised.exception.retryable)
                self.assertIs(raised.exception.__cause__, error)

    def test_wait_retries_an_incomplete_read(self):
        responses = [
            StubResponse(read_error=http.client.IncompleteRead(b"partial", 100)),
            StubResponse(b'{"taskId":"task","status":"SUCCESS"}'),
        ]
        with mock.patch.object(rh.urllib.request, "urlopen", side_effect=responses) as network, \
                mock.patch.object(rh, "POLL_INTERVAL", 0), \
                mock.patch.object(rh.time, "sleep"):
            result = rh.wait_task("key", "www.runninghub.cn", "task", 30, True)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(network.call_count, 2)

    def test_paid_task_submission_has_no_automatic_retry(self):
        error = rh.ApiError("interrupted", retryable=True)
        with mock.patch.object(rh, "api_v1", side_effect=error) as submit:
            with self.assertRaises(rh.ApiError) as raised:
                rh.submit_task("key", "www.runninghub.cn", "/task/openapi/create", {})
        self.assertIs(raised.exception, error)
        self.assertEqual(submit.call_count, 1)


class CivitaiTests(unittest.TestCase):
    def test_search_requests_all_supported_lora_types(self):
        captured = {}

        def fake_request(path, params, *, token=""):
            captured.update(params)
            return {"items": [], "metadata": {}}

        with mock.patch.object(rh, "civitai_key", return_value=""), \
                mock.patch.object(rh, "civitai_request", side_effect=fake_request):
            self.assertEqual(rh.civitai_search("test"), [])
        self.assertEqual(set(captured["types"]), {"LORA", "LoCon", "DoRA"})

    def test_search_type_list_is_encoded_as_repeated_query_fields(self):
        response = StubResponse(b'{"items":[]}')
        with mock.patch.object(rh.urllib.request, "urlopen", return_value=response) as network:
            rh.civitai_request("/api/v1/models", {"types": ["LORA", "LoCon", "DoRA"]})
        request = network.call_args.args[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        self.assertEqual(set(query["types"]), {"LORA", "LoCon", "DoRA"})

    def test_sort_choices_match_models_api(self):
        self.assertIn("Oldest", rh.CIVITAI_SORTS)
        self.assertNotIn("Highest Weighted", rh.CIVITAI_SORTS)
        self.assertNotIn("Random", rh.CIVITAI_SORTS)
        parser = rh.build_parser()
        args = parser.parse_args(["civitai-search", "test", "--sort", "Oldest"])
        self.assertEqual(args.sort, "Oldest")
        for value in ("Highest Weighted", "Random"):
            with self.subTest(value=value), mock.patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser.parse_args(["civitai-search", "test", "--sort", value])

    def test_detail_503_is_propagated_unchanged(self):
        detail_error = rh.ApiError("detail unavailable", status=503, retryable=True)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"RH_LORA_HOME": tmp}), \
                mock.patch.object(rh, "civitai_request",
                                  side_effect=[{}, detail_error]) as request:
            with self.assertRaises(rh.ApiError) as raised:
                rh.civitai_download(42, None, token="")
        self.assertIs(raised.exception, detail_error)
        self.assertEqual(raised.exception.status, 503)
        self.assertNotIn("no SafeTensor", str(raised.exception))
        self.assertEqual(request.call_count, 2)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.home = Path(self.tempdir.name)
        self.env = mock.patch.dict(os.environ, {"RH_LORA_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def write_manifest(self, content):
        path = self.home / "manifest.json"
        path.write_text(content, encoding="utf-8")
        return path

    def seed_entries(self, versions):
        entries = []
        for version in versions:
            local = self.home / f"model-{version}.safetensors"
            local.write_bytes(f"local-{version}".encode())
            entries.append({
                "versionId": version,
                "name": f"model {version}",
                "localPath": str(local),
                "rhFileName": None,
                "rhHost": None,
                "status": "downloaded",
            })
        self.write_manifest(json.dumps({"loras": entries}))

    def run_sync_concurrently(self, versions, upload):
        start = threading.Barrier(len(versions))

        def run(version):
            start.wait(timeout=5)
            rh.cmd_lora_sync(SimpleNamespace(version_id=version, name=None))

        with mock.patch.object(rh, "resolve_key", return_value="key"), \
                mock.patch.object(rh, "resolve_host", return_value="www.runninghub.cn"), \
                mock.patch.object(rh, "upload_lora", side_effect=upload) as upload_mock, \
                mock.patch.object(rh, "emit"), \
                concurrent.futures.ThreadPoolExecutor(max_workers=len(versions)) as pool:
            futures = [pool.submit(run, version) for version in versions]
            for future in futures:
                future.result(timeout=10)
        return upload_mock

    def test_missing_manifest_starts_empty(self):
        self.assertEqual(rh.load_manifest(), {"loras": []})

    def test_damaged_manifest_fails_without_overwriting_it(self):
        for content in ("{broken", "[]", '{"loras": {}}'):
            with self.subTest(content=content):
                path = self.write_manifest(content)
                with self.assertRaises(rh.ApiError):
                    rh.load_manifest()
                self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_damaged_manifest_stops_download_before_requests(self):
        path = self.write_manifest("{broken")
        with mock.patch.object(rh, "civitai_request") as request:
            with self.assertRaises(rh.ApiError):
                rh.civitai_download(42, None, token="")
        request.assert_not_called()
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    @unittest.skipUnless(os.name == "posix", "requires POSIX flock")
    def test_concurrent_updates_do_not_lose_records(self):
        self.seed_entries([1, 2])

        def upload(key, host, file_path, name):
            time.sleep(0.05)
            return {"fileName": f"rh-{Path(file_path).stem}"}

        upload_mock = self.run_sync_concurrently([1, 2], upload)
        self.assertEqual(upload_mock.call_count, 2)
        saved = json.loads((self.home / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual({entry["versionId"] for entry in saved["loras"]}, {1, 2})
        for entry in saved["loras"]:
            self.assertEqual(entry["status"], "synced")
            self.assertEqual(entry["rhFileName"], f"rh-model-{entry['versionId']}")
        self.assertEqual(list(self.home.glob("*.tmp")), [])

    @unittest.skipUnless(os.name == "posix", "requires POSIX flock")
    def test_concurrent_sync_of_same_version_uploads_once(self):
        self.seed_entries([7])

        def upload(key, host, file_path, name):
            time.sleep(0.05)
            return {"fileName": "rh-shared"}

        upload_mock = self.run_sync_concurrently([7, 7], upload)
        self.assertEqual(upload_mock.call_count, 1)
        saved = json.loads((self.home / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["loras"]), 1)
        self.assertEqual(saved["loras"][0]["rhFileName"], "rh-shared")
        self.assertEqual(saved["loras"][0]["status"], "synced")


if __name__ == "__main__":
    unittest.main()
