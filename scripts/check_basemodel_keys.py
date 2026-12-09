#!/usr/bin/env python3
"""Compare data/basemodel_map.json keys with the RunningHub base model enum.

Polls POST /api/resource/baseModels on www.runninghub.cn and www.runninghub.ai
(anonymous endpoint, no API key) and diffs the returned enum against the
top-level keys of data/basemodel_map.json (keys starting with "_" such as
_meta are skipped). When both sites are queried their enums are compared to
each other as well; the file diff uses the union of the queried enums, so a
model offered on either site is never reported as "removed" by mistake.

Python 3.9+ standard library only.

Exit codes (the scheduled GitHub workflow depends on this contract):
  0  all sets in sync — stdout: "keys in sync (N)"
  1  drift found — stdout: one paste-ready line per difference
  2  network or parse failure — error on stderr, nothing on stdout
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
BASEMODEL_MAP_PATH = SCRIPT_DIR.parent / "data" / "basemodel_map.json"

ALL_HOSTS = ["www.runninghub.cn", "www.runninghub.ai"]
BASEMODELS_PATH = "/api/resource/baseModels"
REQUEST_TIMEOUT = 20
REQUEST_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1


def fetch_base_models(host: str) -> list[str]:
    """POST {} to one site and return its base model enum.

    Network failures, 429, and 5xx responses get three attempts with bounded
    linear backoff. Permanent HTTP errors and response parse errors do not
    retry. The dual-host union and diff behavior stays in main/diff_lines.
    """
    url = f"https://{host}{BASEMODELS_PATH}"
    req = urllib.request.Request(
        url, method="POST", data=b"{}",
        headers={"Content-Type": "application/json",
                 "User-Agent": "runninghub-skill/1.0"})
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                status = getattr(resp, "status", 200) or 200
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            retryable = e.code == 429 or e.code >= 500
            if retryable and attempt < REQUEST_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise RuntimeError(f"{host}: HTTP {e.code} from {url}") from e
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            if attempt < REQUEST_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise RuntimeError(f"{host}: network error: {e}") from e
        if status >= 400:
            retryable = status == 429 or status >= 500
            if retryable and attempt < REQUEST_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise RuntimeError(f"{host}: HTTP {status} from {url}")
        break
    else:
        raise RuntimeError(f"{host}: request failed after {REQUEST_ATTEMPTS} attempts")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{host}: non-JSON response: {text[:300]!r}") from e
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{host}: unexpected envelope: {text[:300]!r}")
    if parsed.get("code") not in (0, "0"):
        raise RuntimeError(f'{host}: API error {parsed.get("code")!r}: '
                           f'{parsed.get("msg")}')
    data = parsed.get("data")
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise RuntimeError(f"{host}: unexpected data payload: {text[:300]!r}")
    return data


def validate_basemodel_map(raw: dict) -> None:
    """Validate allow lists and lineage weights before using the mapping."""
    if not isinstance(raw, dict):
        raise ValueError("top-level JSON value must be an object")
    if "_meta" in raw and not isinstance(raw["_meta"], dict):
        raise ValueError("_meta must be an object")
    for key, entry in raw.items():
        if not isinstance(key, str):
            raise ValueError("base model keys must be strings")
        if key.startswith("_"):
            continue
        if not key:
            raise ValueError("base model keys must be non-empty strings")
        if not isinstance(entry, dict):
            raise ValueError(f"{key}: mapping entry must be an object")
        allow = entry.get("allow")
        if not isinstance(allow, list) \
                or not all(isinstance(value, str) and value for value in allow):
            raise ValueError(f"{key}: allow must be an array of non-empty strings")
        folded = [value.casefold() for value in allow]
        if len(folded) != len(set(folded)):
            raise ValueError(f"{key}: allow contains case-insensitive duplicates")
        if "note" in entry and not isinstance(entry["note"], str):
            raise ValueError(f"{key}: note must be a string")
        weight = entry.get("weight")
        if weight is None:
            continue
        if not isinstance(weight, dict):
            raise ValueError(f"{key}: weight must be an object")
        for base_model, value in weight.items():
            if base_model not in allow:
                raise ValueError(f"{key}: weight key {base_model!r} is not in allow")
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or value < 0:
                raise ValueError(f"{key}: weight for {base_model!r} must be finite and non-negative")


def load_file_keys() -> set[str]:
    """Read and validate the map, returning keys except "_"-prefixed metadata."""
    try:
        raw = json.loads(BASEMODEL_MAP_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"cannot read {BASEMODEL_MAP_PATH}: {e}") from e
    try:
        validate_basemodel_map(raw)
    except ValueError as e:
        raise RuntimeError(f"invalid {BASEMODEL_MAP_PATH}: {e}") from e
    return {key for key in raw if not key.startswith("_")}


def diff_lines(enums: dict[str, list[str]], file_keys: set[str]) -> list[str]:
    """Return one stdout line per difference; an empty list means in sync."""
    lines: list[str] = []
    platform: set[str] = set()
    for enum in enums.values():
        platform.update(enum)
    added = sorted(platform - file_keys)
    removed = sorted(file_keys - platform)
    if added:
        lines.append(f"added: {', '.join(added)}")
    if removed:
        lines.append(f"removed: {', '.join(removed)}")
    if len(enums) == 2:
        cn = set(enums["www.runninghub.cn"])
        ai = set(enums["www.runninghub.ai"])
        cn_only = sorted(cn - ai)
        ai_only = sorted(ai - cn)
        if cn_only or ai_only:
            lines.append(f"host mismatch: cn-only=[{', '.join(cn_only)}] "
                         f"ai-only=[{', '.join(ai_only)}]")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Diff data/basemodel_map.json keys against the RunningHub "
                    "base model enum (/api/resource/baseModels).")
    parser.add_argument("--host", choices=ALL_HOSTS,
                        help="check only this site (default: both)")
    args = parser.parse_args()
    hosts = [args.host] if args.host else ALL_HOSTS

    try:
        enums = {host: fetch_base_models(host) for host in hosts}
        file_keys = load_file_keys()
    except Exception as e:  # noqa: BLE001 — any failure here means exit code 2
        print(f"check failed: {e}", file=sys.stderr)
        return 2

    lines = diff_lines(enums, file_keys)
    if not lines:
        print(f"keys in sync ({len(file_keys)})")
        return 0
    for line in lines:
        print(line)
    return 1


if __name__ == "__main__":
    sys.exit(main())
