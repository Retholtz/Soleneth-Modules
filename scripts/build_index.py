#!/usr/bin/env python3
"""Rebuild root index.json from modules/<game_id>/<author_id>/."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from validate_modules import (
    COMPANION_FILENAME,
    EXTENSION_SIG_FILENAME,
    HUD_FILENAME,
    MODULE_FILENAME,
    MODULES_DIR,
    OFFICIAL_AUTHOR_ID,
    PANEL_FILENAME,
    REPO_ROOT,
    _resolve_local_official_soundpack,
    discover_python_files,
    extract_module_id,
    extract_module_name,
    extract_process_names,
)

INDEX_PATH = REPO_ROOT / "index.json"
RAW_BASE_URL = "https://raw.githubusercontent.com/Retholtz/Soleneth-Modules/main"


def _git_last_updated_iso(rel_paths: list[str]) -> str:
    """Return ISO-8601 committer timestamp for the first path with git history, else ''."""
    for rel_path in rel_paths:
        try:
            proc = subprocess.run(
                ["git", "log", "-1", "--format=%cI", "--", rel_path],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except OSError:
            return ""
        if proc.returncode == 0:
            ts = (proc.stdout or "").strip()
            if ts:
                return ts
    return ""


def _extract_sound_packs(
    data: dict[str, Any],
    *,
    author_dir: Path | None = None,
    game_folder: str | None = None,
    official: bool = False,
) -> dict[str, dict[str, Any]]:
    """Extract and normalize game-agnostic sound_packs metadata sorted by pack key."""
    raw_packs = data.get("sound_packs")
    if not isinstance(raw_packs, dict) or not raw_packs:
        return {}

    normalized: dict[str, dict[str, Any]] = {}
    for pack_key in sorted(raw_packs.keys()):
        raw = raw_packs[pack_key]
        if not isinstance(raw, dict):
            continue
        pack_id = str(raw.get("id") or pack_key).strip()
        if not pack_id:
            continue
        download_url = str(raw.get("download_url") or "").strip()
        sha256_val = str(raw.get("sha256") or "").strip().lower()
        if official and author_dir is not None and game_folder and download_url:
            local_zip = _resolve_local_official_soundpack(download_url, author_dir, game_folder)
            if local_zip is not None and local_zip.is_file():
                actual_sha = hashlib.sha256(local_zip.read_bytes()).hexdigest().lower()
                if not sha256_val:
                    sha256_val = actual_sha
                elif sha256_val != actual_sha:
                    raise ValueError(
                        f"sound_packs['{pack_key}'].sha256 mismatch for '{local_zip}' "
                        f"(manifest={sha256_val}, disk={actual_sha})"
                    )
        entry: dict[str, Any] = {
            "id": pack_id,
            "label": str(raw.get("label") or pack_id).strip(),
            "version": str(raw.get("version") or "1.0.0").strip(),
            "subdir": str(raw.get("subdir") or "").strip(),
            "download_url": download_url,
            "sha256": sha256_val,
        }
        for opt_str in ("category", "description", "license", "notes"):
            val = raw.get(opt_str)
            if isinstance(val, str) and val.strip():
                entry[opt_str] = val.strip()
        tags = raw.get("tags")
        if isinstance(tags, list):
            clean_tags = [str(t).strip() for t in tags if isinstance(t, str) and t.strip()]
            if clean_tags:
                entry["tags"] = clean_tags
        size_bytes = raw.get("size_bytes")
        if isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and size_bytes > 0:
            entry["size_bytes"] = size_bytes
        normalized[pack_key] = entry
    return normalized


def _compute_stats_and_features(
    data: dict[str, Any],
    *,
    official: bool,
    has_panel: bool,
    has_companion_panel: bool,
    has_hud: bool,
    has_extension: bool,
    sound_pack_count: int = 0,
    has_ship_pets: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    tel = data.get("telemetry") if isinstance(data.get("telemetry"), dict) else {}
    provider_type = str(tel.get("provider_type") or "").strip().lower()
    adapter = str(tel.get("adapter") or "").strip().lower()
    telemetry_provider = provider_type or adapter or "none"

    keybinds = data.get("keybinds") if isinstance(data.get("keybinds"), dict) else {}
    binds_scanner = data.get("binds_scanner") if isinstance(data.get("binds_scanner"), dict) else {}
    scanner_actions = (
        binds_scanner.get("actions") if isinstance(binds_scanner.get("actions"), dict) else {}
    )
    triggers = data.get("default_triggers") if isinstance(data.get("default_triggers"), list) else []
    sequences = data.get("sequences") if isinstance(data.get("sequences"), dict) else {}
    vr_presets = (
        data.get("default_vr_presets") if isinstance(data.get("default_vr_presets"), dict) else {}
    )
    companion_tabs = data.get("companion_tabs") if isinstance(data.get("companion_tabs"), list) else []
    hud_tabs = data.get("hud_tabs") if isinstance(data.get("hud_tabs"), list) else []
    roster = (
        data.get("default_character_roster")
        if isinstance(data.get("default_character_roster"), list)
        else []
    )
    pois = data.get("default_pois") if isinstance(data.get("default_pois"), list) else []

    features: list[str] = []
    if official:
        features.append("Official")
    if has_panel:
        features.append("Desktop Panel")
    if has_companion_panel:
        features.append("Phone Companion")
    if has_hud:
        features.append("HUD Overlay")
    if has_extension:
        features.append("Signed Extension")

    if provider_type == "vision_hud":
        features.append("Vision HUD")
    elif provider_type == "localhost_http":
        features.append("HTTP Telemetry")
    elif provider_type == "native_file" or (adapter and adapter != "none"):
        features.append("Live Telemetry")

    if scanner_actions:
        features.append("Keybind Scanner")
    if triggers:
        features.append("Voice Triggers")
    if vr_presets:
        features.append("VR Presets")
    if roster:
        features.append("Character Roster")
    if companion_tabs:
        features.append("Companion Deck")
    if sound_pack_count > 0:
        features.append("Sound Packs")
    if has_ship_pets:
        features.append("Ship Pets")

    stats: dict[str, Any] = {
        "telemetry_provider": telemetry_provider,
        "trigger_count": len(triggers),
        "keybind_count": len(keybinds) + len(scanner_actions),
        "sequence_count": len(sequences),
        "vr_preset_count": len(vr_presets),
        "companion_tab_count": len(companion_tabs),
        "hud_tab_count": len(hud_tabs),
        "character_count": len(roster),
        "poi_count": len(pois),
        "sound_pack_count": sound_pack_count,
    }
    return stats, features


def _build_entry(game_dir: Path, author_dir: Path) -> dict[str, Any] | None:
    module_file = author_dir / MODULE_FILENAME
    if not module_file.is_file():
        return None

    data = json.loads(module_file.read_text(encoding="utf-8"))
    game_folder = game_dir.name
    author_id = author_dir.name
    game_id = extract_module_id(data) or game_folder
    official = author_id == OFFICIAL_AUTHOR_ID
    package_id = f"{game_id}/{author_id}"
    compat_id = game_id if official else f"{game_id}__{author_id}"
    default_panel_label = str(data.get("panel_label") or "Dashboard").strip()
    base_raw = f"{RAW_BASE_URL}/modules/{game_folder}/{author_id}"

    raw_game_ids = data.get("game_ids")
    game_ids = (
        [str(g).strip() for g in raw_game_ids if str(g).strip()]
        if isinstance(raw_game_ids, list)
        else []
    )

    updated_at = _git_last_updated_iso(
        [f"modules/{game_folder}/{author_id}", f"modules/{game_folder}"]
    )

    desktop_panel = author_dir / PANEL_FILENAME
    has_panel = desktop_panel.is_file()

    companion_panel = author_dir / COMPANION_FILENAME
    has_companion_panel = companion_panel.is_file()

    hud_panel = author_dir / HUD_FILENAME
    has_hud = hud_panel.is_file()

    py_files = discover_python_files(author_dir)
    sig_file = author_dir / EXTENSION_SIG_FILENAME
    has_extension = bool(official and sig_file.is_file() and py_files)

    sound_packs = _extract_sound_packs(
        data,
        author_dir=author_dir,
        game_folder=game_folder,
        official=official,
    )
    has_sound_packs = bool(sound_packs)

    raw_ship_pets = data.get("ship_pets")
    has_ship_pets = bool(isinstance(raw_ship_pets, dict) and raw_ship_pets.get("enabled"))

    stats, features = _compute_stats_and_features(
        data,
        official=official,
        has_panel=has_panel,
        has_companion_panel=has_companion_panel,
        has_hud=has_hud,
        has_extension=has_extension,
        sound_pack_count=len(sound_packs),
        has_ship_pets=has_ship_pets,
    )

    entry: dict[str, Any] = {
        "id": compat_id,
        "package_id": package_id,
        "game_id": game_id,
        "author_id": author_id,
        "official": official,
        "name": extract_module_name(data) or game_id,
        "version": str(data.get("version", "1.0.0")).strip(),
        "description": str(data.get("description", "")).strip(),
        "author": str(data.get("author", "Community")).strip(),
        "updated_at": updated_at,
        "process_names": extract_process_names(data),
        "download_url": f"{base_raw}/{MODULE_FILENAME}",
        "has_panel": has_panel,
        "has_companion_panel": has_companion_panel,
        "has_hud": has_hud,
        "has_extension": has_extension,
        "has_sound_packs": has_sound_packs,
        "has_ship_pets": has_ship_pets,
        "features": features,
        "stats": stats,
    }
    if game_ids:
        entry["game_ids"] = game_ids

    if has_panel:
        entry["panel_label"] = default_panel_label
        entry["panel_url"] = f"{base_raw}/{PANEL_FILENAME}"

    if has_companion_panel:
        companion_label = str(
            data.get("companion_panel_label") or data.get("panel_label") or "Deck"
        ).strip()
        entry["companion_panel_label"] = companion_label
        entry["companion_panel_url"] = f"{base_raw}/{COMPANION_FILENAME}"

    if has_hud:
        entry["hud_url"] = f"{base_raw}/{HUD_FILENAME}"

    if has_extension:
        entry["extension_sig_url"] = f"{base_raw}/{EXTENSION_SIG_FILENAME}"
        entry["extension_files"] = {
            rel_path: f"{base_raw}/{rel_path}" for rel_path in sorted(py_files.keys())
        }

    if has_sound_packs:
        entry["sound_packs"] = sound_packs

    return entry


def build_catalog() -> dict[str, Any]:
    entries: list[dict[str, Any]] = []

    for game_dir in sorted(MODULES_DIR.iterdir()):
        if not game_dir.is_dir() or game_dir.name.startswith(".") or game_dir.name == "__pycache__":
            continue
        for author_dir in sorted(game_dir.iterdir()):
            if (
                not author_dir.is_dir()
                or author_dir.name.startswith(".")
                or author_dir.name == "__pycache__"
            ):
                continue
            entry = _build_entry(game_dir, author_dir)
            if entry is not None:
                entries.append(entry)

    entries.sort(
        key=lambda item: (item["game_id"], 0 if item["official"] else 1, item["author_id"])
    )
    return {
        "schema_version": 1,
        "modules": entries,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Soleneth-Modules index.json")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit with non-zero status if index.json is out of date.",
    )
    args = parser.parse_args()

    rendered = json.dumps(build_catalog(), indent=2, ensure_ascii=False) + "\n"

    if args.check:
        current = INDEX_PATH.read_text(encoding="utf-8") if INDEX_PATH.exists() else ""
        if current != rendered:
            print(
                "ERROR: index.json is out of date. Run scripts/build_index.py.",
                file=sys.stderr,
            )
            return 1
        print("OK: index.json is up to date.")
        return 0

    with open(INDEX_PATH, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(rendered)
    print(f"Wrote {INDEX_PATH.relative_to(REPO_ROOT)} cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
