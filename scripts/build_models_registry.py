#!/usr/bin/env python3
"""Rebuild data/models.json from the official RunningHub API docs.

The RunningHub API reference is an Apifox project that publishes a plain-text
index (llms.txt) plus one Markdown page per endpoint containing an OpenAPI 3.0
YAML block. This script fetches the index, downloads every 标准模型 API page,
extracts each endpoint's path/params/defaults, and writes a compact registry.

Requirements: python3 + PyYAML (import yaml) + network access.
Run from anywhere:  python3 build_models_registry.py [--host www.runninghub.cn]

The registry is committed under data/ so that the skill itself never needs
PyYAML or network access to list models — rerun this script only when
RunningHub publishes new models.

If the rebuilt registry matches the existing output file (ignoring the
builtAt timestamp), the file is left untouched so that scheduled rebuilds
don't produce empty diffs.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:
    raise SystemExit("PyYAML is required: python3 -m pip install PyYAML") from None

DOC_INDEX = "/runninghub-api-doc-cn/llms.txt"

# Doc-tree sections that describe model (generation) endpoints. Everything
# else in the index (AI 应用, ComfyUI 工作流, 任务查询, 资源上传, 账户相关...)
# is a fixed platform API documented in references/api-reference.md.
MODEL_SECTIONS = ("模型API", "标准模型API")
ALLOWED_HOSTS = ("www.runninghub.cn", "www.runninghub.ai")

# Normalised query/fragment keys that carry credentials or make a URL
# self-authenticating. Deliberately do not include identityId: it identifies a
# resource but is not, by itself, proof of a credential.
SENSITIVE_QUERY_KEYS = {
    "access_token", "api_key", "apikey", "auth", "authorization", "auth_token",
    "awsaccesskeyid", "credential", "credentials", "googleaccessid", "id_token",
    "jwt", "key", "password", "passwd", "pwd", "q_ak", "q_signature",
    "refresh_token", "rh_comfy_auth", "rh_identify", "secret", "secret_key",
    "secretkey", "sig", "signature", "subscription_key", "token",
    "x_goog_credential", "x_goog_signature",
}
URL_RE = re.compile(r"https?://[^\s<>\"']+")
HTML_A_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*([\"'])([^\"']+)\1[^>]*>(.*?)</a>",
    re.I | re.S,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")

# The doc-tree breadcrumb (segment 3) is the authority for task naming; we
# only normalise case/merges here. Verify against llms.txt before editing:
#   grep -oP '^- (模型API|标准模型API) > [^[]+ \[' llms.txt
TASK_BY_BREADCRUMB = {
    "image-to-3D": "image-to-3d",
    "multi-image-to-3D": "multi-image-to-3d",
    "text-to-3D": "text-to-3d",
    "image-edit": "image-to-image",
    "image-to-image-flux": "image-to-image",
    "video-to-video": "video-edit",
    "speech": "text-to-speech",
    "music-generation": "text-to-music",
    "lyrics-generation": "text-to-lyrics",
    "song-extend": "audio-to-audio",
    "voice-clone": "audio-to-audio",
    "lip-sync": "lip-sync-video",
    "avatar-video": "digital-human",
    "upload-character": "video-tools",
    "short-play-video": "video-tools",
    "video-draft-enhance": "video-tools",
    "video-denoise": "video-tools",
    "video-fps-increase": "video-tools",
    "video-frame-interpolation": "video-tools",
    "video-subtitle-erase": "video-tools",
    "video-translate": "video-tools",
    "video-transition": "video-tools",
    "video-effects": "video-tools",
    "multi-image-to-world": "image-to-world",
}

# Endpoints the docs file under the catch-all section (2-segment breadcrumb),
# classified by hand from their titles. New entries in that section stay
# "other" and should be added here after checking their doc page.
EXPLICIT_TASK_OVERRIDE = {
    "arklin/video-super-resolution": "video-upscale",
    "bytedance/doubao-seed-icl-2.0": "text-to-speech",
    "bytedance/jimeng-seed3-tilesr/image-upscale": "image-upscale",
    "hitem3d-v3/image-to-3d": "image-to-3d",
    "hitem3d-v3/multi-image-to-3d": "multi-image-to-3d",
    "minimax/h3-image-highspeed/image-edit": "image-to-image",
    "minimax/h3-image-highspeed/text-to-image": "text-to-image",
    "minimax/h3-image/image-edit": "image-to-image",
    "minimax/h3-image/text-to-image": "text-to-image",
    "minimax/hailuo-h3/context-ir-image": "prompt-enhance",
    "minimax/hailuo-h3/context-ir-multimodal": "prompt-enhance",
    "minimax/hailuo-h3/context-ir-text": "prompt-enhance",
    "minimax/hailuo-h3/regeneration-image-to-video": "video-upscale",
    "minimax/hailuo-h3/regeneration-multimodal-to-video": "video-upscale",
    "minimax/hailuo-h3/regeneration-text-to-video": "video-upscale",
    "miora-3d/image-to-3d": "image-to-3d",
    "miora-3d/text-to-3d": "text-to-3d",
    "seedream-v5-flash/image-to-image": "image-to-image",
    "seedream-v5-flash/layer-decomposition": "image-layer-decomposition",
    "seedream-v5-flash/text-to-image": "text-to-image",
    "seedream-v5-pro/layer-decomposition": "image-layer-decomposition",
    "tripo-h/image-to-3d-v2.5": "image-to-3d",
    "tripo-h/image-to-3d-v3.0": "image-to-3d",
    "tripo-h/image-to-3d-v3.1": "image-to-3d",
    "tripo-h/multiview-to-3d-v2.5": "multi-image-to-3d",
    "tripo-h/multiview-to-3d-v3.0": "multi-image-to-3d",
    "tripo-h/multiview-to-3d-v3.1": "multi-image-to-3d",
    "tripo-h/text-to-3d-v2.5": "text-to-3d",
    "tripo-h/text-to-3d-v3.0": "text-to-3d",
    "tripo-h/text-to-3d-v3.1": "text-to-3d",
    "tripo-p/image-to-3d-P1": "image-to-3d",
    "tripo-p/image-to-3d-P2": "image-to-3d",
    "tripo-p/multiview-to-3d-P1": "multi-image-to-3d",
    "tripo-p/multiview-to-3d-P2": "multi-image-to-3d",
    "tripo-p/text-to-3d-P1": "text-to-3d",
    "tripo-p/text-to-3d-P2": "text-to-3d",
    "tripo/convert": "3d-to-3d",
    "tripo/image-to-splat": "image-to-3d",
    "tripo/mesh-complete": "3d-to-3d",
    "tripo/mesh-segment-v1.0": "3d-to-3d",
    "tripo/mesh-segment-v2.0": "3d-to-3d",
    "tripo/mesh-smartsegment": "3d-to-3d",
    "tripo/retopology-v1.0": "3d-to-3d",
    "tripo/retopology-v2.0": "3d-to-3d",
    "tripo/texture-v2.5": "3d-to-3d",
    "tripo/texture-v3.0": "3d-to-3d",
}

# These endpoints create reusable assets and return IDs (with an optional
# preview), rather than a generation result. Any other task=other endpoint is
# a validation error so CI catches new, unreviewed entries in that section.
INTENTIONAL_OTHER = {
    "bytedance/doubao-voice-clone",
    "kling-v4/custom-element",
    "kling-v4/custom-voice",
}

# Utility endpoints that are not generation models — dropped from the
# registry so `rh.py model <endpoint>` never offers them.
EXCLUDED_SUBTASKS = {"upload-file"}
EXCLUDED_ENDPOINTS = {"mureka-ai/files-upload"}

OUTPUT_TYPE_BY_TASK = {
    "text-to-video": "video", "image-to-video": "video", "start-end-to-video": "video",
    "reference-to-video": "video", "multimodal-video": "video", "video-edit": "video",
    "video-extend": "video", "video-upscale": "video", "video-tools": "video",
    "motion-control": "video", "digital-human": "video", "audio-to-video": "video",
    "lip-sync-video": "video", "text-to-world": "video", "image-to-world": "video",
    "video-to-world": "video",
    "text-to-image": "image", "image-to-image": "image", "image-upscale": "image",
    "image-tools": "image", "image-effects": "image", "reference-to-image": "image",
    "image-layer-decomposition": "image",
    "text-to-audio": "audio", "text-to-music": "audio", "audio-to-audio": "audio",
    "video-to-audio": "audio", "text-to-speech": "audio",
    "text-to-text": "text", "text-to-lyrics": "text", "prompt-enhance": "text",
    "image-to-text": "text", "video-to-text": "text",
    "text-to-3d": "3d", "image-to-3d": "3d", "multi-image-to-3d": "3d",
    "3d-to-3d": "3d",
}

PARAM_TYPES = {"NUMBER", "LIST", "BOOL", "ARRAY", "STRING", "FILE"}
ENDPOINT_FIELD_TYPES = {
    "endpoint": str,
    "title": str,
    "task": str,
    "outputType": str,
    "category": str,
    "vendor": str,
    "description": str,
    "params": list,
    "docUrl": str,
}


def http_get(url: str, timeout: int = 60, attempts: int = 3) -> bytes:
    """Retry only documentation GET requests, which have no external side effects."""
    req = urllib.request.Request(url, headers={"User-Agent": "runninghub-skill-builder/1.0"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise
            if attempt == attempts:
                raise
            time.sleep(attempt)
        except (urllib.error.URLError, TimeoutError):
            if attempt == attempts:
                raise
            time.sleep(attempt)
    raise RuntimeError("unreachable")


def _normalise_query_key(key: str) -> str:
    decoded = urllib.parse.unquote_plus(key)
    return re.sub(r"[-.\s]+", "_", decoded).lower()


def _is_sensitive_query_key(key: str) -> bool:
    normalised = _normalise_query_key(key)
    return normalised in SENSITIVE_QUERY_KEYS or normalised.startswith("x_amz_")


def _strip_sensitive_pairs(value: str) -> tuple[str, bool]:
    """Remove sensitive key/value pairs while preserving safe text verbatim."""
    parts = value.split("&")
    kept = [part for part in parts
            if not _is_sensitive_query_key(part.partition("=")[0])]
    return "&".join(kept), len(kept) != len(parts)


def _strip_sensitive_fragment(fragment: str) -> tuple[str, bool]:
    # OAuth fragments use #access_token=...; SPA routes commonly put their
    # query after a ? inside the fragment.
    prefix, separator, query = fragment.partition("?")
    if separator:
        cleaned, changed = _strip_sensitive_pairs(query)
        return prefix + (separator + cleaned if cleaned else ""), changed
    return _strip_sensitive_pairs(fragment)


def strip_authenticated_query(url: str) -> str:
    """Strip URL userinfo and credential query/fragment pairs.

    Safe keys, encoding, ordinary fragments, and non-sensitive URLs retain
    their original representation. The final registry scan uses this same
    function and treats any further change as a leaked credential.
    """
    parsed = urllib.parse.urlsplit(url)
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    query, query_changed = _strip_sensitive_pairs(parsed.query)
    fragment, fragment_changed = _strip_sensitive_fragment(parsed.fragment)
    userinfo_changed = netloc != parsed.netloc
    if not (userinfo_changed or query_changed or fragment_changed):
        return url
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, query, fragment))


def find_sensitive_urls(text: str) -> list[str]:
    """Return URLs that still contain data removed by the shared sanitizer."""
    return [match.group(0) for match in URL_RE.finditer(text)
            if strip_authenticated_query(match.group(0)) != match.group(0)]


def sanitize_text(value: str) -> str:
    """Drop URL credentials and HTML from doc text.

    Official blurbs sometimes append an <a> tag. Keep the link as plain text
    so model descriptions stay readable in `rh.py models --info`.
    """

    def anchor(match: re.Match) -> str:
        href = strip_authenticated_query(html.unescape(match.group(2).strip()))
        text = HTML_TAG_RE.sub("", html.unescape(match.group(3))).strip()
        if not text or text == href:
            return href
        return f"{text} {href}"

    if "<" in value and ">" in value:
        cleaned = HTML_A_RE.sub(anchor, value)
        cleaned = HTML_TAG_RE.sub("", cleaned)
        if cleaned != value:
            value = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return URL_RE.sub(lambda match: strip_authenticated_query(match.group(0)), value)


def sanitize_registry(value):
    """Remove unusable examples and URL credentials from registry data."""
    if isinstance(value, dict):
        cleaned = {k: sanitize_registry(v) for k, v in value.items()}
        if cleaned.get("type") in ("STRING", "FILE", "ARRAY"):
            cleaned.pop("default", None)
        return cleaned
    if isinstance(value, list):
        return [sanitize_registry(v) for v in value]
    if isinstance(value, str):
        return sanitize_text(value)
    return value


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_index(host: str) -> list[dict]:
    """Return [{path_in_doc, title, breadcrumb}] for model API pages."""
    text = http_get(f"https://{host}{DOC_INDEX}").decode("utf-8")
    entries = []
    for line in text.splitlines():
        m = re.match(r"^- (.+) \[([^\]]+)\]\((https://[^)]+?\.md)\)(?::\s*(.*))?$", line.strip())
        if not m:
            continue
        breadcrumb, title, url, blurb = m.group(1), m.group(2), m.group(3), m.group(4) or ""
        if not any(breadcrumb.startswith(s) or breadcrumb.startswith(f"标准{s}") for s in MODEL_SECTIONS):
            continue
        crumbs = [c.strip() for c in breadcrumb.split(">")]
        subtask = crumbs[2] if len(crumbs) > 2 else ""
        if subtask in EXCLUDED_SUBTASKS:
            continue
        entries.append({
            "doc_path": url,
            "title": title.strip(),
            "breadcrumb": breadcrumb,
            "blurb": blurb.strip(),
        })
    return entries


def extract_yaml_spec(md_text: str) -> dict | None:
    m = re.search(r"```yaml\s*\n(.*?)\n```", md_text, re.S)
    if not m:
        return None
    try:
        return yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return None


def _enum_string(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def parse_param(name: str, prop: dict, required: set[str], *,
                endpoint: str = "", doc_url: str = "") -> dict:
    p = {"key": name}
    t = prop.get("type", "")
    # Enum semantics take precedence over the declared scalar type. Numeric
    # and boolean enums are sent as their literal strings by the CLI.
    if "enum" in prop:
        p["type"] = "LIST"
    elif prop.get("format") == "binary":
        p["type"] = "FILE"
    elif t in ("integer", "number"):
        p["type"] = "NUMBER"
    elif t == "boolean":
        p["type"] = "BOOL"
    elif t == "array":
        p["type"] = "ARRAY"
    else:
        p["type"] = "STRING"
    if p["type"] == "LIST":
        raw_options = prop.get("enum")
        if not isinstance(raw_options, list):
            raise ValueError(f"parameter {name!r}: enum must be an array")
        options = []
        seen = set()
        for value in raw_options:
            option = _enum_string(value)
            if option not in seen:
                seen.add(option)
                options.append(option)
        p["options"] = options
        if "default" in prop and prop["default"] is not None:
            default = _enum_string(prop["default"])
            if default in options:
                p["default"] = default
            else:
                print(
                    f"WARNING: dropped default outside enum options: "
                    f"endpoint={endpoint or '<unknown>'} param={name} "
                    f"docUrl={doc_url or '<unknown>'} default={default!r}",
                    file=sys.stderr,
                )
    elif p["type"] in ("BOOL", "NUMBER") \
            and "default" in prop and prop["default"] is not None:
        p["default"] = prop["default"]
    if prop.get("items") and isinstance(prop["items"], dict) and prop["items"].get("type"):
        p["itemType"] = prop["items"]["type"]
    if "minLength" in prop:
        p["minLength"] = prop["minLength"]
    if "maxLength" in prop:
        p["maxLength"] = prop["maxLength"]
    if prop.get("description"):
        p["description"] = sanitize_text(str(prop["description"])[:300])
    if name in required:
        p["required"] = True
    return p


def _resolve_local_ref(ref: str, document: dict):
    if ref == "#":
        return document
    if not ref.startswith("#/"):
        raise ValueError(f"only local $ref values are supported: {ref!r}")
    node = document
    for raw_token in ref[2:].split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise ValueError(f"unresolvable local $ref: {ref!r}")
    return node


def _merge_schema(left: dict, right: dict) -> dict:
    """Merge allOf fragments without mutating the parsed OpenAPI document."""
    merged = dict(left)
    for key, value in right.items():
        if key == "properties" and isinstance(value, dict) \
                and isinstance(merged.get(key), dict):
            properties = dict(merged[key])
            for name, prop in value.items():
                if isinstance(properties.get(name), dict) and isinstance(prop, dict):
                    properties[name] = _merge_schema(properties[name], prop)
                else:
                    properties[name] = prop
            merged[key] = properties
        elif key == "required" and isinstance(value, list) \
                and isinstance(merged.get(key), list):
            merged[key] = list(dict.fromkeys([*merged[key], *value]))
        else:
            merged[key] = value
    return merged


def resolve_schema(schema: dict, document: dict, _seen=frozenset()) -> dict:
    """Resolve nested local refs and allOf fragments into one schema dict."""
    if not isinstance(schema, dict):
        raise ValueError("schema must be an object")
    ref = schema.get("$ref")
    if not ref and not schema.get("properties") and not schema.get("allOf"):
        apifox_refs = schema.get("x-apifox-refs")
        if isinstance(apifox_refs, dict) and apifox_refs:
            first = next(iter(apifox_refs.values()))
            if isinstance(first, dict):
                ref = first.get("$ref")
    merged = {}
    if ref:
        if not isinstance(ref, str) or ref in _seen:
            raise ValueError(f"cyclic or invalid local $ref: {ref!r}")
        target = _resolve_local_ref(ref, document)
        merged = _merge_schema(
            merged, resolve_schema(target, document, _seen | {ref}))
    all_of = schema.get("allOf", [])
    if not isinstance(all_of, list):
        raise ValueError("allOf must be an array")
    for fragment in all_of:
        merged = _merge_schema(merged, resolve_schema(fragment, document, _seen))
    local = {key: value for key, value in schema.items()
             if key not in ("$ref", "allOf", "x-apifox-refs")}
    return _merge_schema(merged, local)


def parse_endpoint(entry: dict) -> dict | None:
    md = http_get(entry["doc_path"]).decode("utf-8")
    spec = extract_yaml_spec(md)
    if not spec or not spec.get("paths"):
        return None
    path, ops = next(iter(spec["paths"].items()))
    if not isinstance(ops, dict) or not isinstance(ops.get("post"), dict):
        raise ValueError(f"{entry['doc_path']}: no POST operation")
    # Path-level parameters may precede post in the YAML mapping. Selecting
    # the first mapping value would mistake that list for the operation.
    op = ops["post"]
    crumbs = [c.strip() for c in entry["breadcrumb"].split(">")]
    # e.g. "标准模型API > 视频生成与处理 > image-to-video > Vidu > [标题]"
    # or   "标准模型API > 其他 [标题]" (catch-all, only 2 segments)
    category = crumbs[1] if len(crumbs) > 1 else ""
    subtask = crumbs[2] if len(crumbs) > 2 else ""
    vendor = crumbs[3] if len(crumbs) > 3 else ""
    ep_id = path.removeprefix("/openapi/v2/")
    if ep_id in EXCLUDED_ENDPOINTS or subtask in EXCLUDED_SUBTASKS:
        return {}
    doc_url = entry["doc_path"].removesuffix(".md")

    params = []
    missing = object()
    raw_schema = (op.get("requestBody", {}).get("content", {})
                  .get("application/json", {}).get("schema", missing))
    if raw_schema is not missing:
        schema = resolve_schema(raw_schema, spec)
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            raise ValueError(
                f"{entry['doc_path']}: request schema has no resolvable properties")
        raw_required = schema.get("required", [])
        if not isinstance(raw_required, list) \
                or not all(isinstance(name, str) for name in raw_required):
            raise ValueError(f"{entry['doc_path']}: schema required must be a string array")
        required = set(raw_required)
        for pname, raw_prop in props.items():
            if pname == "apiKey":  # auth lives in the header, not the body
                continue
            if not isinstance(pname, str):
                raise ValueError(f"{entry['doc_path']}: parameter key must be a string")
            prop = resolve_schema(raw_prop, spec)
            params.append(parse_param(
                pname, prop, required, endpoint=ep_id, doc_url=doc_url))

    task = EXPLICIT_TASK_OVERRIDE.get(ep_id) or TASK_BY_BREADCRUMB.get(subtask, subtask or "other")
    return {
        "endpoint": ep_id,
        "title": entry["title"],
        "task": task,
        "outputType": OUTPUT_TYPE_BY_TASK.get(task, "other"),
        "category": category,
        "vendor": vendor,
        "description": sanitize_text(entry["blurb"] or str(op.get("description") or "")[:400]),
        "params": params,
        "docUrl": doc_url,
    }


def validate_registry(registry: dict) -> None:
    """Raise ValueError when registry structure or parameter semantics drift."""
    if not isinstance(registry, dict):
        raise ValueError("invalid registry: top level must be an object")
    errors = []
    if type(registry.get("version")) is not int or registry["version"] != 2:
        errors.append("version must be integer 2")
    for field in ("builtAt", "source"):
        if not isinstance(registry.get(field), str) or not registry[field]:
            errors.append(f"{field} must be a non-empty string")
    total = registry.get("total")
    if type(total) is not int or total < 0:
        errors.append("total must be a non-negative integer")
    endpoints = registry.get("endpoints")
    if not isinstance(endpoints, list):
        raise ValueError("invalid registry: endpoints must be an array")
    if type(total) is int and total != len(endpoints):
        errors.append(f"total={total} but endpoints has {len(endpoints)} items")

    endpoint_ids = set()
    for index, endpoint in enumerate(endpoints):
        location = f"endpoints[{index}]"
        if not isinstance(endpoint, dict):
            errors.append(f"{location} must be an object")
            continue
        for field, expected_type in ENDPOINT_FIELD_TYPES.items():
            if field not in endpoint:
                errors.append(f"{location} missing {field}")
            elif not isinstance(endpoint[field], expected_type):
                errors.append(f"{location}.{field} has the wrong type")
        ep_id = endpoint.get("endpoint")
        if isinstance(ep_id, str):
            if not ep_id:
                errors.append(f"{location}.endpoint must not be empty")
            elif ep_id in endpoint_ids:
                errors.append(f"duplicate endpoint: {ep_id}")
            endpoint_ids.add(ep_id)
            location = f"endpoint {ep_id!r}"
        for field in ("title", "task", "outputType", "docUrl"):
            if isinstance(endpoint.get(field), str) and not endpoint[field]:
                errors.append(f"{location}.{field} must not be empty")

        task = endpoint.get("task")
        output_type = endpoint.get("outputType")
        if isinstance(task, str) and isinstance(output_type, str):
            if (task == "other" or output_type == "other") \
                    and ep_id not in INTENTIONAL_OTHER:
                errors.append(f"{location} requires task/outputType review")
            expected_output = OUTPUT_TYPE_BY_TASK.get(task)
            if expected_output and output_type != expected_output:
                errors.append(
                    f"{location}.outputType must be {expected_output!r} for task {task!r}")

        params = endpoint.get("params")
        if not isinstance(params, list):
            continue
        param_keys = set()
        for param_index, param in enumerate(params):
            param_location = f"{location}.params[{param_index}]"
            if not isinstance(param, dict):
                errors.append(f"{param_location} must be an object")
                continue
            key = param.get("key")
            param_type = param.get("type")
            if not isinstance(key, str) or not key:
                errors.append(f"{param_location}.key must be a non-empty string")
            else:
                param_location = f"{location} parameter {key!r}"
                if key in param_keys:
                    errors.append(f"{location} has duplicate parameter {key!r}")
                param_keys.add(key)
            if not isinstance(param_type, str) or param_type not in PARAM_TYPES:
                errors.append(f"{param_location} has invalid type {param_type!r}")
            if "required" in param and not isinstance(param["required"], bool):
                errors.append(f"{param_location}.required must be boolean")
            if "description" in param and not isinstance(param["description"], str):
                errors.append(f"{param_location}.description must be a string")
            if "itemType" in param and not isinstance(param["itemType"], str):
                errors.append(f"{param_location}.itemType must be a string")
            for field in ("minLength", "maxLength"):
                if field in param and (type(param[field]) is not int or param[field] < 0):
                    errors.append(f"{param_location}.{field} must be a non-negative integer")

            options = param.get("options")
            if param_type == "LIST":
                if not isinstance(options, list) or not options:
                    errors.append(f"{param_location}.options must be a non-empty array")
                elif not all(isinstance(option, str) for option in options):
                    errors.append(f"{param_location}.options must contain only strings")
                elif len(options) != len(set(options)):
                    errors.append(f"{param_location}.options contain duplicates")
            elif "options" in param:
                errors.append(f"{param_location} has options but is not LIST")

            if "default" in param:
                default = param["default"]
                if param_type == "LIST":
                    if not isinstance(default, str):
                        errors.append(f"{param_location}.default must be a string")
                    elif isinstance(options, list) and default not in options:
                        errors.append(f"{param_location}.default is not in options")
                elif param_type == "NUMBER" and (
                        isinstance(default, bool)
                        or not isinstance(default, (int, float))
                        or isinstance(default, float) and not math.isfinite(default)):
                    errors.append(f"{param_location}.default must be a finite number")
                elif param_type == "BOOL" and not isinstance(default, bool):
                    errors.append(f"{param_location}.default must be boolean")
                elif param_type in ("STRING", "FILE") and not isinstance(default, str):
                    errors.append(f"{param_location}.default must be a string")
                elif param_type == "ARRAY" and not isinstance(default, list):
                    errors.append(f"{param_location}.default must be an array")

    if errors:
        details = "\n".join(f"  - {error}" for error in errors)
        raise ValueError(f"invalid registry:\n{details}")


def _registry_endpoint_ids(registry) -> set[str]:
    if not isinstance(registry, dict) or not isinstance(registry.get("endpoints"), list):
        return set()
    return {endpoint["endpoint"] for endpoint in registry["endpoints"]
            if isinstance(endpoint, dict)
            and isinstance(endpoint.get("endpoint"), str) and endpoint["endpoint"]}


def check_endpoint_changes(old_registry, new_registry,
                           allow_large_removal: bool = False) -> tuple[set[str], set[str]]:
    """Print ID changes and reject an unexpectedly large documentation loss."""
    old_ids = _registry_endpoint_ids(old_registry)
    new_ids = _registry_endpoint_ids(new_registry)
    added = new_ids - old_ids
    removed = old_ids - new_ids
    print(f"endpoint changes: {len(added)} added, {len(removed)} removed", file=sys.stderr)
    for ep_id in sorted(added):
        print(f"  ADDED: {ep_id}", file=sys.stderr)
    for ep_id in sorted(removed):
        print(f"  REMOVED: {ep_id}", file=sys.stderr)
    removal_limit = max(10, len(old_ids) * 0.05)
    if old_ids and len(removed) > removal_limit:
        if not allow_large_removal:
            raise ValueError(
                f"refusing to remove {len(removed)} of {len(old_ids)} endpoints "
                f"(limit {removal_limit:g}); use --allow-large-removal to override")
        print(f"WARNING: large removal explicitly allowed ({len(removed)} endpoints)",
              file=sys.stderr)
    return added, removed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="www.runninghub.cn", choices=ALLOWED_HOSTS)
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data" / "models.json"))
    ap.add_argument("--workers", type=positive_int, default=16)
    ap.add_argument("--allow-partial", action="store_true",
                    help="write a registry even when some documentation pages fail")
    ap.add_argument("--allow-large-removal", action="store_true",
                    help="allow removal beyond max(10, 5%% of old endpoints)")
    args = ap.parse_args()

    entries = parse_index(args.host)
    print(f"index: {len(entries)} model API pages", file=sys.stderr)

    endpoints, failures = [], []
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(parse_endpoint, e): e for e in entries}
        for fut in cf.as_completed(futures):
            e = futures[fut]
            try:
                ep = fut.result()
                if ep is None:
                    failures.append(e["title"])
                elif ep:
                    endpoints.append(ep)
            except Exception as exc:  # noqa: BLE001
                failures.append(f'{e["title"]}: {exc}')

    endpoints.sort(key=lambda x: (x["task"], x["endpoint"]))
    if failures:
        print(f"failed pages: {len(failures)}", file=sys.stderr)
        for title in failures[:20]:
            print(f"  FAILED: {title}", file=sys.stderr)
        if not args.allow_partial:
            raise SystemExit("registry not replaced; rerun after the documentation fetch succeeds")
    if not endpoints:
        raise SystemExit("registry not replaced: no model endpoints were parsed")
    registry = sanitize_registry({
        "version": 2,
        "builtAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": f"https://{args.host}{DOC_INDEX}",
        "total": len(endpoints),
        "endpoints": endpoints,
    })
    try:
        validate_registry(registry)
    except ValueError as exc:
        raise SystemExit(f"registry not replaced: {exc}") from None
    encoded = json.dumps(registry, ensure_ascii=False, indent=1, allow_nan=False) + "\n"
    if find_sensitive_urls(encoded):
        raise SystemExit("registry not replaced: credential-bearing URL remained after sanitizing")
    out = Path(args.out).expanduser().resolve()
    try:
        existing = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        existing = None
    try:
        check_endpoint_changes(existing, registry, args.allow_large_removal)
    except ValueError as exc:
        raise SystemExit(f"registry not replaced: {exc}") from None
    if isinstance(existing, dict) and \
            {k: v for k, v in existing.items() if k != "builtAt"} == \
            {k: v for k, v in registry.items() if k != "builtAt"}:
        print(f"unchanged: {len(endpoints)} endpoints; keeping {out} "
              f"(builtAt {existing.get('builtAt')})", file=sys.stderr)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(encoded, encoding="utf-8")
        os.replace(temporary, out)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"wrote {args.out}: {len(endpoints)} endpoints, {len(failures)} failures", file=sys.stderr)


if __name__ == "__main__":
    main()
