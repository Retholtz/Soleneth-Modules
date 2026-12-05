#!/usr/bin/env python3
"""Validate Tier 1 declarative modules and optional sandboxed HTML panels."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULES_DIR = REPO_ROOT / "modules"

MODULE_FILENAME = "module.json"
PANEL_FILENAME = "panel.html"
COMPANION_FILENAME = "companion.html"
ALLOWED_FILES = {MODULE_FILENAME, PANEL_FILENAME, COMPANION_FILENAME}

MAX_MODULE_BYTES = 2 * 1024 * 1024  # 2 MB (matches ModuleManager)
MAX_PANEL_BYTES = 1 * 1024 * 1024   # 1 MB (matches Desktop & Companion loaders)
MAX_PANEL_LABEL_LEN = 24

SNAKE_CASE_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
URL_RE = re.compile(r"(?i)\b(?:https?|file)://[^\s\"'<>]+")

FORBIDDEN_KEYS = {
    "copilot_log",
    "callsign",
    "api_key",
    "gemini_api_key",
    "openai_api_key",
    "token_vault",
    "secret_key",
}

SENSITIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Windows user path", re.compile(r"(?i)[a-z]:\\+users\\+")),
    ("macOS/Linux home path", re.compile(r"(?:/Users/|/home/)[^/\s\"']+/")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z\-_]{30,}")),
    ("GitHub token", re.compile(r"(?:ghp_[0-9A-Za-z]{30,}|github_pat_[0-9A-Za-z_]{20,})")),
    ("Bearer/API secret", re.compile(r"\bsk-[0-9A-Za-z]{20,}\b")),
]

PANEL_FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("external src/href/action URL", re.compile(r"(?i)\b(?:src|href|action)\s*=\s*[\"']\s*https?://")),
    ("external CSS url()", re.compile(r"(?i)url\(\s*[\"']?\s*https?://")),
    ("fetch() network call", re.compile(r"\bfetch\s*\(")),
    ("XMLHttpRequest usage", re.compile(r"\bXMLHttpRequest\b")),
    ("WebSocket usage", re.compile(r"\bWebSocket\b")),
    ("EventSource usage", re.compile(r"\bEventSource\b")),
    ("sendBeacon usage", re.compile(r"\bsendBeacon\s*\(")),
    ("window.open() popup", re.compile(r"\bwindow\.open\s*\(")),
    ("pywebview bridge access", re.compile(r"(?i)\bpywebview\b")),
    ("allow-same-origin directive", re.compile(r"(?i)\ballow-same-origin\b")),
]

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def extract_module_id(data: dict[str, Any]) -> str:
    return str(
        data.get("module_id") or data.get("id") or data.get("game_id") or ""
    ).strip()


def extract_module_name(data: dict[str, Any]) -> str:
    return str(data.get("display_name") or data.get("name") or "").strip()


def extract_process_names(data: dict[str, Any]) -> list[str]:
    candidates = (
        data.get("process_names")
        or data.get("executables")
        or (data.get("detection") or {}).get("process_names")
        or []
    )
    if isinstance(candidates, str):
        candidates = [candidates]
    if not isinstance(candidates, list):
        return []
    return [str(p).strip() for p in candidates if str(p).strip()]


def walk_json_checks(obj: Any, path: str, errors: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_lower = str(key).lower()
            if key_lower in FORBIDDEN_KEYS:
                errors.append(f"{path}.{key}: forbidden personal/secret key '{key}'")
            walk_json_checks(value, f"{path}.{key}", errors)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            walk_json_checks(item, f"{path}[{idx}]", errors)
    elif isinstance(obj, str):
        for label, pattern in SENSITIVE_PATTERNS:
            if pattern.search(obj):
                errors.append(f"{path}: possible {label} detected")

        for match in URL_RE.findall(obj):
            parsed = urlparse(match)
            scheme = parsed.scheme.lower()
            host = (parsed.hostname or "").lower()
            if scheme == "file":
                errors.append(f"{path}: local file:// URL is not allowed ({match})")
            elif scheme == "http" and host not in LOCAL_HOSTS:
                errors.append(
                    f"{path}: non-HTTPS external URL is not allowed ({match}); "
                    "only localhost/127.0.0.1 may use http://"
                )


def validate_module_json(file_path: Path, expected_id: str) -> tuple[str | None, list[str]]:
    errors: list[str] = []
    rel = file_path.relative_to(REPO_ROOT).as_posix()

    size = file_path.stat().st_size
    if size == 0:
        return None, [f"{rel}: file is empty"]
    if size > MAX_MODULE_BYTES:
        return None, [f"{rel}: exceeds 2 MB limit ({size:,} bytes)"]

    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"{rel}: invalid UTF-8 JSON ({exc})"]

    if not isinstance(data, dict):
        return None, [f"{rel}: top-level JSON value must be an object"]

    module_id = extract_module_id(data)
    if not module_id:
        errors.append(f"{rel}: missing required 'module_id' (or 'id') field")
    elif module_id != expected_id:
        errors.append(
            f"{rel}: module_id '{module_id}' must match folder name '{expected_id}'"
        )

    if not extract_module_name(data):
        errors.append(f"{rel}: missing required non-empty 'display_name' (or 'name')")

    for field in ("author", "description"):
        val = str(data.get(field) or "").strip()
        if not val:
            errors.append(f"{rel}: missing required non-empty string '{field}'")

    version = str(data.get("version") or "").strip()
    if not version:
        errors.append(f"{rel}: missing required 'version' (e.g. '1.0.0')")
    elif not SEMVER_RE.match(version):
        errors.append(
            f"{rel}: version '{version}' must follow Semantic Versioning (MAJOR.MINOR.PATCH)"
        )

    for label_field in ("panel_label", "companion_panel_label"):
        if label_field in data and data[label_field] is not None:
            if not isinstance(data[label_field], str) or not data[label_field].strip():
                errors.append(f"{rel}: '{label_field}' must be a non-empty string")
            elif len(data[label_field].strip()) > MAX_PANEL_LABEL_LEN:
                errors.append(
                    f"{rel}: '{label_field}' exceeds {MAX_PANEL_LABEL_LEN} characters"
                )

    if not extract_process_names(data):
        errors.append(
            f"{rel}: missing 'executables' or 'process_names' (must list at least one game executable)"
        )

    walk_json_checks(data, rel, errors)
    return module_id or expected_id, errors


def validate_html_panel(file_path: Path) -> list[str]:
    errors: list[str] = []
    rel = file_path.relative_to(REPO_ROOT).as_posix()

    size = file_path.stat().st_size
    if size == 0:
        return [f"{rel}: panel file is empty"]
    if size > MAX_PANEL_BYTES:
        return [f"{rel}: panel exceeds 1 MB limit ({size:,} bytes)"]

    try:
        html = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return [f"{rel}: invalid UTF-8 encoding ({exc})"]

    for label, pattern in SENSITIVE_PATTERNS:
        if pattern.search(html):
            errors.append(f"{rel}: possible {label} detected")

    for label, pattern in PANEL_FORBIDDEN_PATTERNS:
        if pattern.search(html):
            errors.append(
                f"{rel}: disallowed {label} (panels must be self-contained for sandbox CSP)"
            )

    return errors


def main() -> int:
    if not MODULES_DIR.exists():
        print(f"ERROR: Missing directory: {MODULES_DIR}", file=sys.stderr)
        return 1

    all_errors: list[str] = []
    seen_ids: dict[str, str] = {}
    module_count = 0
    desktop_panel_count = 0
    companion_panel_count = 0

    for entry in sorted(MODULES_DIR.iterdir()):
        if entry.name.startswith("."):
            continue

        rel_entry = entry.relative_to(REPO_ROOT).as_posix()
        if not entry.is_dir():
            all_errors.append(
                f"{rel_entry}: loose files are not allowed in modules/; "
                f"place each game inside modules/<game_id>/{MODULE_FILENAME}"
            )
            continue

        folder_id = entry.name
        if not SNAKE_CASE_RE.match(folder_id):
            all_errors.append(
                f"{rel_entry}: folder name '{folder_id}' must be lowercase snake_case"
            )

        for child in sorted(entry.iterdir()):
            if child.name.startswith("."):
                continue
            rel_child = child.relative_to(REPO_ROOT).as_posix()
            if child.is_dir():
                all_errors.append(
                    f"{rel_child}: nested subdirectories are not allowed inside {rel_entry}/"
                )
            elif child.name not in ALLOWED_FILES:
                all_errors.append(
                    f"{rel_child}: unsupported file '{child.name}'; "
                    f"allowed files are: {', '.join(sorted(ALLOWED_FILES))}"
                )

        module_json = entry / MODULE_FILENAME
        if not module_json.is_file():
            all_errors.append(f"{rel_entry}: missing required '{MODULE_FILENAME}'")
            continue

        module_count += 1
        mod_id, errs = validate_module_json(module_json, folder_id)
        all_errors.extend(errs)
        if mod_id:
            if mod_id in seen_ids:
                all_errors.append(
                    f"{rel_entry}: duplicate module_id '{mod_id}' (already defined in {seen_ids[mod_id]})"
                )
            seen_ids[mod_id] = rel_entry

        desktop_panel = entry / PANEL_FILENAME
        if desktop_panel.is_file():
            desktop_panel_count += 1
            all_errors.extend(validate_html_panel(desktop_panel))

        companion_panel = entry / COMPANION_FILENAME
        if companion_panel.is_file():
            companion_panel_count += 1
            all_errors.extend(validate_html_panel(companion_panel))

    if module_count == 0:
        print("WARNING: No module folders found in modules/.")

    if all_errors:
        print("Module validation FAILED:\n", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        f"OK: Validated {module_count} module(s), {desktop_panel_count} desktop panel(s), "
        f"and {companion_panel_count} companion panel(s) cleanly."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())