#!/usr/bin/env python3
"""Rebuild root index.json from modules/<game_id>/."""

from __future__ import annotations

import argparse
import json
import sys

from validate_modules import (
    COMPANION_FILENAME,
    EXTENSION_SIG_FILENAME,
    MODULE_FILENAME,
    MODULES_DIR,
    PANEL_FILENAME,
    REPO_ROOT,
    discover_python_files,
    extract_module_id,
    extract_module_name,
    extract_process_names,
)

INDEX_PATH = REPO_ROOT / "index.json"
RAW_BASE_URL = "https://raw.githubusercontent.com/Retholtz/Soleneth-Modules/main"


def build_catalog() -> dict:
    entries: list[dict] = []

    for mod_dir in sorted(MODULES_DIR.iterdir()):
        if not mod_dir.is_dir() or mod_dir.name.startswith("."):
            continue

        module_file = mod_dir / MODULE_FILENAME
        if not module_file.is_file():
            continue

        data = json.loads(module_file.read_text(encoding="utf-8"))
        folder_id = mod_dir.name
        module_id = extract_module_id(data) or folder_id
        default_panel_label = str(data.get("panel_label") or "Dashboard").strip()

        entry: dict = {
            "id": module_id,
            "name": extract_module_name(data) or module_id,
            "version": str(data.get("version", "1.0.0")).strip(),
            "description": str(data.get("description", "")).strip(),
            "author": str(data.get("author", "Community")).strip(),
            "process_names": extract_process_names(data),
            "download_url": f"{RAW_BASE_URL}/modules/{folder_id}/{MODULE_FILENAME}",
            "has_panel": False,
            "has_companion_panel": False,
            "has_extension": False,
        }

        desktop_panel = mod_dir / PANEL_FILENAME
        if desktop_panel.is_file():
            entry["has_panel"] = True
            entry["panel_label"] = default_panel_label
            entry["panel_url"] = f"{RAW_BASE_URL}/modules/{folder_id}/{PANEL_FILENAME}"

        companion_panel = mod_dir / COMPANION_FILENAME
        if companion_panel.is_file():
            companion_label = str(
                data.get("companion_panel_label") or data.get("panel_label") or "Deck"
            ).strip()
            entry["has_companion_panel"] = True
            entry["companion_panel_label"] = companion_label
            entry["companion_panel_url"] = (
                f"{RAW_BASE_URL}/modules/{folder_id}/{COMPANION_FILENAME}"
            )

        py_files = discover_python_files(mod_dir)
        sig_file = mod_dir / EXTENSION_SIG_FILENAME
        if sig_file.is_file() and py_files:
            entry["has_extension"] = True
            entry["extension_sig_url"] = (
                f"{RAW_BASE_URL}/modules/{folder_id}/{EXTENSION_SIG_FILENAME}"
            )
            entry["extension_files"] = {
                rel_path: f"{RAW_BASE_URL}/modules/{folder_id}/{rel_path}"
                for rel_path in sorted(py_files.keys())
            }

        entries.append(entry)

    entries.sort(key=lambda item: item["id"])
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