#!/usr/bin/env python3
"""Validate Tier 1 declarative modules, HTML panels, manifest integrity, and signed first-party extensions."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import re
import subprocess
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

OFFICIAL_AUTHOR_ID = "soleneth"
OFFICIAL_GITHUB_ACTORS = frozenset({"retholtz"})
RESERVED_AUTHOR_IDS = frozenset(
    {
        "soleneth",
        "official",
        "soleneth_official",
        "soleneth_team",
        "soleneth_dev",
        "soleneth_admin",
        "retholtz",
        "admin",
        "staff",
        "moderator",
        "system",
    }
)
RESERVED_AUTHOR_DISPLAY_RE = re.compile(r"\b(?:soleneth|retholtz)\b", re.IGNORECASE)
RESERVED_AUTHOR_DISPLAY_EXACT = frozenset({"official", "admin", "staff", "system"})

MODULE_FILENAME = "module.json"
PANEL_FILENAME = "panel.html"
COMPANION_FILENAME = "companion.html"
HUD_FILENAME = "hud.html"
EXTENSION_SIG_FILENAME = "extension.sig.json"
SOUNDPACKS_DIRNAME = "soundpacks"
ALLOWED_FILES = {MODULE_FILENAME, PANEL_FILENAME, COMPANION_FILENAME, HUD_FILENAME}
ALLOWED_EXTENSION_ROOT_FILES = ALLOWED_FILES | {EXTENSION_SIG_FILENAME}
FORBIDDEN_BINARY_EXTENSIONS = {".pyc", ".pyd", ".dll", ".exe"}
EXTERNAL_STRICT_BINARY_EXTENSIONS = {".pyd", ".dll", ".exe"}
EXTENSION_POLICY_NOTE = (
    "Python (.py) extensions must be signed by the Soleneth maintainer; "
    "community PRs are Tier 1 (module.json, panel.html, companion.html) only."
)

MAX_MODULE_BYTES = 2 * 1024 * 1024  # 2 MB (matches ModuleManager)
MAX_PANEL_BYTES = 1 * 1024 * 1024   # 1 MB (matches Desktop & Companion loaders)
MAX_PANEL_LABEL_LEN = 24
MAX_SOUND_PACK_ZIP_BYTES = 50 * 1024 * 1024  # 50 MB (matches ModuleManager)

SOUND_PACK_SUBDIR_RE = re.compile(r"^[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*$")
SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SOUND_PACK_ALLOWED_HOSTS = frozenset({"github.com", "raw.githubusercontent.com"})
AUDIO_ARCHIVE_EXTENSIONS = frozenset({".opus", ".ogg", ".mp3", ".wav", ".flac", ".zip"})

SNAKE_CASE_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
PREFIXED_TRIGGER_ID_RE = re.compile(r"^[a-z0-9]+_[a-z0-9_]+$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
URL_RE = re.compile(r"(?i)\b(?:https?|file)://[^\s\"'<>]+")

PANE_ID_RE = re.compile(r"""\bid\s*=\s*["']pane-([A-Za-z0-9_-]+)["']""")
DATA_TAB_RE = re.compile(r"""\bdata-(?:sub)?tab\s*=\s*["']([A-Za-z0-9_-]+)["']""")
TAB_ALIASES_BLOCK_RE = re.compile(r"\bTAB_ALIASES\s*=\s*\{([^}]*)\}", re.DOTALL)
TAB_ALIAS_ENTRY_RE = re.compile(
    r"""(?:["']([A-Za-z0-9_ -]+)["']|([A-Za-z0-9_-]+))\s*:\s*["']([A-Za-z0-9_-]+)["']"""
)

KNOWN_TRIGGER_ACTION_TYPES = {
    "keybind",
    "key_sequence",
    "sequence",
    "macro",
    "speak",
    "trade_check",
    "ui_align_sweep",
    "vr_hud_preset",
    "panel_switch_tab",
}

KNOWN_STEP_ACTIONS = {
    "trigger_bind",
    "keybind",
    "click",
    "wait",
    "ui_task",
    "key",
    "press",
    "speak",
    "sequence",
    "macro",
    "vr_hud_preset",
    "panel_switch_tab",
}

# List collections in module.json whose entries carry unique entity/rule IDs.
# Note: telemetry.poi_trackers is intentionally omitted because multiple event-group
# definitions can share the same tracker ID (e.g., "fleet_carrier").
UNIQUE_ID_COLLECTIONS: list[tuple[tuple[str, ...], str]] = [
    (("default_triggers",), "id"),
    (("default_character_roster",), "id"),
    (("default_pois",), "id"),
    (("profile_toggles",), "key"),
    (("ship_pets", "pets"), "id"),
    (("trigger_events",), "event"),
    (("companion_tabs",), "id"),
    (("companion_quick_controls",), "id"),
    (("telemetry", "project_trackers"), "id"),
    (("telemetry", "state_rules"), "state"),
]

CASE_INSENSITIVE_DICT_SECTIONS: tuple[tuple[str, ...], ...] = (
    ("default_vr_presets",),
    ("sequences",),
    ("intel_endpoints",),
    ("binds_scanner", "actions"),
    ("telemetry", "alert_rules"),
    ("sound_packs",),
)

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


def _display_path(path: Path) -> str:
    """Format path relative to REPO_ROOT when inside repo, otherwise POSIX path."""
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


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


def _loads_checking_duplicate_keys(raw_text: str) -> tuple[Any, list[str]]:
    dup_keys: list[str] = []

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        seen: set[str] = set()
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in seen and k not in dup_keys:
                dup_keys.append(k)
            seen.add(k)
            out[k] = v
        return out

    parsed = json.loads(raw_text, object_pairs_hook=_pairs_hook)
    return parsed, dup_keys


def _get_nested(data: dict[str, Any], path_parts: tuple[str, ...]) -> Any:
    curr: Any = data
    for part in path_parts:
        if not isinstance(curr, dict):
            return None
        curr = curr.get(part)
    return curr


def check_duplicate_ids(
    data: dict[str, Any], mod_label: str, raw_dup_keys: list[str]
) -> list[str]:
    """Check for duplicate JSON keys and duplicate IDs within manifest collections."""
    errors: list[str] = []

    for dup_key in raw_dup_keys:
        errors.append(f"{mod_label}: module.json contains duplicate JSON key '{dup_key}'")

    for path_parts, id_field in UNIQUE_ID_COLLECTIONS:
        collection = _get_nested(data, path_parts)
        if collection is None:
            continue
        col_path = ".".join(path_parts)
        if not isinstance(collection, list):
            errors.append(f"{mod_label}: '{col_path}' must be a JSON array")
            continue

        seen: dict[str, int] = {}
        for idx, item in enumerate(collection):
            if not isinstance(item, dict):
                errors.append(f"{mod_label}: '{col_path}[{idx}]' must be an object")
                continue
            raw_id = item.get(id_field)
            if isinstance(raw_id, str) and raw_id.strip():
                norm_id = raw_id.strip()
                if norm_id in seen:
                    errors.append(
                        f"{mod_label}: duplicate {id_field} '{norm_id}' in '{col_path}' "
                        f"(indices {seen[norm_id]} and {idx})"
                    )
                else:
                    seen[norm_id] = idx

    for path_parts in CASE_INSENSITIVE_DICT_SECTIONS:
        section = _get_nested(data, path_parts)
        if not isinstance(section, dict):
            continue
        sec_path = ".".join(path_parts)
        seen_lower: dict[str, str] = {}
        for key in section.keys():
            norm = str(key).strip().lower()
            if not norm:
                errors.append(f"{mod_label}: empty key in '{sec_path}'")
                continue
            if norm in seen_lower:
                errors.append(
                    f"{mod_label}: duplicate case-insensitive key '{key}' in '{sec_path}' "
                    f"(conflicts with '{seen_lower[norm]}')"
                )
            else:
                seen_lower[norm] = str(key)

    return errors


def _collect_declared_action_vocab(data: dict[str, Any]) -> tuple[set[str], set[str], bool]:
    """Return (keybind_phrases_and_keys, sequence_ids_and_aliases, has_binds_vocab)."""
    bind_vocab: set[str] = set()
    has_binds_vocab = False

    binds_scanner = data.get("binds_scanner")
    if isinstance(binds_scanner, dict):
        actions = binds_scanner.get("actions")
        if isinstance(actions, dict) and actions:
            has_binds_vocab = True
            for action_key, action_def in actions.items():
                bind_vocab.add(str(action_key).strip().lower())
                if isinstance(action_def, dict):
                    phrase = str(action_def.get("phrase") or "").strip().lower()
                    if phrase:
                        bind_vocab.add(phrase)
                    aliases = action_def.get("aliases")
                    if isinstance(aliases, list):
                        for alias in aliases:
                            a_clean = str(alias or "").strip().lower()
                            if a_clean:
                                bind_vocab.add(a_clean)

    keybinds = data.get("keybinds")
    if isinstance(keybinds, dict) and keybinds:
        has_binds_vocab = True
        for kb_name, kb_def in keybinds.items():
            kb_clean = str(kb_name).strip().lower()
            if kb_clean:
                bind_vocab.add(kb_clean)
            if isinstance(kb_def, dict):
                phrase = str(kb_def.get("phrase") or "").strip().lower()
                if phrase:
                    bind_vocab.add(phrase)
                aliases = kb_def.get("aliases")
                if isinstance(aliases, list):
                    for alias in aliases:
                        a_clean = str(alias or "").strip().lower()
                        if a_clean:
                            bind_vocab.add(a_clean)

    seq_vocab: set[str] = set()
    sequences = data.get("sequences")
    if isinstance(sequences, dict):
        for seq_id, seq_def in sequences.items():
            s_clean = str(seq_id).strip().lower()
            if s_clean:
                seq_vocab.add(s_clean)
            if isinstance(seq_def, dict):
                aliases = seq_def.get("aliases")
                if isinstance(aliases, list):
                    for alias in aliases:
                        a_clean = str(alias or "").strip().lower()
                        if a_clean:
                            seq_vocab.add(a_clean)

    return bind_vocab, seq_vocab, has_binds_vocab


def parse_html_tab_surface(file_path: Path) -> tuple[set[str], dict[str, str]]:
    """Extract declared pane IDs and TAB_ALIASES mappings from panel.html / companion.html."""
    if not file_path.is_file():
        return set(), {}
    try:
        html = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set(), {}

    panes = {m.lower() for m in PANE_ID_RE.findall(html)}
    if not panes:
        panes = {m.lower() for m in DATA_TAB_RE.findall(html)}

    aliases: dict[str, str] = {}
    for block in TAB_ALIASES_BLOCK_RE.findall(html):
        for qkey, ukey, target in TAB_ALIAS_ENTRY_RE.findall(block):
            key = (qkey or ukey).strip().lower()
            tgt = target.strip().lower()
            if key and tgt:
                aliases[key] = tgt
    return panes, aliases


def _tab_resolves_on_surface(tab_id: str, panes: set[str], aliases: dict[str, str]) -> bool:
    norm = tab_id.strip().lower()
    if not norm:
        return False
    if norm in panes:
        return True
    mapped = aliases.get(norm)
    return bool(mapped and mapped in panes)


def check_vr_and_panel_tabs(
    data: dict[str, Any],
    mod_label: str,
    panel_path: Path,
    companion_path: Path,
) -> tuple[list[str], list[str]]:
    """Validate default_vr_presets, panel_tab_aliases, companion_tabs, and panel_switch_tab targets."""
    errors: list[str] = []
    warnings: list[str] = []

    panel_exists = panel_path.is_file()
    companion_exists = companion_path.is_file()
    panel_panes, panel_aliases = parse_html_tab_surface(panel_path)
    comp_panes, comp_aliases = parse_html_tab_surface(companion_path)

    # Ensure HTML internal TAB_ALIASES targets actually exist in that HTML surface.
    for surface_name, panes, aliases in (
        ("panel.html", panel_panes, panel_aliases),
        ("companion.html", comp_panes, comp_aliases),
    ):
        if panes and aliases:
            for alias_key, target_pane in aliases.items():
                if target_pane not in panes:
                    errors.append(
                        f"{mod_label}: {surface_name} TAB_ALIASES['{alias_key}'] -> "
                        f"'{target_pane}' has no matching id='pane-{target_pane}'"
                    )

    # Validate panel_tab_aliases targets against panel.html and/or companion.html.
    tab_aliases = data.get("panel_tab_aliases")
    if tab_aliases is not None:
        if not isinstance(tab_aliases, dict):
            errors.append(f"{mod_label}: 'panel_tab_aliases' must be a JSON object")
        elif panel_exists or companion_exists:
            for spoke_alias, raw_target in tab_aliases.items():
                target_tab = ""
                if isinstance(raw_target, list) and raw_target:
                    target_tab = str(raw_target[0] or "").strip()
                elif isinstance(raw_target, str):
                    target_tab = raw_target.strip()
                if not target_tab:
                    errors.append(
                        f"{mod_label}: panel_tab_aliases['{spoke_alias}'] has empty target tab"
                    )
                    continue
                on_panel = panel_exists and _tab_resolves_on_surface(
                    target_tab, panel_panes, panel_aliases
                )
                on_comp = companion_exists and _tab_resolves_on_surface(
                    target_tab, comp_panes, comp_aliases
                )
                if not (on_panel or on_comp):
                    errors.append(
                        f"{mod_label}: panel_tab_aliases['{spoke_alias}'] -> '{target_tab}' "
                        "does not match any pane in panel.html or companion.html"
                    )

    # Validate companion_tabs against companion.html when companion.html exists.
    comp_tabs = data.get("companion_tabs")
    if comp_tabs is not None:
        if not isinstance(comp_tabs, list):
            errors.append(f"{mod_label}: 'companion_tabs' must be a JSON array")
        elif companion_exists:
            for idx, tab_entry in enumerate(comp_tabs):
                if not isinstance(tab_entry, dict):
                    continue
                tab_id = str(tab_entry.get("id") or "").strip()
                if not tab_id:
                    errors.append(f"{mod_label}: companion_tabs[{idx}] missing non-empty 'id'")
                    continue
                if not _tab_resolves_on_surface(tab_id, comp_panes, comp_aliases):
                    errors.append(
                        f"{mod_label}: companion_tabs[{idx}] id '{tab_id}' "
                        "does not resolve to any pane in companion.html"
                    )

    # Validate VR presets and panel_switch_tab targets inside triggers and sequences.
    vr_presets_raw = data.get("default_vr_presets")
    vr_presets_norm: set[str] = set()
    if isinstance(vr_presets_raw, dict):
        vr_presets_norm = {str(k).strip().lower() for k in vr_presets_raw.keys() if str(k).strip()}

    def _check_vr_target(ctx: str, obj: dict[str, Any]) -> None:
        preset = str(
            obj.get("preset_name") or obj.get("preset") or obj.get("target") or ""
        ).strip()
        if not preset:
            errors.append(f"{mod_label}: {ctx} (vr_hud_preset) missing 'preset_name'")
        elif preset.lower() not in vr_presets_norm:
            errors.append(
                f"{mod_label}: {ctx} references unknown vr_hud_preset '{preset}' "
                f"(declared presets: {sorted(vr_presets_raw.keys()) if isinstance(vr_presets_raw, dict) else []})"
            )

    def _check_switch_tab_target(ctx: str, obj: dict[str, Any]) -> None:
        target_tab = str(
            obj.get("tab") or obj.get("target") or obj.get("panel_tab") or obj.get("phrase") or ""
        ).strip()
        if not target_tab:
            errors.append(f"{mod_label}: {ctx} (panel_switch_tab) missing target 'tab'")
            return
        if panel_exists or companion_exists:
            on_panel = panel_exists and _tab_resolves_on_surface(
                target_tab, panel_panes, panel_aliases
            )
            on_comp = companion_exists and _tab_resolves_on_surface(
                target_tab, comp_panes, comp_aliases
            )
            alias_match = isinstance(tab_aliases, dict) and target_tab.lower() in {
                str(k).strip().lower() for k in tab_aliases.keys()
            }
            if not (on_panel or on_comp or alias_match):
                errors.append(
                    f"{mod_label}: {ctx} (panel_switch_tab) target '{target_tab}' "
                    "does not resolve to any pane in panel.html or companion.html"
                )

    triggers = data.get("default_triggers")
    if isinstance(triggers, list):
        for idx, trig in enumerate(triggers):
            if not isinstance(trig, dict):
                continue
            tid = str(trig.get("id") or f"index_{idx}").strip()
            atype = str(trig.get("action_type") or "").strip().lower()
            if atype == "vr_hud_preset":
                _check_vr_target(f"default_triggers['{tid}']", trig)
            elif atype == "panel_switch_tab":
                _check_switch_tab_target(f"default_triggers['{tid}']", trig)
            steps = trig.get("steps")
            if isinstance(steps, list):
                for s_idx, step in enumerate(steps):
                    if not isinstance(step, dict):
                        continue
                    s_act = str(step.get("action") or "").strip().lower()
                    if s_act == "vr_hud_preset":
                        _check_vr_target(f"default_triggers['{tid}'].steps[{s_idx}]", step)
                    elif s_act == "panel_switch_tab":
                        _check_switch_tab_target(f"default_triggers['{tid}'].steps[{s_idx}]", step)

    sequences = data.get("sequences")
    if isinstance(sequences, dict):
        for seq_id, seq_def in sequences.items():
            if not isinstance(seq_def, dict):
                continue
            steps = seq_def.get("steps")
            if isinstance(steps, list):
                for s_idx, step in enumerate(steps):
                    if not isinstance(step, dict):
                        continue
                    s_act = str(step.get("action") or "").strip().lower()
                    if s_act == "vr_hud_preset":
                        _check_vr_target(f"sequences['{seq_id}'].steps[{s_idx}]", step)
                    elif s_act == "panel_switch_tab":
                        _check_switch_tab_target(f"sequences['{seq_id}'].steps[{s_idx}]", step)

    return errors, warnings


def check_triggers_and_actions(
    data: dict[str, Any], mod_label: str
) -> tuple[list[str], list[str]]:
    """Validate default_triggers structure, cooldowns, sequences, and keybind/macro cross-refs."""
    errors: list[str] = []
    warnings: list[str] = []

    bind_vocab, seq_vocab, has_binds_vocab = _collect_declared_action_vocab(data)

    def _validate_step(ctx: str, step: Any) -> None:
        if not isinstance(step, dict):
            errors.append(f"{mod_label}: {ctx} must be a JSON object")
            return
        act = str(step.get("action") or "").strip().lower()
        if not act:
            errors.append(f"{mod_label}: {ctx} missing required 'action' field")
            return
        if act not in KNOWN_STEP_ACTIONS:
            errors.append(f"{mod_label}: {ctx} uses unknown step action '{act}'")
            return
        if act in {"trigger_bind", "keybind"}:
            phrase = str(
                step.get("phrase") or step.get("bind") or step.get("keybind") or ""
            ).strip()
            if not phrase:
                errors.append(f"{mod_label}: {ctx} ({act}) missing 'phrase'")
            elif has_binds_vocab and phrase.lower() not in bind_vocab and phrase.lower() not in seq_vocab:
                errors.append(
                    f"{mod_label}: {ctx} references unknown .binds/macro phrase '{phrase}'"
                )
        elif act in {"sequence", "macro"}:
            target = str(
                step.get("sequence") or step.get("macro") or step.get("phrase") or ""
            ).strip()
            if not target:
                errors.append(f"{mod_label}: {ctx} ({act}) missing sequence/macro target")
            elif target.lower() not in seq_vocab:
                errors.append(
                    f"{mod_label}: {ctx} references unknown sequence/macro '{target}'"
                )

    sequences = data.get("sequences")
    if sequences is not None:
        if not isinstance(sequences, dict):
            errors.append(f"{mod_label}: 'sequences' must be a JSON object")
        else:
            for seq_id, seq_def in sequences.items():
                if not isinstance(seq_def, dict):
                    errors.append(f"{mod_label}: sequences['{seq_id}'] must be an object")
                    continue
                steps = seq_def.get("steps")
                if not isinstance(steps, list) or not steps:
                    errors.append(
                        f"{mod_label}: sequences['{seq_id}'] must define a non-empty 'steps' array"
                    )
                    continue
                for s_idx, step in enumerate(steps):
                    _validate_step(f"sequences['{seq_id}'].steps[{s_idx}]", step)

    triggers = data.get("default_triggers")
    if triggers is None:
        return errors, warnings
    if not isinstance(triggers, list):
        errors.append(f"{mod_label}: 'default_triggers' must be a JSON array")
        return errors, warnings

    trigger_events_raw = data.get("trigger_events")
    declared_trigger_events: set[str] = set()
    if isinstance(trigger_events_raw, list):
        for ev_entry in trigger_events_raw:
            if isinstance(ev_entry, dict) and str(ev_entry.get("event") or "").strip():
                declared_trigger_events.add(str(ev_entry["event"]).strip())

    prefixed_id_count = sum(
        1
        for trig in triggers
        if isinstance(trig, dict)
        and PREFIXED_TRIGGER_ID_RE.match(str(trig.get("id") or "").strip())
    )
    module_uses_prefixed_ids = prefixed_id_count >= max(1, len(triggers) // 2)

    for idx, trig in enumerate(triggers):
        if not isinstance(trig, dict):
            errors.append(f"{mod_label}: default_triggers[{idx}] must be a JSON object")
            continue

        raw_id = trig.get("id")
        tid = str(raw_id or "").strip()
        ctx = f"default_triggers['{tid or f'index_{idx}'}']"
        if not tid:
            warnings.append(f"{mod_label}: default_triggers[{idx}] is missing a non-empty 'id'")
        elif module_uses_prefixed_ids and not PREFIXED_TRIGGER_ID_RE.match(tid):
            warnings.append(
                f"{mod_label}: {ctx} id '{tid}' does not follow snake_case category_name prefix convention"
            )

        event_name = str(trig.get("event") or "").strip()
        if not event_name:
            errors.append(f"{mod_label}: {ctx} missing required non-empty 'event' field")
        elif declared_trigger_events and event_name not in declared_trigger_events:
            warnings.append(
                f"{mod_label}: {ctx} event '{event_name}' is not listed in 'trigger_events'"
            )

        if "condition" in trig and trig["condition"] is not None and not isinstance(trig["condition"], str):
            errors.append(f"{mod_label}: {ctx} 'condition' must be a string")

        # Validate cooldown_sec / cooldown
        cd_key = "cooldown_sec" if "cooldown_sec" in trig else ("cooldown" if "cooldown" in trig else None)
        if cd_key is not None:
            cd_val = trig[cd_key]
            if isinstance(cd_val, bool) or not isinstance(cd_val, (int, float)) or not math.isfinite(float(cd_val)):
                errors.append(
                    f"{mod_label}: {ctx} '{cd_key}' must be a finite number (got {cd_val!r})"
                )
            elif float(cd_val) < 0:
                errors.append(
                    f"{mod_label}: {ctx} '{cd_key}' cannot be negative (got {cd_val!r})"
                )
        elif bool(trig.get("enabled", True)):
            warnings.append(
                f"{mod_label}: {ctx} is enabled without an explicit 'cooldown_sec' field"
            )

        # Validate action_type & target references
        atype = str(trig.get("action_type") or "").strip().lower()
        if not atype:
            errors.append(f"{mod_label}: {ctx} missing required non-empty 'action_type'")
            continue
        if atype not in KNOWN_TRIGGER_ACTION_TYPES:
            errors.append(f"{mod_label}: {ctx} uses unknown action_type '{atype}'")
            continue

        if atype == "keybind":
            phrase = str(
                trig.get("phrase") or trig.get("bind") or trig.get("keybind") or ""
            ).strip()
            if not phrase:
                errors.append(f"{mod_label}: {ctx} (keybind) missing 'phrase'")
            elif has_binds_vocab and phrase.lower() not in bind_vocab and phrase.lower() not in seq_vocab:
                errors.append(
                    f"{mod_label}: {ctx} references unknown .binds/macro phrase '{phrase}'"
                )
        elif atype == "key_sequence":
            steps = trig.get("steps")
            if not isinstance(steps, list) or not steps:
                errors.append(
                    f"{mod_label}: {ctx} (key_sequence) must define a non-empty 'steps' array"
                )
            else:
                for s_idx, step in enumerate(steps):
                    _validate_step(f"{ctx}.steps[{s_idx}]", step)
        elif atype in {"sequence", "macro"}:
            target = str(
                trig.get("sequence") or trig.get("macro") or trig.get("phrase") or ""
            ).strip()
            if not target:
                errors.append(f"{mod_label}: {ctx} ({atype}) missing sequence/macro target")
            elif target.lower() not in seq_vocab:
                errors.append(
                    f"{mod_label}: {ctx} references unknown sequence/macro '{target}'"
                )
        elif atype == "speak":
            speak_text = str(
                trig.get("speak_text") or trig.get("text") or trig.get("message") or ""
            ).strip()
            if not speak_text:
                errors.append(f"{mod_label}: {ctx} (speak) missing 'speak_text'")

    return errors, warnings


def _is_official_repo_url(url: str) -> bool:
    """Return True if URL points to a file or release asset under Retholtz/Soleneth-Modules."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 4:
        return False
    if parts[0].lower() != "retholtz" or parts[1].lower() != "soleneth-modules":
        return False
    if host == "raw.githubusercontent.com":
        return len(parts) >= 4
    if host == "github.com":
        return len(parts) >= 5
    return False


def _resolve_local_official_soundpack(
    url: str, module_dir: Path, game_id: str
) -> Path | None:
    """Resolve an official raw.githubusercontent.com soundpack URL to its local file path."""
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        return None
    if (parsed.hostname or "").lower() != "raw.githubusercontent.com":
        return None
    parts = [p for p in parsed.path.split("/") if p]
    # /Retholtz/Soleneth-Modules/<ref>/modules/<game_id>/soleneth/soundpacks/<filename>.zip
    if len(parts) != 8:
        return None
    if (
        parts[0].lower() != "retholtz"
        or parts[1].lower() != "soleneth-modules"
        or parts[3] != "modules"
        or parts[4] != game_id
        or parts[5] != OFFICIAL_AUTHOR_ID
        or parts[6] != SOUNDPACKS_DIRNAME
    ):
        return None
    filename = parts[7]
    if (
        not filename.lower().endswith(".zip")
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
    ):
        return None
    return module_dir / SOUNDPACKS_DIRNAME / filename


def _validate_official_soundpacks_dir(soundpacks_dir: Path) -> list[str]:
    """Validate that official soundpacks/ contains only .zip files <= MAX_SOUND_PACK_ZIP_BYTES."""
    errors: list[str] = []
    for child in sorted(soundpacks_dir.iterdir()):
        if child.name.startswith("."):
            continue
        rel_child = _display_path(child)
        if child.is_dir():
            errors.append(
                f"{rel_child}: nested subdirectories are not allowed inside {SOUNDPACKS_DIRNAME}/; "
                "store only .zip archives directly inside soundpacks/"
            )
        elif child.suffix.lower() != ".zip":
            errors.append(
                f"{rel_child}: only .zip archives are allowed inside official {SOUNDPACKS_DIRNAME}/ "
                f"(got '{child.name}')"
            )
        else:
            size = child.stat().st_size
            if size == 0:
                errors.append(f"{rel_child}: soundpack zip file is empty")
            elif size > MAX_SOUND_PACK_ZIP_BYTES:
                errors.append(
                    f"{rel_child}: soundpack zip exceeds 50 MB limit ({size:,} bytes)"
                )
    return errors


def validate_sound_packs(
    sound_packs_raw: Any,
    context_label: str,
    *,
    module_dir: Path | None = None,
    game_id: str | None = None,
    check_local_files: bool = False,
) -> tuple[set[str], dict[str, str], list[str], list[str]]:
    """Validate game-agnostic downloadable sound_packs definitions."""
    valid_pack_ids: set[str] = set()
    pack_subdirs: dict[str, str] = {}
    errors: list[str] = []
    warnings: list[str] = []

    if sound_packs_raw is None:
        return valid_pack_ids, pack_subdirs, errors, warnings

    if not isinstance(sound_packs_raw, dict):
        errors.append(f"{context_label}: 'sound_packs' must be a JSON object")
        return valid_pack_ids, pack_subdirs, errors, warnings

    seen_subdirs: dict[str, str] = {}
    for pack_key, pack_def in sound_packs_raw.items():
        if not isinstance(pack_key, str) or not pack_key.strip():
            errors.append(f"{context_label}: 'sound_packs' keys must be non-empty strings")
            continue
        norm_key = pack_key.strip()
        ctx = f"sound_packs['{norm_key}']"
        if not isinstance(pack_def, dict):
            errors.append(f"{context_label}: {ctx} must be a JSON object")
            continue

        raw_id = pack_def.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            errors.append(f"{context_label}: {ctx}.id must be a non-empty string")
        elif raw_id.strip() != norm_key:
            errors.append(
                f"{context_label}: {ctx}.id '{raw_id.strip()}' must match key '{norm_key}'"
            )
        else:
            valid_pack_ids.add(norm_key)

        raw_version = pack_def.get("version")
        if not isinstance(raw_version, str) or not raw_version.strip():
            errors.append(f"{context_label}: {ctx}.version must be a non-empty string")

        raw_subdir = pack_def.get("subdir")
        if not isinstance(raw_subdir, str) or not SOUND_PACK_SUBDIR_RE.match(raw_subdir):
            errors.append(
                f"{context_label}: {ctx}.subdir must be a safe relative POSIX path "
                f"matching {SOUND_PACK_SUBDIR_RE.pattern!r} (no '..', backslashes, or drive letters)"
            )
        else:
            subdir_lower = raw_subdir.lower()
            if subdir_lower in seen_subdirs:
                errors.append(
                    f"{context_label}: {ctx}.subdir '{raw_subdir}' conflicts with "
                    f"sound_packs['{seen_subdirs[subdir_lower]}'].subdir"
                )
            else:
                seen_subdirs[subdir_lower] = norm_key
                pack_subdirs[norm_key] = raw_subdir

        raw_url = pack_def.get("download_url")
        url_valid = False
        is_official_url = False
        if not isinstance(raw_url, str) or not raw_url.strip() or any(ch.isspace() for ch in raw_url):
            errors.append(
                f"{context_label}: {ctx}.download_url must be a non-empty HTTPS URL without whitespace"
            )
        else:
            parsed = urlparse(raw_url)
            host = (parsed.hostname or "").lower()
            path_lower = parsed.path.lower()
            path_parts = [p for p in parsed.path.split("/") if p]
            if parsed.scheme.lower() != "https":
                errors.append(
                    f"{context_label}: {ctx}.download_url must use https:// (got {raw_url!r})"
                )
            elif host not in SOUND_PACK_ALLOWED_HOSTS:
                allowed_list = ", ".join(sorted(SOUND_PACK_ALLOWED_HOSTS))
                errors.append(
                    f"{context_label}: {ctx}.download_url host '{host}' must be one of: {allowed_list}"
                )
            elif parsed.username or parsed.password:
                errors.append(
                    f"{context_label}: {ctx}.download_url must not contain credentials"
                )
            elif not path_lower.endswith(".zip"):
                errors.append(
                    f"{context_label}: {ctx}.download_url must point directly to a .zip file (got {raw_url!r})"
                )
            elif host == "github.com" and (
                "/tree/" in path_lower
                or "/blob/" in path_lower
                or not (
                    "/releases/download/" in path_lower
                    or "/releases/latest/download/" in path_lower
                    or "/raw/" in path_lower
                )
            ):
                errors.append(
                    f"{context_label}: {ctx}.download_url must be a direct Release asset or raw file URL, "
                    f"not a GitHub webpage (got {raw_url!r})"
                )
            elif host == "raw.githubusercontent.com" and len(path_parts) < 4:
                errors.append(
                    f"{context_label}: {ctx}.download_url must include /<owner>/<repo>/<ref>/<path>.zip "
                    f"(got {raw_url!r})"
                )
            else:
                url_valid = True
                is_official_url = _is_official_repo_url(raw_url)

        raw_sha256 = pack_def.get("sha256")
        if raw_sha256 is None or (isinstance(raw_sha256, str) and not raw_sha256.strip()):
            if url_valid and is_official_url:
                warnings.append(
                    f"{context_label}: {ctx}.sha256 is strongly recommended for official sound packs"
                )
            else:
                errors.append(
                    f"{context_label}: {ctx}.sha256 is mandatory (64-character hex digest) for external sound packs"
                )
        elif not isinstance(raw_sha256, str) or not SHA256_HEX_RE.match(raw_sha256):
            errors.append(
                f"{context_label}: {ctx}.sha256 must be a 64-character hex digest"
            )

        # Open-ended optional metadata (animals, SFX, music, ambience, voice, etc.).
        for str_field in ("label", "category", "license"):
            if str_field in pack_def and pack_def[str_field] is not None:
                val = pack_def[str_field]
                if not isinstance(val, str) or not val.strip():
                    errors.append(
                        f"{context_label}: {ctx}.{str_field} must be a non-empty string"
                    )

        if url_valid and not is_official_url:
            lic_val = pack_def.get("license")
            if lic_val is None or (isinstance(lic_val, str) and not lic_val.strip()):
                warnings.append(
                    f"{context_label}: {ctx}.license is recommended for community/external sound packs "
                    "(e.g., 'CC0', 'Original')"
                )

        for opt_text_field in ("description", "notes"):
            if opt_text_field in pack_def and pack_def[opt_text_field] is not None:
                if not isinstance(pack_def[opt_text_field], str):
                    errors.append(
                        f"{context_label}: {ctx}.{opt_text_field} must be a string"
                    )

        if "tags" in pack_def and pack_def["tags"] is not None:
            tags = pack_def["tags"]
            if not isinstance(tags, list) or any(
                not isinstance(t, str) or not t.strip() for t in tags
            ):
                errors.append(
                    f"{context_label}: {ctx}.tags must be an array of non-empty strings"
                )

        if "size_bytes" in pack_def and pack_def["size_bytes"] is not None:
            size_val = pack_def["size_bytes"]
            if isinstance(size_val, bool) or not isinstance(size_val, int) or size_val <= 0:
                errors.append(
                    f"{context_label}: {ctx}.size_bytes must be a positive integer"
                )
            elif size_val > MAX_SOUND_PACK_ZIP_BYTES:
                errors.append(
                    f"{context_label}: {ctx}.size_bytes exceeds 50 MB limit ({size_val:,} bytes)"
                )

        if check_local_files and module_dir is not None and game_id and url_valid:
            local_zip = _resolve_local_official_soundpack(raw_url, module_dir, game_id)
            if local_zip is not None:
                if not local_zip.is_file():
                    errors.append(
                        f"{context_label}: {ctx}.download_url references missing official soundpack "
                        f"'{_display_path(local_zip)}'"
                    )
                elif isinstance(raw_sha256, str) and SHA256_HEX_RE.match(raw_sha256):
                    actual_sha = hashlib.sha256(local_zip.read_bytes()).hexdigest()
                    if actual_sha.lower() != raw_sha256.lower():
                        errors.append(
                            f"{context_label}: {ctx}.sha256 mismatch for "
                            f"'{_display_path(local_zip)}' "
                            f"(expected {raw_sha256.lower()}, got {actual_sha.lower()})"
                        )

    return valid_pack_ids, pack_subdirs, errors, warnings


def check_ship_pets(
    data: dict[str, Any],
    mod_label: str,
    declared_sound_packs: set[str],
    pack_subdirs: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Validate optional ship_pets declarations and cross-references to sound_packs."""
    errors: list[str] = []
    warnings: list[str] = []

    ship_pets = data.get("ship_pets")
    if ship_pets is None:
        return errors, warnings

    if not isinstance(ship_pets, dict):
        errors.append(f"{mod_label}: 'ship_pets' must be a JSON object")
        return errors, warnings

    if "enabled" in ship_pets and ship_pets["enabled"] is not None:
        if not isinstance(ship_pets["enabled"], bool):
            errors.append(f"{mod_label}: 'ship_pets.enabled' must be a boolean")

    declared_pet_ids: set[str] = set()
    pets_raw = ship_pets.get("pets")
    if pets_raw is not None:
        if not isinstance(pets_raw, list):
            errors.append(f"{mod_label}: 'ship_pets.pets' must be a JSON array")
        else:
            for idx, pet in enumerate(pets_raw):
                ctx = f"ship_pets.pets[{idx}]"
                if not isinstance(pet, dict):
                    errors.append(f"{mod_label}: {ctx} must be a JSON object")
                    continue

                pet_id = pet.get("id")
                if not isinstance(pet_id, str) or not pet_id.strip():
                    errors.append(f"{mod_label}: {ctx}.id must be a non-empty string")
                else:
                    declared_pet_ids.add(pet_id.strip())

                pet_label = pet.get("label")
                if not isinstance(pet_label, str) or not pet_label.strip():
                    errors.append(f"{mod_label}: {ctx}.label must be a non-empty string")

                if "icon" in pet and pet["icon"] is not None:
                    if not isinstance(pet["icon"], str):
                        errors.append(f"{mod_label}: {ctx}.icon must be a string")

                pet_subdir: str | None = None
                if "sound_subdir" in pet and pet["sound_subdir"] is not None:
                    raw_subdir = pet["sound_subdir"]
                    if not isinstance(raw_subdir, str) or not SOUND_PACK_SUBDIR_RE.match(raw_subdir):
                        errors.append(
                            f"{mod_label}: {ctx}.sound_subdir must be a safe relative POSIX path "
                            f"matching {SOUND_PACK_SUBDIR_RE.pattern!r}"
                        )
                    else:
                        pet_subdir = raw_subdir

                if "sound_pack_id" in pet and pet["sound_pack_id"] is not None:
                    raw_pack_id = pet["sound_pack_id"]
                    if not isinstance(raw_pack_id, str) or not raw_pack_id.strip():
                        errors.append(
                            f"{mod_label}: {ctx}.sound_pack_id must be a non-empty string"
                        )
                    else:
                        pack_id = raw_pack_id.strip()
                        if pack_id not in declared_sound_packs:
                            warnings.append(
                                f"{mod_label}: {ctx}.sound_pack_id '{pack_id}' is not declared "
                                "in 'sound_packs' (ok if scheduled to be published)"
                            )
                        elif (
                            pet_subdir is not None
                            and pack_id in pack_subdirs
                            and pet_subdir != pack_subdirs[pack_id]
                        ):
                            errors.append(
                                f"{mod_label}: {ctx}.sound_subdir '{pet_subdir}' does not match "
                                f"sound_packs['{pack_id}'].subdir '{pack_subdirs[pack_id]}'"
                            )

    if "default_pet" in ship_pets and ship_pets["default_pet"] is not None:
        default_pet = ship_pets["default_pet"]
        if not isinstance(default_pet, str) or not default_pet.strip():
            errors.append(f"{mod_label}: 'ship_pets.default_pet' must be a non-empty string")
        elif declared_pet_ids and default_pet.strip() not in declared_pet_ids:
            errors.append(
                f"{mod_label}: 'ship_pets.default_pet' ('{default_pet.strip()}') "
                f"must match one of the declared pets[].id ({sorted(declared_pet_ids)})"
            )

    return errors, warnings


def validate_index_json(index_path: Path) -> tuple[list[str], list[str]]:
    """Validate sound_packs entries inside root index.json."""
    errors: list[str] = []
    warnings: list[str] = []
    rel = _display_path(index_path)

    try:
        index_data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{rel}: invalid UTF-8 JSON ({exc})"], []

    if not isinstance(index_data, dict):
        return [f"{rel}: top-level JSON value must be an object"], []

    modules = index_data.get("modules")
    if not isinstance(modules, list):
        return errors, warnings

    for idx, entry in enumerate(modules):
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("package_id") or entry.get("id") or f"index_{idx}").strip()
        if "sound_packs" in entry and entry["sound_packs"] is not None:
            _ids, _subdirs, sp_errs, sp_warns = validate_sound_packs(
                entry["sound_packs"], f"{rel} modules['{entry_id}']"
            )
            errors.extend(sp_errs)
            warnings.extend(sp_warns)

    return errors, warnings


def check_manifest_hygiene(
    data: dict[str, Any],
    mod_label: str,
    panel_path: Path,
    companion_path: Path,
) -> list[str]:
    """Emit non-fatal hygiene warnings for metadata inconsistencies."""
    warnings: list[str] = []

    if data.get("panel_label") and not panel_path.is_file():
        warnings.append(
            f"{mod_label}: 'panel_label' is set in module.json but panel.html is missing"
        )
    if data.get("companion_panel_label") and not companion_path.is_file():
        warnings.append(
            f"{mod_label}: 'companion_panel_label' is set in module.json but companion.html is missing"
        )

    bind_vocab, seq_vocab, has_binds_vocab = _collect_declared_action_vocab(data)
    quick_controls = data.get("companion_quick_controls")
    if has_binds_vocab and isinstance(quick_controls, list):
        for idx, qc in enumerate(quick_controls):
            if not isinstance(qc, dict):
                continue
            qid = str(qc.get("id") or f"index_{idx}").strip()
            for field in ("phrase", "active_phrase"):
                phrase = str(qc.get(field) or "").strip()
                if phrase and phrase.lower() not in bind_vocab and phrase.lower() not in seq_vocab:
                    warnings.append(
                        f"{mod_label}: companion_quick_controls['{qid}'].{field} "
                        f"'{phrase}' does not match any declared .binds action or sequence"
                    )

    return warnings


def validate_module_json(
    file_path: Path,
    expected_id: str,
    panel_path: Path | None = None,
    companion_path: Path | None = None,
    author_id: str | None = None,
) -> tuple[str | None, list[str], list[str], dict[str, Any] | None]:
    errors: list[str] = []
    warnings: list[str] = []
    rel = _display_path(file_path)

    size = file_path.stat().st_size
    if size == 0:
        return None, [f"{rel}: file is empty"], [], None
    if size > MAX_MODULE_BYTES:
        return None, [f"{rel}: exceeds 2 MB limit ({size:,} bytes)"], [], None

    try:
        raw_text = file_path.read_text(encoding="utf-8")
        data, raw_dup_keys = _loads_checking_duplicate_keys(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"{rel}: invalid UTF-8 JSON ({exc})"], [], None

    if not isinstance(data, dict):
        return None, [f"{rel}: top-level JSON value must be an object"], [], None

    module_id = extract_module_id(data)
    mod_label = f"{module_id or expected_id}/{author_id}" if author_id else (module_id or expected_id)
    if not module_id:
        errors.append(f"{rel}: missing required 'module_id' (or 'id') field")
    elif module_id != expected_id:
        errors.append(
            f"{rel}: module_id '{module_id}' must match game folder name '{expected_id}'"
        )

    if not extract_module_name(data):
        errors.append(f"{rel}: missing required non-empty 'display_name' (or 'name')")

    for field in ("author", "description"):
        val = str(data.get(field) or "").strip()
        if not val:
            errors.append(f"{rel}: missing required non-empty string '{field}'")

    if author_id is not None:
        if "author_id" in data and data["author_id"] is not None:
            declared_author_id = str(data["author_id"]).strip()
            if declared_author_id != author_id:
                errors.append(
                    f"{rel}: author_id '{declared_author_id}' must match author folder name '{author_id}'"
                )

        author_display = str(data.get("author") or "").strip()
        if author_id == OFFICIAL_AUTHOR_ID:
            if author_display and author_display.lower() != OFFICIAL_AUTHOR_ID:
                errors.append(
                    f"{rel}: official module under '{OFFICIAL_AUTHOR_ID}/' must use author 'Soleneth' (got '{author_display}')"
                )
        else:
            if author_display and (
                RESERVED_AUTHOR_DISPLAY_RE.search(author_display)
                or author_display.lower() in RESERVED_AUTHOR_DISPLAY_EXACT
            ):
                errors.append(
                    f"{rel}: community module cannot spoof reserved official author name '{author_display}'"
                )
            if bool(data.get("official")):
                errors.append(
                    f"{rel}: only modules/<game_id>/{OFFICIAL_AUTHOR_ID}/ may be marked official"
                )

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

    resolved_panel = panel_path if panel_path is not None else (file_path.parent / PANEL_FILENAME)
    resolved_companion = (
        companion_path if companion_path is not None else (file_path.parent / COMPANION_FILENAME)
    )

    errors.extend(check_duplicate_ids(data, mod_label, raw_dup_keys))

    sp_ids, sp_subdirs, sp_errs, sp_warns = validate_sound_packs(
        data.get("sound_packs"),
        mod_label,
        module_dir=file_path.parent,
        game_id=expected_id,
        check_local_files=(author_id == OFFICIAL_AUTHOR_ID),
    )
    errors.extend(sp_errs)
    warnings.extend(sp_warns)

    pet_errs, pet_warns = check_ship_pets(data, mod_label, sp_ids, sp_subdirs)
    errors.extend(pet_errs)
    warnings.extend(pet_warns)

    trig_errs, trig_warns = check_triggers_and_actions(data, mod_label)
    errors.extend(trig_errs)
    warnings.extend(trig_warns)

    tab_errs, tab_warns = check_vr_and_panel_tabs(
        data, mod_label, resolved_panel, resolved_companion
    )
    errors.extend(tab_errs)
    warnings.extend(tab_warns)

    warnings.extend(
        check_manifest_hygiene(data, mod_label, resolved_panel, resolved_companion)
    )

    return mod_label, errors, warnings, data


def validate_html_panel(file_path: Path) -> list[str]:
    errors: list[str] = []
    rel = _display_path(file_path)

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


def find_forbidden_artifacts(
    module_dir: Path, is_external: bool = False
) -> tuple[list[str], list[str]]:
    """Reject __pycache__ directories and .pyc/.pyd/.dll/.exe files inside module_dir."""
    errors: list[str] = []
    warnings: list[str] = []
    for path in sorted(module_dir.rglob("*")):
        rel = _display_path(path)
        rel_parts = path.relative_to(module_dir).parts
        if path.is_dir() and path.name == "__pycache__":
            if is_external:
                warnings.append(
                    f"{rel}: '__pycache__' directory present in dev target (clean before syncing)"
                )
            else:
                errors.append(
                    f"{rel}: '__pycache__' directories are not allowed inside modules/ "
                    "(delete '__pycache__' before validating/committing)"
                )
        elif path.is_file() and path.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
            if is_external and path.suffix.lower() == ".pyc" and "__pycache__" in rel_parts:
                continue
            errors.append(
                f"{rel}: forbidden compiled/binary file '{path.suffix}' inside module directory"
            )
    return errors, warnings


def discover_python_files(module_dir: Path) -> dict[str, Path]:
    """Return {posix_rel_path: Path} for all *.py files under module_dir (excluding __pycache__, sounds/, soundpacks/)."""
    found: dict[str, Path] = {}
    for path in sorted(module_dir.rglob("*.py")):
        if not path.is_file():
            continue
        rel_obj = path.relative_to(module_dir)
        if "__pycache__" in rel_obj.parts or path.suffix != ".py":
            continue
        if rel_obj.parts and rel_obj.parts[0] in ("sounds", SOUNDPACKS_DIRNAME):
            continue
        found[rel_obj.as_posix()] = path
    return dict(sorted(found.items()))


def validate_signed_extension(
    module_dir: Path, folder_id: str, py_files: dict[str, Path]
) -> list[str]:
    """Validate extension.sig.json, file parity, SHA-256 digests, and Ed25519 signature."""
    errors: list[str] = []
    rel_dir = _display_path(module_dir)
    sig_path = module_dir / EXTENSION_SIG_FILENAME
    rel_sig = _display_path(sig_path)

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
        errors.append(
            f"{rel_sig}: 'files' must be a non-empty object mapping .py paths to SHA-256 digests"
        )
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


def collect_changed_paths(base_ref: str, explicit_files: list[str]) -> tuple[list[str], list[str]]:
    """Collect changed file paths from explicit flags and/or `git diff --name-status <base_ref>...HEAD`."""
    paths: list[str] = [p for p in explicit_files if str(p).strip()]
    errors: list[str] = []

    if base_ref:
        cmd = ["git", "diff", "--name-status", f"{base_ref}...HEAD"]
        try:
            proc = subprocess.run(
                cmd,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except OSError as exc:
            return paths, [f"PR author check failed: unable to invoke git ({exc})"]

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            return paths, [
                f"PR author check failed: `{' '.join(cmd)}` failed ({stderr})"
            ]

        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            cols = line.split("\t")
            # Status is cols[0]; subsequent columns are every affected path (old + new for renames/copies).
            for path_col in cols[1:]:
                if path_col.strip():
                    paths.append(path_col.strip())

    return paths, errors


def normalize_github_username(login: str) -> str:
    """Normalize a GitHub login to lowercase snake_case (e.g. 'Joe-Pilot' -> 'joe_pilot')."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", login.strip().lower()).strip("_")
    return cleaned


def check_pr_author_permissions(
    pr_author: str,
    changed_paths: list[str],
    allowed_actors: set[str],
) -> list[str]:
    """Enforce that non-maintainers may only touch their own `modules/<game_id>/<github_login>/` folder."""
    actor = pr_author.strip()
    if not actor:
        return []
    if actor.lower() in {a.strip().lower() for a in allowed_actors if a.strip()}:
        return []

    expected_author_id = normalize_github_username(actor)
    errors: list[str] = []
    seen_flagged: set[str] = set()
    for raw_path in changed_paths:
        norm = raw_path.replace("\\", "/").lstrip("./")
        parts = [p for p in norm.split("/") if p]
        if len(parts) >= 3 and parts[0].lower() == "modules" and norm not in seen_flagged:
            folder_author = parts[2].lower()
            if folder_author == OFFICIAL_AUTHOR_ID:
                seen_flagged.add(norm)
                errors.append(
                    f"{norm}: unauthorized change to official '{OFFICIAL_AUTHOR_ID}/' module by '@{actor}'. "
                    f"Only repository maintainer(s) ({', '.join(sorted(allowed_actors))}) may modify "
                    f"modules/<game_id>/{OFFICIAL_AUTHOR_ID}/."
                )
            elif not expected_author_id or folder_author != expected_author_id:
                seen_flagged.add(norm)
                errors.append(
                    f"{norm}: unauthorized change to folder 'modules/{parts[1]}/{parts[2]}/' by '@{actor}'. "
                    f"Community contributors may only create or modify files under "
                    f"'modules/<game_id>/{expected_author_id}/' (matching your GitHub username)."
                )
    return errors


def _validate_module_directory(
    entry: Path,
    *,
    is_external: bool,
    require_signature: bool,
    seen_packages: dict[tuple[str, str], str],
    seen_exes: dict[str, tuple[str, str]],
    seen_game_aliases: dict[str, tuple[str, str]],
    game_id: str | None = None,
    author_id: str | None = None,
) -> tuple[bool, bool, bool, bool, list[str], list[str]]:
    """Validate one module folder and return (counted, has_panel, has_comp, signed_ext, errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    rel_entry = _display_path(entry)
    resolved_game_id = game_id or entry.name
    resolved_author_id = author_id

    if not SNAKE_CASE_RE.match(resolved_game_id):
        errors.append(
            f"{rel_entry}: game folder name '{resolved_game_id}' must be lowercase snake_case"
        )

    if resolved_author_id is not None:
        if not SNAKE_CASE_RE.match(resolved_author_id):
            errors.append(
                f"{rel_entry}: author folder name '{resolved_author_id}' must be lowercase snake_case"
            )
        elif resolved_author_id in RESERVED_AUTHOR_IDS and resolved_author_id != OFFICIAL_AUTHOR_ID:
            errors.append(
                f"{rel_entry}: reserved author folder name '{resolved_author_id}' is not allowed"
            )

    art_errs, art_warns = find_forbidden_artifacts(entry, is_external=is_external)
    errors.extend(art_errs)
    warnings.extend(art_warns)

    py_files = discover_python_files(entry)
    has_sig_file = (entry / EXTENSION_SIG_FILENAME).exists()
    is_extension_module = bool(py_files) or has_sig_file

    if is_extension_module and resolved_author_id is not None and resolved_author_id != OFFICIAL_AUTHOR_ID:
        errors.append(
            f"{rel_entry}: Python (.py) extensions and '{EXTENSION_SIG_FILENAME}' are only allowed in "
            f"official modules/<game_id>/{OFFICIAL_AUTHOR_ID}/ folders. {EXTENSION_POLICY_NOTE}"
        )

    allow_soundpacks_dir = (resolved_author_id == OFFICIAL_AUTHOR_ID) or (
        is_external and resolved_author_id is None
    )
    soundpacks_dir = entry / SOUNDPACKS_DIRNAME
    if allow_soundpacks_dir and soundpacks_dir.is_dir():
        errors.extend(_validate_official_soundpacks_dir(soundpacks_dir))

    if is_extension_module:
        for item in sorted(entry.rglob("*")):
            rel_from_mod = item.relative_to(entry)
            if any(part.startswith(".") for part in rel_from_mod.parts):
                continue
            if item.is_dir():
                continue
            if "__pycache__" in rel_from_mod.parts:
                continue
            if is_external and rel_from_mod.parts and rel_from_mod.parts[0] == "sounds":
                continue
            if allow_soundpacks_dir and rel_from_mod.parts and rel_from_mod.parts[0] == SOUNDPACKS_DIRNAME:
                continue
            if item.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                continue
            rel_item = _display_path(item)
            if rel_from_mod.parts and rel_from_mod.parts[0] in ("sounds", SOUNDPACKS_DIRNAME):
                errors.append(
                    f"{rel_item}: '{rel_from_mod.parts[0]}/' assets are only allowed inside official "
                    f"modules/<game_id>/{OFFICIAL_AUTHOR_ID}/{SOUNDPACKS_DIRNAME}/ (as .zip); "
                    "community sound packs must be self-hosted in your own GitHub repository"
                )
            elif item.parent == entry:
                if item.name not in ALLOWED_EXTENSION_ROOT_FILES and item.suffix != ".py":
                    if item.suffix.lower() in AUDIO_ARCHIVE_EXTENSIONS:
                        errors.append(
                            f"{rel_item}: audio/archive file '{item.name}' is not allowed here; "
                            f"official packs go in {SOUNDPACKS_DIRNAME}/*.zip and community sound packs "
                            "must be self-hosted in your own GitHub repository"
                        )
                    else:
                        errors.append(
                            f"{rel_item}: unsupported file '{item.name}' in extension module"
                        )
            elif item.suffix != ".py":
                if item.suffix.lower() in AUDIO_ARCHIVE_EXTENSIONS:
                    errors.append(
                        f"{rel_item}: audio/archive file '{item.name}' is not allowed here; "
                        f"official packs go in {SOUNDPACKS_DIRNAME}/*.zip and community sound packs "
                        "must be self-hosted in your own GitHub repository"
                    )
                else:
                    errors.append(
                        f"{rel_item}: only .py files are allowed in subdirectories of an extension module"
                    )
    else:
        for child in sorted(entry.iterdir()):
            if child.name.startswith("."):
                continue
            if is_external and child.is_dir() and child.name == "sounds":
                continue
            if allow_soundpacks_dir and child.is_dir() and child.name == SOUNDPACKS_DIRNAME:
                continue
            rel_child = _display_path(child)
            if child.is_dir():
                if child.name in ("sounds", SOUNDPACKS_DIRNAME):
                    errors.append(
                        f"{rel_child}: '{child.name}/' directory is not allowed in community module folders "
                        f"(allowed files are: {', '.join(sorted(ALLOWED_FILES))}); "
                        "community sound packs must be self-hosted in your own GitHub repository"
                    )
                elif child.name != "__pycache__":
                    errors.append(
                        f"{rel_child}: nested subdirectories are not allowed inside {rel_entry}/"
                    )
            elif child.name not in ALLOWED_FILES:
                if child.suffix.lower() in AUDIO_ARCHIVE_EXTENSIONS:
                    errors.append(
                        f"{rel_child}: audio/archive file '{child.name}' is not allowed in community module folders "
                        f"(allowed files are: {', '.join(sorted(ALLOWED_FILES))}); "
                        "community sound packs must be self-hosted in your own GitHub repository"
                    )
                elif child.suffix.lower() not in FORBIDDEN_BINARY_EXTENSIONS:
                    errors.append(
                        f"{rel_child}: unsupported file '{child.name}'; "
                        f"allowed files are: {', '.join(sorted(ALLOWED_FILES))}"
                    )

    module_json = entry / MODULE_FILENAME
    if not module_json.is_file():
        errors.append(f"{rel_entry}: missing required '{MODULE_FILENAME}'")
        return False, False, False, False, errors, warnings

    desktop_panel = entry / PANEL_FILENAME
    companion_panel = entry / COMPANION_FILENAME

    _mod_label, errs, mod_warns, mod_data = validate_module_json(
        module_json,
        resolved_game_id,
        panel_path=desktop_panel,
        companion_path=companion_panel,
        author_id=resolved_author_id,
    )
    errors.extend(errs)
    warnings.extend(mod_warns)

    pkg_key = (resolved_game_id, resolved_author_id or "")
    if pkg_key in seen_packages:
        errors.append(
            f"{rel_entry}: duplicate module package '{resolved_game_id}/{resolved_author_id or ''}' "
            f"(already defined in {seen_packages[pkg_key]})"
        )
    seen_packages[pkg_key] = rel_entry

    if isinstance(mod_data, dict):
        for proc in extract_process_names(mod_data):
            exe_key = proc.replace("\\", "/").split("/")[-1].strip().lower()
            if not exe_key:
                continue
            if exe_key in seen_exes:
                prev_game, prev_path = seen_exes[exe_key]
                if prev_game != resolved_game_id:
                    warnings.append(
                        f"{rel_entry}: executable '{proc}' is already claimed by game '{prev_game}' ({prev_path}); "
                        "check for typo or mismatched game_id folder"
                    )
            else:
                seen_exes[exe_key] = (resolved_game_id, rel_entry)

        game_ids = mod_data.get("game_ids")
        if isinstance(game_ids, list):
            for raw_alias in game_ids:
                alias_norm = str(raw_alias or "").strip().lower()
                if not alias_norm:
                    continue
                if alias_norm in seen_game_aliases:
                    prev_game, prev_path = seen_game_aliases[alias_norm]
                    if prev_game != resolved_game_id:
                        warnings.append(
                            f"{rel_entry}: game_ids alias '{alias_norm}' is already claimed by game '{prev_game}' ({prev_path})"
                        )
                else:
                    seen_game_aliases[alias_norm] = (resolved_game_id, rel_entry)

    has_panel = desktop_panel.is_file()
    if has_panel:
        errors.extend(validate_html_panel(desktop_panel))

    has_comp = companion_panel.is_file()
    if has_comp:
        errors.extend(validate_html_panel(companion_panel))

    hud_panel = entry / HUD_FILENAME
    if hud_panel.is_file():
        errors.extend(validate_html_panel(hud_panel))

    signed_ext = False
    if is_extension_module:
        if is_external and not has_sig_file and not require_signature:
            warnings.append(
                f"{rel_entry}: unsigned dev extension ({len(py_files)} .py file(s) without '{EXTENSION_SIG_FILENAME}'); "
                "sign with sign_extension.py before syncing to Soleneth-Modules"
            )
        elif resolved_author_id is None or resolved_author_id == OFFICIAL_AUTHOR_ID:
            ext_errs = validate_signed_extension(entry, resolved_game_id, py_files)
            errors.extend(ext_errs)
            if not ext_errs:
                signed_ext = True

    return True, has_panel, has_comp, signed_ext, errors, warnings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate Soleneth modules, HTML panels, manifest integrity, and signed extensions."
    )
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        type=Path,
        help="Validate an external module folder directly (repeatable).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat validation warnings as failures (exit code 1).",
    )
    parser.add_argument(
        "--require-signature",
        action="store_true",
        help="Require valid extension.sig.json even for external --target folders with .py files.",
    )
    parser.add_argument(
        "--pr-author",
        default="",
        help="GitHub login of the pull request author for official module authorization checks.",
    )
    parser.add_argument(
        "--base-ref",
        default="",
        help="Git base ref (e.g. origin/main) used with --pr-author to inspect changed files.",
    )
    parser.add_argument(
        "--official-actor",
        action="append",
        default=[],
        help="Allowed GitHub login for modifying modules/<game_id>/soleneth/ (repeatable).",
    )
    parser.add_argument(
        "--changed-file",
        action="append",
        default=[],
        help="Explicit changed file path for --pr-author permission checking (repeatable).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    all_errors: list[str] = []
    all_warnings: list[str] = []
    seen_packages: dict[tuple[str, str], str] = {}
    seen_exes: dict[str, tuple[str, str]] = {}
    seen_game_aliases: dict[str, tuple[str, str]] = {}
    module_count = 0
    desktop_panel_count = 0
    companion_panel_count = 0
    signed_extension_count = 0

    if args.pr_author or args.changed_file or args.base_ref:
        allowed_actors = (
            {a.strip().lower() for a in args.official_actor if a.strip()}
            if args.official_actor
            else set(OFFICIAL_GITHUB_ACTORS)
        )
        changed_paths, diff_errors = collect_changed_paths(args.base_ref, args.changed_file)
        all_errors.extend(diff_errors)
        if args.pr_author:
            all_errors.extend(
                check_pr_author_permissions(args.pr_author, changed_paths, allowed_actors)
            )

    if args.target:
        for raw_target in args.target:
            target_dir = raw_target.resolve()
            if not target_dir.exists() or not target_dir.is_dir():
                all_errors.append(
                    f"{raw_target}: --target path does not exist or is not a directory"
                )
                continue
            if target_dir.parent.parent.name == "modules":
                target_game_id = target_dir.parent.name
                target_author_id: str | None = target_dir.name
            else:
                target_game_id = target_dir.name
                target_author_id = None
            counted, has_panel, has_comp, signed_ext, errs, warns = _validate_module_directory(
                target_dir,
                is_external=True,
                require_signature=args.require_signature,
                seen_packages=seen_packages,
                seen_exes=seen_exes,
                seen_game_aliases=seen_game_aliases,
                game_id=target_game_id,
                author_id=target_author_id,
            )
            if counted:
                module_count += 1
            if has_panel:
                desktop_panel_count += 1
            if has_comp:
                companion_panel_count += 1
            if signed_ext:
                signed_extension_count += 1
            all_errors.extend(errs)
            all_warnings.extend(warns)
    else:
        if not MODULES_DIR.exists():
            print(f"[ERROR] Missing directory: {MODULES_DIR}", file=sys.stderr)
            return 1

        for game_dir in sorted(MODULES_DIR.iterdir()):
            if game_dir.name == "__pycache__":
                rel_entry = _display_path(game_dir)
                all_errors.append(
                    f"{rel_entry}: '__pycache__' directories are not allowed inside modules/ "
                    "(delete '__pycache__' before validating/committing)"
                )
                continue
            if game_dir.name.startswith("."):
                continue

            rel_game = _display_path(game_dir)
            if not game_dir.is_dir():
                if game_dir.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                    all_errors.append(
                        f"{rel_game}: forbidden compiled/binary file '{game_dir.suffix}' inside modules/"
                    )
                else:
                    all_errors.append(
                        f"{rel_game}: loose files are not allowed in modules/; "
                        f"place each pack inside modules/<game_id>/<author_id>/{MODULE_FILENAME}"
                    )
                continue

            game_id = game_dir.name
            if not SNAKE_CASE_RE.match(game_id):
                all_errors.append(
                    f"{rel_game}: game folder name '{game_id}' must be lowercase snake_case"
                )

            author_dirs: list[Path] = []
            for child in sorted(game_dir.iterdir()):
                if child.name == "__pycache__":
                    rel_child = _display_path(child)
                    all_errors.append(
                        f"{rel_child}: '__pycache__' directories are not allowed inside modules/ "
                        "(delete '__pycache__' before validating/committing)"
                    )
                    continue
                if child.name.startswith("."):
                    continue

                rel_child = _display_path(child)
                if not child.is_dir():
                    if child.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                        all_errors.append(
                            f"{rel_child}: forbidden compiled/binary file '{child.suffix}' inside modules/"
                        )
                    else:
                        all_errors.append(
                            f"{rel_child}: loose files are not allowed directly inside {rel_game}/; "
                            f"place each pack inside modules/{game_id}/<author_id>/{MODULE_FILENAME}"
                        )
                    continue
                author_dirs.append(child)

            if not author_dirs:
                all_errors.append(
                    f"{rel_game}: game folder must contain at least one <author_id> subfolder "
                    f"(e.g. modules/{game_id}/<author_id>/{MODULE_FILENAME})"
                )
                continue

            for author_dir in author_dirs:
                counted, has_panel, has_comp, signed_ext, errs, warns = _validate_module_directory(
                    author_dir,
                    is_external=False,
                    require_signature=True,
                    seen_packages=seen_packages,
                    seen_exes=seen_exes,
                    seen_game_aliases=seen_game_aliases,
                    game_id=game_id,
                    author_id=author_dir.name,
                )
                if counted:
                    module_count += 1
                if has_panel:
                    desktop_panel_count += 1
                if has_comp:
                    companion_panel_count += 1
                if signed_ext:
                    signed_extension_count += 1
                all_errors.extend(errs)
                all_warnings.extend(warns)

        if module_count == 0:
            all_warnings.append("modules/: no module folders found")

        index_path = REPO_ROOT / "index.json"
        if index_path.is_file():
            idx_errs, idx_warns = validate_index_json(index_path)
            all_errors.extend(idx_errs)
            all_warnings.extend(idx_warns)

    if all_warnings:
        print("Module validation WARNINGS:\n", file=sys.stderr)
        for warn in all_warnings:
            print(f"  [WARN] {warn}", file=sys.stderr)
        print("", file=sys.stderr)

    if all_errors:
        print("Module validation FAILED:\n", file=sys.stderr)
        for err in all_errors:
            print(f"  [ERROR] {err}", file=sys.stderr)
        print(
            f"\nSUMMARY: {module_count} module(s), {desktop_panel_count} desktop panel(s), "
            f"{companion_panel_count} companion panel(s), {signed_extension_count} signed extension(s) — "
            f"{len(all_errors)} error(s), {len(all_warnings)} warning(s).",
            file=sys.stderr,
        )
        return 1

    if args.strict and all_warnings:
        print(
            "Module validation FAILED (--strict mode treats warnings as failures).\n"
            f"SUMMARY: {module_count} module(s), {desktop_panel_count} desktop panel(s), "
            f"{companion_panel_count} companion panel(s), {signed_extension_count} signed extension(s) — "
            f"0 error(s), {len(all_warnings)} warning(s).",
            file=sys.stderr,
        )
        return 1

    print(
        f"OK: Validated {module_count} module(s), {desktop_panel_count} desktop panel(s), "
        f"{companion_panel_count} companion panel(s), and {signed_extension_count} signed extension(s) "
        f"({len(all_errors)} error(s), {len(all_warnings)} warning(s))."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
