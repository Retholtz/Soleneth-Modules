"""Unit tests for scripts/validate_modules.py."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import validate_modules  # noqa: E402


PANEL_HTML_FIXTURE = """<!DOCTYPE html>
<html>
<body>
  <div id="pane-bridge"></div>
  <div id="pane-route"></div>
  <div id="pane-materials"></div>
  <script>
    const TAB_ALIASES = {
      bridge: 'bridge',
      route: 'route',
      plotter: 'route',
      shopping: 'materials'
    };
  </script>
</body>
</html>
"""

COMPANION_HTML_FIXTURE = """<!DOCTYPE html>
<html>
<body>
  <section id="pane-controls"></section>
  <section id="pane-cargo"></section>
  <section id="pane-route"></section>
  <script>
    const TAB_ALIASES = {
      controls: 'controls',
      inventory: 'cargo',
      plotter: 'route'
    };
  </script>
</body>
</html>
"""


def make_base_manifest(module_id: str = "sample_game") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "module_id": module_id,
        "display_name": "Sample Game",
        "version": "1.0.0",
        "author": "Test",
        "description": "Test module manifest.",
        "executables": ["SampleGame.exe"],
        "default_vr_presets": {
            "Combat": {"name": "Combat"},
            "Docked": {"name": "Docked"},
        },
        "binds_scanner": {
            "actions": {
                "DeployHardpointToggle": {
                    "phrase": "deploy hardpoints",
                    "aliases": ["retract hardpoints"],
                },
                "SetSpeed100": {
                    "phrase": "full throttle",
                    "aliases": ["throttle 100"],
                },
            }
        },
        "sequences": {
            "attack prep": {
                "aliases": ["combat prep"],
                "steps": [
                    {"action": "trigger_bind", "phrase": "deploy hardpoints"},
                    {"action": "wait", "ms": 100},
                ],
            }
        },
        "default_triggers": [
            {
                "id": "auto_attack_prep",
                "name": "Auto Attack Prep",
                "event": "UnderAttack",
                "condition": "",
                "action_type": "keybind",
                "phrase": "deploy hardpoints",
                "cooldown_sec": 10,
                "enabled": True,
            },
            {
                "id": "vr_preset_combat",
                "name": "VR Combat",
                "event": "UnderAttack",
                "condition": "",
                "action_type": "vr_hud_preset",
                "preset_name": "Combat",
                "cooldown_sec": 3,
                "enabled": True,
            },
            {
                "id": "auto_switch_route",
                "name": "Switch Route Tab",
                "event": "RoutePlotted",
                "condition": "",
                "action_type": "panel_switch_tab",
                "tab": "route",
                "cooldown_sec": 5,
                "enabled": True,
            },
        ],
        "panel_tab_aliases": {
            "plotter": ["plotter", "Route"],
            "shopping": ["shopping", "Shopping"],
        },
        "companion_tabs": [
            {"id": "controls", "label": "Controls"},
            {"id": "inventory", "label": "Cargo"},
            {"id": "plotter", "label": "Route"},
        ],
    }


def sign_dir(module_dir: Path, private_key: Ed25519PrivateKey) -> None:
    files_map: dict[str, str] = {}
    for py_path in sorted(module_dir.rglob("*.py")):
        rel = py_path.relative_to(module_dir).as_posix()
        files_map[rel] = hashlib.sha256(py_path.read_bytes()).hexdigest()
    payload = {
        "schema_version": 1,
        "module_id": module_dir.name,
        "algorithm": "ed25519",
        "files": dict(sorted(files_map.items())),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig_b64 = base64.b64encode(private_key.sign(canonical)).decode("ascii")
    (module_dir / "extension.sig.json").write_text(
        json.dumps({**payload, "signature": sig_b64}, indent=2) + "\n",
        encoding="utf-8",
    )


class ValidateModulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo_dir = self.tmp_path / "repo"
        self.modules_dir = self.repo_dir / "modules"
        self.modules_dir.mkdir(parents=True)

        self.private_key = Ed25519PrivateKey.generate()
        raw_pub = self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.public_key_b64 = base64.b64encode(raw_pub).decode("ascii")

        self._orig_repo_root = validate_modules.REPO_ROOT
        self._orig_modules_dir = validate_modules.MODULES_DIR
        self._orig_pub_key = validate_modules.OFFICIAL_PUBLIC_KEY_B64

        validate_modules.REPO_ROOT = self.repo_dir
        validate_modules.MODULES_DIR = self.modules_dir
        validate_modules.OFFICIAL_PUBLIC_KEY_B64 = self.public_key_b64

    def tearDown(self) -> None:
        validate_modules.REPO_ROOT = self._orig_repo_root
        validate_modules.MODULES_DIR = self._orig_modules_dir
        validate_modules.OFFICIAL_PUBLIC_KEY_B64 = self._orig_pub_key
        self._tmp.cleanup()

    def _run_validator(self, argv: list[str] | None = None) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = validate_modules.main(argv if argv is not None else [])
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _write_module(
        self,
        parent_dir: Path,
        module_id: str = "sample_game",
        manifest: dict[str, Any] | None = None,
        with_panels: bool = True,
    ) -> Path:
        mod_dir = parent_dir / module_id
        mod_dir.mkdir(parents=True, exist_ok=True)
        data = manifest if manifest is not None else make_base_manifest(module_id)
        (mod_dir / "module.json").write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        if with_panels:
            (mod_dir / "panel.html").write_text(PANEL_HTML_FIXTURE, encoding="utf-8")
            (mod_dir / "companion.html").write_text(COMPANION_HTML_FIXTURE, encoding="utf-8")
        return mod_dir

    def test_clean_module_passes_repo_and_target_modes(self) -> None:
        mod_dir = self._write_module(self.modules_dir)
        rc, out, err = self._run_validator([])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("0 error(s), 0 warning(s)", out)

        ext_dir = self.tmp_path / "external"
        target_mod = self._write_module(ext_dir)
        rc_t, out_t, err_t = self._run_validator(["--target", str(target_mod)])
        self.assertEqual(rc_t, 0, msg=err_t)
        self.assertIn("0 error(s), 0 warning(s)", out_t)

        # Signed extension in repo mode also passes cleanly.
        (mod_dir / "extension.py").write_text("VALUE = 1\n", encoding="utf-8")
        sign_dir(mod_dir, self.private_key)
        rc_s, out_s, err_s = self._run_validator([])
        self.assertEqual(rc_s, 0, msg=err_s)
        self.assertIn("1 signed extension(s)", out_s)

    def test_duplicate_trigger_id_and_duplicate_sequence_id_fail(self) -> None:
        manifest = make_base_manifest()
        manifest["default_triggers"].append(dict(manifest["default_triggers"][0]))
        mod_dir = self._write_module(self.modules_dir, manifest=manifest)

        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR]", err)
        self.assertIn("duplicate id 'auto_attack_prep'", err)

        # Duplicate raw JSON key inside sequences must also fail.
        raw_text = (mod_dir / "module.json").read_text(encoding="utf-8")
        clean_manifest = make_base_manifest()
        (mod_dir / "module.json").write_text(
            json.dumps(clean_manifest, indent=2).replace(
                '"attack prep": {',
                '"attack prep": {"steps": [{"action": "wait", "ms": 10}]},\n    "attack prep": {',
                1,
            ),
            encoding="utf-8",
        )
        rc_seq, _, err_seq = self._run_validator([])
        self.assertEqual(rc_seq, 1)
        self.assertIn("[ERROR]", err_seq)
        self.assertIn("duplicate JSON key 'attack prep'", err_seq)
        self.assertTrue(raw_text)

    def test_unknown_binds_action_in_macro_or_trigger_fails(self) -> None:
        manifest = make_base_manifest()
        manifest["default_triggers"][0]["phrase"] = "deploy_hardponts_typo"
        manifest["sequences"]["attack prep"]["steps"][0]["phrase"] = "missing_bind_typo"
        self._write_module(self.modules_dir, manifest=manifest)

        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR]", err)
        self.assertIn("deploy_hardponts_typo", err)
        self.assertIn("missing_bind_typo", err)

    def test_cooldown_errors_and_missing_cooldown_warnings(self) -> None:
        # Negative cooldown -> hard error
        manifest_neg = make_base_manifest()
        manifest_neg["default_triggers"][0]["cooldown_sec"] = -5
        self._write_module(self.modules_dir, manifest=manifest_neg)
        rc_neg, _, err_neg = self._run_validator([])
        self.assertEqual(rc_neg, 1)
        self.assertIn("[ERROR]", err_neg)
        self.assertIn("cannot be negative", err_neg)

        # Non-numeric cooldown -> hard error
        manifest_str = make_base_manifest()
        manifest_str["default_triggers"][0]["cooldown_sec"] = "ten"
        self._write_module(self.modules_dir, manifest=manifest_str)
        rc_str, _, err_str = self._run_validator([])
        self.assertEqual(rc_str, 1)
        self.assertIn("[ERROR]", err_str)
        self.assertIn("must be a finite number", err_str)

        # Missing cooldown on enabled trigger -> warning (0 default, 1 under --strict)
        manifest_warn = make_base_manifest()
        del manifest_warn["default_triggers"][0]["cooldown_sec"]
        self._write_module(self.modules_dir, manifest=manifest_warn)

        rc_w, out_w, err_w = self._run_validator([])
        self.assertEqual(rc_w, 0, msg=err_w)
        self.assertIn("[WARN]", err_w)
        self.assertIn("1 warning(s)", out_w)

        rc_strict, _, err_strict = self._run_validator(["--strict"])
        self.assertEqual(rc_strict, 1)
        self.assertIn("--strict", err_strict)

    def test_invalid_vr_hud_preset_target_fails(self) -> None:
        manifest = make_base_manifest()
        manifest["default_triggers"][1]["preset_name"] = "NonExistentPreset"
        self._write_module(self.modules_dir, manifest=manifest)

        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR]", err)
        self.assertIn("unknown vr_hud_preset 'NonExistentPreset'", err)

    def test_broken_panel_tab_aliases_companion_tabs_and_switch_tab_fail(self) -> None:
        manifest = make_base_manifest()
        manifest["panel_tab_aliases"]["bad_alias"] = ["missing_pane", "Missing"]
        manifest["companion_tabs"].append({"id": "ghost_tab", "label": "Ghost"})
        manifest["default_triggers"][2]["tab"] = "phantom_pane"
        self._write_module(self.modules_dir, manifest=manifest)

        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("missing_pane", err)
        self.assertIn("ghost_tab", err)
        self.assertIn("phantom_pane", err)

    def test_external_target_unsigned_behavior_and_strict_flags(self) -> None:
        ext_root = self.tmp_path / "ext_modules"
        target_mod = self._write_module(ext_root)
        (target_mod / "extension.py").write_text("DEV = True\n", encoding="utf-8")

        # Default --target on unsigned dev folder: WARN, exit 0
        rc_def, out_def, err_def = self._run_validator(["--target", str(target_mod)])
        self.assertEqual(rc_def, 0, msg=err_def)
        self.assertIn("[WARN]", err_def)
        self.assertIn("unsigned dev extension", err_def)
        self.assertIn("1 warning(s)", out_def)

        # --require-signature -> exit 1
        rc_req, _, err_req = self._run_validator(
            ["--target", str(target_mod), "--require-signature"]
        )
        self.assertEqual(rc_req, 1)
        self.assertIn("[ERROR]", err_req)

        # --strict -> exit 1
        rc_strict, _, err_strict = self._run_validator(
            ["--target", str(target_mod), "--strict"]
        )
        self.assertEqual(rc_strict, 1)
        self.assertIn("--strict", err_strict)

        # Signed --target -> exit 0 even with --require-signature and --strict
        sign_dir(target_mod, self.private_key)
        rc_signed, out_signed, err_signed = self._run_validator(
            ["--target", str(target_mod), "--require-signature", "--strict"]
        )
        self.assertEqual(rc_signed, 0, msg=err_signed)
        self.assertIn("1 signed extension(s)", out_signed)


if __name__ == "__main__":
    unittest.main()
