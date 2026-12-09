#!/usr/bin/env python3
"""Offline tests for scripts/build_models_registry.py."""
from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import textwrap
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_models_registry as builder  # noqa: E402


def make_endpoint(endpoint="acme/text-to-image", **overrides):
    result = {
        "endpoint": endpoint,
        "title": "Test model",
        "task": "text-to-image",
        "outputType": "image",
        "category": "Images",
        "vendor": "acme",
        "description": "Generate an image",
        "params": [],
        "docUrl": "https://example.com/docs/model",
    }
    result.update(overrides)
    return result


def make_registry(endpoints=None):
    if endpoints is None:
        endpoints = [make_endpoint()]
    return {
        "version": 2,
        "builtAt": "2026-01-01T00:00:00+00:00",
        "source": "https://example.com/llms.txt",
        "total": len(endpoints),
        "endpoints": endpoints,
    }


class ParseParamTests(unittest.TestCase):
    def test_integer_enum_precedes_declared_number_type(self):
        param = builder.parse_param(
            "count", {"type": "integer", "enum": [1, 2, 1], "default": 1}, set())
        self.assertEqual(param["type"], "LIST")
        self.assertEqual(param["options"], ["1", "2"])
        self.assertEqual(param["default"], "1")

    def test_boolean_enum_uses_cli_literal_strings(self):
        param = builder.parse_param(
            "enabled", {"type": "boolean", "enum": [True, False, True],
                        "default": False}, set())
        self.assertEqual(param["type"], "LIST")
        self.assertEqual(param["options"], ["true", "false"])
        self.assertEqual(param["default"], "false")

    def test_string_enum_is_deduplicated_in_source_order(self):
        param = builder.parse_param(
            "mode", {"type": "string", "enum": ["fast", "slow", "fast"],
                     "default": "slow"}, set())
        self.assertEqual(param["options"], ["fast", "slow"])
        self.assertEqual(param["default"], "slow")

    def test_out_of_options_default_is_removed_with_context_warning(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            param = builder.parse_param(
                "quality", {"type": "string", "enum": ["High", "Low"],
                            "default": "high"}, {"quality"},
                endpoint="acme/image", doc_url="https://example.com/docs/image")
        self.assertNotIn("default", param)
        self.assertTrue(param["required"])
        warning = stderr.getvalue()
        self.assertIn("acme/image", warning)
        self.assertIn("quality", warning)
        self.assertIn("https://example.com/docs/image", warning)
        registry = make_registry([make_endpoint("acme/image", params=[param])])
        builder.validate_registry(registry)

    def test_non_array_enum_fails_instead_of_becoming_characters(self):
        with self.assertRaisesRegex(ValueError, "enum must be an array"):
            builder.parse_param("mode", {"type": "string", "enum": "fast"}, set())


class RegistryValidationTests(unittest.TestCase):
    def test_valid_registry(self):
        endpoint = make_endpoint(params=[{
            "key": "mode", "type": "LIST", "options": ["a", "b"],
            "default": "a", "required": True,
        }])
        self.assertIsNone(builder.validate_registry(make_registry([endpoint])))

    def test_structure_total_uniqueness_and_required_fields(self):
        cases = []
        registry = make_registry()
        registry["total"] = 2
        cases.append(("total", registry))
        registry = make_registry([make_endpoint(), make_endpoint()])
        cases.append(("duplicate endpoint", registry))
        registry = make_registry()
        del registry["endpoints"][0]["title"]
        cases.append(("missing title", registry))
        registry = make_registry()
        registry["endpoints"][0]["params"] = [
            {"key": "mode", "type": "STRING"},
            {"key": "mode", "type": "STRING"},
        ]
        cases.append(("duplicate parameter", registry))
        registry = make_registry()
        registry["total"] = True
        cases.append(("boolean total", registry))
        for name, invalid in cases:
            with self.subTest(name=name), self.assertRaises(ValueError):
                builder.validate_registry(invalid)
        with self.assertRaises(ValueError):
            builder.validate_registry([])

    def test_enum_and_default_semantics(self):
        invalid_params = [
            {"key": "mode", "type": "LIST", "options": []},
            {"key": "mode", "type": "LIST", "options": ["a", "a"]},
            {"key": "mode", "type": "LIST", "options": ["a", 2]},
            {"key": "mode", "type": "LIST", "options": ["a"], "default": 1},
            {"key": "mode", "type": "LIST", "options": ["a"], "default": "b"},
            {"key": "count", "type": "NUMBER", "default": True},
            {"key": "count", "type": "NUMBER", "default": float("nan")},
            {"key": "count", "type": "NUMBER", "default": float("inf")},
            {"key": "enabled", "type": "BOOL", "default": "true"},
        ]
        for param in invalid_params:
            with self.subTest(param=param), self.assertRaises(ValueError):
                builder.validate_registry(make_registry([make_endpoint(params=[param])]))

    def test_other_requires_explicit_review(self):
        reviewed = make_endpoint(
            "kling-v4/custom-element", task="other", outputType="other")
        builder.validate_registry(make_registry([reviewed]))
        unreviewed = make_endpoint("acme/mystery", task="other", outputType="other")
        with self.assertRaisesRegex(ValueError, "requires task/outputType review"):
            builder.validate_registry(make_registry([unreviewed]))

    def test_confirmed_task_and_output_overrides(self):
        expected = {
            "hitem3d-v3/image-to-3d": ("image-to-3d", "3d"),
            "hitem3d-v3/multi-image-to-3d": ("multi-image-to-3d", "3d"),
            "minimax/h3-image-highspeed/image-edit": ("image-to-image", "image"),
            "tripo/convert": ("3d-to-3d", "3d"),
        }
        for endpoint, (task, output_type) in expected.items():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(builder.EXPLICIT_TASK_OVERRIDE[endpoint], task)
                self.assertEqual(builder.OUTPUT_TYPE_BY_TASK[task], output_type)

    def test_committed_registry_has_valid_semantics(self):
        registry = json.loads((ROOT / "data" / "models.json").read_text(encoding="utf-8"))
        builder.validate_registry(registry)
        ids = [endpoint["endpoint"] for endpoint in registry["endpoints"]]
        self.assertEqual(len(ids), len(set(ids)))
        by_id = {endpoint["endpoint"]: endpoint for endpoint in registry["endpoints"]}
        self.assertEqual(by_id["hitem3d-v3/image-to-3d"]["task"], "image-to-3d")
        self.assertEqual(
            by_id["hitem3d-v3/multi-image-to-3d"]["task"], "multi-image-to-3d")
        self.assertEqual(
            by_id["minimax/h3-image-highspeed/image-edit"]["task"], "image-to-image")


class ParseEndpointTests(unittest.TestCase):
    def entry(self):
        return {
            "doc_path": "https://example.com/docs/model.md",
            "title": "Test model",
            "breadcrumb": "标准模型API > 图像生成与处理 > text-to-image",
            "blurb": "Generate an image",
        }

    def test_path_parameters_before_post_and_allof_local_refs(self):
        md = textwrap.dedent("""\
        ```yaml
        openapi: 3.0.1
        paths:
          /openapi/v2/acme/text-to-image:
            parameters:
              - name: pathOnly
                in: query
                schema:
                  type: string
            get:
              summary: wrong operation
            post:
              description: Generate an image
              requestBody:
                content:
                  application/json:
                    schema:
                      allOf:
                        - $ref: '#/components/schemas/BaseRequest'
                        - type: object
                          properties:
                            count:
                              $ref: '#/components/schemas/Count'
                          required: [count]
        components:
          schemas:
            BaseRequest:
              type: object
              properties:
                prompt:
                  type: string
                  maxLength: 100
                apiKey:
                  type: string
              required: [prompt]
            Count:
              type: integer
              enum: [1, 2, 2]
              default: 1
        ```
        """)
        with mock.patch.object(builder, "http_get", return_value=md.encode("utf-8")):
            endpoint = builder.parse_endpoint(self.entry())
        self.assertEqual(endpoint["endpoint"], "acme/text-to-image")
        self.assertEqual(endpoint["task"], "text-to-image")
        self.assertEqual(endpoint["outputType"], "image")
        params = {param["key"]: param for param in endpoint["params"]}
        self.assertEqual(set(params), {"prompt", "count"})
        self.assertTrue(params["prompt"]["required"])
        self.assertEqual(params["count"]["type"], "LIST")
        self.assertEqual(params["count"]["options"], ["1", "2"])
        self.assertEqual(params["count"]["default"], "1")
        self.assertTrue(params["count"]["required"])

    def test_x_apifox_ref_remains_supported(self):
        md = textwrap.dedent("""\
        ```yaml
        paths:
          /openapi/v2/acme/text-to-image:
            post:
              requestBody:
                content:
                  application/json:
                    schema:
                      type: object
                      x-apifox-refs:
                        request:
                          $ref: '#/components/schemas/Request'
        components:
          schemas:
            Request:
              type: object
              properties:
                prompt:
                  type: string
              required: [prompt]
        ```
        """)
        with mock.patch.object(builder, "http_get", return_value=md.encode("utf-8")):
            endpoint = builder.parse_endpoint(self.entry())
        self.assertEqual([param["key"] for param in endpoint["params"]], ["prompt"])

    def test_existing_schema_without_properties_is_an_explicit_failure(self):
        md = textwrap.dedent("""\
        ```yaml
        paths:
          /openapi/v2/acme/text-to-image:
            post:
              requestBody:
                content:
                  application/json:
                    schema:
                      type: object
        ```
        """)
        with mock.patch.object(builder, "http_get", return_value=md.encode("utf-8")):
            with self.assertRaisesRegex(ValueError, "no resolvable properties"):
                builder.parse_endpoint(self.entry())

    def test_missing_post_is_an_explicit_failure(self):
        md = textwrap.dedent("""\
        ```yaml
        paths:
          /openapi/v2/acme/text-to-image:
            parameters: []
            get:
              description: not the model submission operation
        ```
        """)
        with mock.patch.object(builder, "http_get", return_value=md.encode("utf-8")):
            with self.assertRaisesRegex(ValueError, "no POST operation"):
                builder.parse_endpoint(self.entry())


class UrlSanitizerTests(unittest.TestCase):
    def test_userinfo_query_and_fragment_credentials_are_removed(self):
        dirty = (
            "https://user:pass@example.com/files?token=abc&filename=a.png"
            "&X-Amz-Signature=signed&api_key=key&X-Amz-Date=date"
            "#/callback?access_token=fragment&state=ok"
        )
        clean = "https://example.com/files?filename=a.png#/callback?state=ok"
        self.assertEqual(builder.strip_authenticated_query(dirty), clean)
        self.assertEqual(builder.find_sensitive_urls(json.dumps({"url": dirty})), [dirty])
        self.assertEqual(builder.find_sensitive_urls(json.dumps({"url": clean})), [])

    def test_common_signature_keys_and_plain_fragments(self):
        dirty = (
            "https://example.com/file?AWSAccessKeyId=id&q-ak=ak&q-signature=sig"
            "&signature=signature&keep=1#token=abc&section=intro"
        )
        self.assertEqual(
            builder.strip_authenticated_query(dirty),
            "https://example.com/file?keep=1#section=intro")

    def test_non_sensitive_url_and_identity_id_are_preserved_exactly(self):
        url = (
            "https://example.com/view?filename=a%20b.png&type=input"
            "&identityId=resource-123&subfolder=#preview"
        )
        self.assertEqual(builder.strip_authenticated_query(url), url)
        self.assertEqual(builder.find_sensitive_urls(url), [])

    def test_sanitize_registry_and_final_scan_share_rules(self):
        registry = {"description": "download https://user:pw@example.com/a?token=secret&x=1"}
        cleaned = builder.sanitize_registry(registry)
        self.assertEqual(cleaned["description"], "download https://example.com/a?x=1")
        self.assertEqual(builder.find_sensitive_urls(json.dumps(cleaned)), [])


class EndpointChangeTests(unittest.TestCase):
    def test_454_to_1_removal_is_rejected_and_explicit_override_works(self):
        old = {"endpoints": [{"endpoint": f"model-{index}"} for index in range(454)]}
        new = {"endpoints": [{"endpoint": "model-0"}]}
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "allow-large-removal"):
                builder.check_endpoint_changes(old, new)
            added, removed = builder.check_endpoint_changes(
                old, new, allow_large_removal=True)
        self.assertEqual(added, set())
        self.assertEqual(len(removed), 453)

    def test_removal_threshold_and_added_ids(self):
        old = {"endpoints": [{"endpoint": f"model-{index}"} for index in range(454)]}
        keep_432 = {"endpoints": old["endpoints"][:432]}
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            added, removed = builder.check_endpoint_changes(old, keep_432)
        self.assertEqual(len(removed), 22)
        self.assertEqual(added, set())
        self.assertIn("22 removed", stderr.getvalue())
        keep_431 = {"endpoints": old["endpoints"][:431]}
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(ValueError):
                builder.check_endpoint_changes(old, keep_431)


if __name__ == "__main__":
    unittest.main()
