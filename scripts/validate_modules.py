#!/usr/bin/env python3
"""Validate Tier 1 declarative modules, HTML panels, and signed first-party extensions."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULES_DIR = REPO_ROOT / "modules"

OFFICIAL_PUBLIC_KEY_B64 = "nT55d1N3glNDCj/HGS4QciGaMcRVgSa13tuf5vOQn5A="
OFFICIAL_KEY_PLACEHOLDER = "REPLACE_WITH_PUBLIC_KEY_FROM_INIT_KEY"

MODULE_FILENAME = "module.json"
PANEL_FILENAME = "panel.html"
COMPANION_FILENAME = "companion.html"
EXTENSION_SIG_FILENAME = "extension.sig.json"
ALLOWED_FILES = {MODULE_FILENAME, PANEL_FILENAME, COMPANION_FILENAME}
ALLOWED_EXTENSION_ROOT_FILES = ALLOWED_FILES | {EXTENSION_SIG_FILENAME}
FORBIDDEN_BINARY_EXTENSIONS = {".pyc", ".pyd", ".dll", ".exe"}
EXTENSION_POLICY_NOTE = (
    "Python (.py) extensions must be signed by the Soleneth maintainer; "
    "community PRs are Tier 1 (module.json, panel.html, companion.html) only."
)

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


def _load_official_public_key() -> tuple[Ed25519PublicKey | None, str | None]:
    raw_b64 = (OFFICIAL_PUBLIC_KEY_B64 or "").strip()
    if not raw_b64 or raw_b64 == OFFICIAL_KEY_PLACEHOLDER:
        return (
            None,
            "OFFICIAL_PUBLIC_KEY_B64 is not configured (still empty or placeholder); "
            "cannot verify signed Python extensions",
        )
    try:
        raw_bytes = base64.b64decode(raw_b64, validate=True)
        if len(raw_bytes) != 32:
            return (
                None,
                f"OFFICIAL_PUBLIC_KEY_B64 must decode to 32 raw bytes (got {len(raw_bytes)})",
            )
        return Ed25519PublicKey.from_public_bytes(raw_bytes), None
    except (binascii.Error, ValueError) as exc:
        return None, f"OFFICIAL_PUBLIC_KEY_B64 is invalid: {exc}"


def _is_safe_relative_py_path(rel_path: str) -> bool:
    if not isinstance(rel_path, str) or not rel_path:
        return False
    if "\\" in rel_path or rel_path.startswith("/"):
        return False
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or posix.as_posix() != rel_path:
        return False
    if any(part in ("", ".", "..", "__pycache__") for part in posix.parts):
        return False
    return rel_path.endswith(".py")


def find_forbidden_artifacts(module_dir: Path) -> list[str]:
    """Reject __pycache__ directories and .pyc/.pyd/.dll/.exe files inside module_dir."""
    errors: list[str] = []
    for path in sorted(module_dir.rglob("*")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if path.is_dir() and path.name == "__pycache__":
            errors.append(f"{rel}: '__pycache__' directories are not allowed inside modules/")
        elif path.is_file() and path.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
            errors.append(
                f"{rel}: forbidden compiled/binary file '{path.suffix}' inside modules/"
            )
    return errors


def discover_python_files(module_dir: Path) -> dict[str, Path]:
    """Return {posix_rel_path: Path} for all *.py files under module_dir (excluding __pycache__)."""
    found: dict[str, Path] = {}
    for path in sorted(module_dir.rglob("*.py")):
        if not path.is_file():
            continue
        rel_obj = path.relative_to(module_dir)
        if "__pycache__" in rel_obj.parts or path.suffix != ".py":
            continue
        found[rel_obj.as_posix()] = path
    return dict(sorted(found.items()))


def validate_signed_extension(
    module_dir: Path, folder_id: str, py_files: dict[str, Path]
) -> list[str]:
    """Validate extension.sig.json, file parity, SHA-256 digests, and Ed25519 signature."""
    errors: list[str] = []
    rel_dir = module_dir.relative_to(REPO_ROOT).as_posix()
    sig_path = module_dir / EXTENSION_SIG_FILENAME
    rel_sig = sig_path.relative_to(REPO_ROOT).as_posix()

    if not sig_path.is_file():
        return [
            f"{rel_dir}: unsigned .py file(s) detected without '{EXTENSION_SIG_FILENAME}'. "
            f"{EXTENSION_POLICY_NOTE}"
        ]

    public_key, key_err = _load_official_public_key()
    if key_err is not None or public_key is None:
        return [f"{rel_sig}: {key_err}. {EXTENSION_POLICY_NOTE}"]

    try:
        sig_data = json.loads(sig_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{rel_sig}: invalid UTF-8 JSON ({exc}). {EXTENSION_POLICY_NOTE}"]

    if not isinstance(sig_data, dict):
        return [f"{rel_sig}: top-level JSON value must be an object. {EXTENSION_POLICY_NOTE}"]

    schema_version = sig_data.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        errors.append(f"{rel_sig}: 'schema_version' must be 1")

    if sig_data.get("algorithm") != "ed25519":
        errors.append(f"{rel_sig}: 'algorithm' must be 'ed25519'")

    sig_module_id = sig_data.get("module_id")
    if sig_module_id != folder_id:
        errors.append(
            f"{rel_sig}: module_id '{sig_module_id}' must match folder name '{folder_id}'"
        )

    files_map = sig_data.get("files")
    if not isinstance(files_map, dict) or not files_map:
        errors.append(f"{rel_sig}: 'files' must be a non-empty object mapping .py paths to SHA-256 digests")
        return errors

    module_root_resolved = module_dir.resolve()
    valid_manifest_files: dict[str, str] = {}
    for rel_py, expected_digest in files_map.items():
        if not _is_safe_relative_py_path(rel_py):
            errors.append(f"{rel_sig}: invalid or unsafe file path in 'files': {rel_py!r}")
            continue
        candidate = (module_dir / rel_py).resolve()
        if not candidate.is_relative_to(module_root_resolved):
            errors.append(f"{rel_sig}: path traversal detected for '{rel_py}'")
            continue
        if not isinstance(expected_digest, str) or not expected_digest:
            errors.append(f"{rel_sig}: missing SHA-256 hex digest for '{rel_py}'")
            continue
        valid_manifest_files[rel_py] = expected_digest

    disk_set = set(py_files.keys())
    manifest_set = set(valid_manifest_files.keys())

    for extra_disk in sorted(disk_set - manifest_set):
        errors.append(
            f"{rel_dir}/{extra_disk}: unsigned .py file is not listed in {EXTENSION_SIG_FILENAME}"
        )

    for missing_disk in sorted(manifest_set - disk_set):
        errors.append(
            f"{rel_sig}: listed file '{missing_disk}' does not exist in {rel_dir}/"
        )

    for rel_py in sorted(disk_set & manifest_set):
        actual_digest = hashlib.sha256(py_files[rel_py].read_bytes()).hexdigest()
        expected_digest = valid_manifest_files[rel_py]
        if actual_digest != expected_digest:
            errors.append(
                f"{rel_dir}/{rel_py}: SHA-256 mismatch "
                f"(expected {expected_digest}, got {actual_digest})"
            )

    signature_b64 = sig_data.get("signature")
    if not isinstance(signature_b64, str) or not signature_b64.strip():
        errors.append(f"{rel_sig}: missing 'signature' field")
    elif not errors:
        payload = {
            "schema_version": sig_data["schema_version"],
            "module_id": sig_data["module_id"],
            "algorithm": sig_data["algorithm"],
            "files": files_map,
        }
        canonical_bytes = json.dumps(
            payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        try:
            signature_bytes = base64.b64decode(signature_b64, validate=True)
            public_key.verify(signature_bytes, canonical_bytes)
        except (binascii.Error, ValueError, InvalidSignature):
            errors.append(f"{rel_sig}: Ed25519 signature verification failed")

    if errors:
        errors.append(f"{rel_dir}: {EXTENSION_POLICY_NOTE}")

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
    signed_extension_count = 0

    for entry in sorted(MODULES_DIR.iterdir()):
        if entry.name == "__pycache__":
            rel_entry = entry.relative_to(REPO_ROOT).as_posix()
            all_errors.append(
                f"{rel_entry}: '__pycache__' directories are not allowed inside modules/"
            )
            continue
        if entry.name.startswith("."):
            continue

        rel_entry = entry.relative_to(REPO_ROOT).as_posix()
        if not entry.is_dir():
            if entry.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                all_errors.append(
                    f"{rel_entry}: forbidden compiled/binary file '{entry.suffix}' inside modules/"
                )
            else:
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

        all_errors.extend(find_forbidden_artifacts(entry))
        py_files = discover_python_files(entry)
        has_sig_file = (entry / EXTENSION_SIG_FILENAME).exists()
        is_extension_module = bool(py_files) or has_sig_file

        if is_extension_module:
            for item in sorted(entry.rglob("*")):
                rel_from_mod = item.relative_to(entry)
                if any(part.startswith(".") for part in rel_from_mod.parts):
                    continue
                if item.is_dir():
                    continue
                if "__pycache__" in rel_from_mod.parts:
                    continue
                if item.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                    continue
                rel_item = item.relative_to(REPO_ROOT).as_posix()
                if item.parent == entry:
                    if item.name not in ALLOWED_EXTENSION_ROOT_FILES and item.suffix != ".py":
                        all_errors.append(
                            f"{rel_item}: unsupported file '{item.name}' in extension module"
                        )
                elif item.suffix != ".py":
                    all_errors.append(
                        f"{rel_item}: only .py files are allowed in subdirectories of an extension module"
                    )
        else:
            for child in sorted(entry.iterdir()):
                if child.name.startswith("."):
                    continue
                rel_child = child.relative_to(REPO_ROOT).as_posix()
                if child.is_dir():
                    if child.name != "__pycache__":
                        all_errors.append(
                            f"{rel_child}: nested subdirectories are not allowed inside {rel_entry}/"
                        )
                elif child.name not in ALLOWED_FILES:
                    if child.suffix.lower() not in FORBIDDEN_BINARY_EXTENSIONS:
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

        if is_extension_module:
            ext_errs = validate_signed_extension(entry, folder_id, py_files)
            all_errors.extend(ext_errs)
            if not ext_errs:
                signed_extension_count += 1

    if module_count == 0:
        print("WARNING: No module folders found in modules/.")

    if all_errors:
        print("Module validation FAILED:\n", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        f"OK: Validated {module_count} module(s), {desktop_panel_count} desktop panel(s), "
        f"{companion_panel_count} companion panel(s), and {signed_extension_count} signed extension(s) cleanly."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())