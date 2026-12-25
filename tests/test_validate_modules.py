"""Unit tests for scripts/validate_modules.py, scripts/build_index.py, and scripts/sign_extension.py."""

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

import build_index  # noqa: E402
import sign_extension  # noqa: E402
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

HUD_HTML_FIXTURE = """<!DOCTYPE html>
<html>
<body>
  <div id="pane-route"></div>
</body>
</html>
"""


def make_base_manifest(
    module_id: str = "sample_game",
    *,
    author: str = "CommunityDev",
    executables: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "module_id": module_id,
        "display_name": "Sample Game",
        "version": "1.0.0",
        "author": author,
        "description": "Test module manifest.",
        "executables": executables if executables is not None else ["SampleGame.exe"],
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


def sign_dir(
    module_dir: Path,
    private_key: Ed25519PrivateKey,
    *,
    module_id: str | None = None,
) -> None:
    files_map: dict[str, str] = {}
    for py_path in sorted(module_dir.rglob("*.py")):
        rel = py_path.relative_to(module_dir).as_posix()
        files_map[rel] = hashlib.sha256(py_path.read_bytes()).hexdigest()
    resolved_id = module_id or (
        module_dir.parent.name if module_dir.parent.parent.name == "modules" else module_dir.name
    )
    payload = {
        "schema_version": 1,
        "module_id": resolved_id,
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
        self._orig_build_repo_root = build_index.REPO_ROOT
        self._orig_build_modules_dir = build_index.MODULES_DIR

        validate_modules.REPO_ROOT = self.repo_dir
        validate_modules.MODULES_DIR = self.modules_dir
        validate_modules.OFFICIAL_PUBLIC_KEY_B64 = self.public_key_b64
        build_index.REPO_ROOT = self.repo_dir
        build_index.MODULES_DIR = self.modules_dir

    def tearDown(self) -> None:
        validate_modules.REPO_ROOT = self._orig_repo_root
        validate_modules.MODULES_DIR = self._orig_modules_dir
        validate_modules.OFFICIAL_PUBLIC_KEY_B64 = self._orig_pub_key
        build_index.REPO_ROOT = self._orig_build_repo_root
        build_index.MODULES_DIR = self._orig_build_modules_dir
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
        author_id: str | None = "community_dev",
        manifest: dict[str, Any] | None = None,
        with_panels: bool = True,
        with_hud: bool = False,
    ) -> Path:
        mod_dir = parent_dir / module_id / author_id if author_id else parent_dir / module_id
        mod_dir.mkdir(parents=True, exist_ok=True)
        default_author = "Soleneth" if author_id == "soleneth" else "CommunityDev"
        data = (
            manifest
            if manifest is not None
            else make_base_manifest(module_id, author=default_author)
        )
        (mod_dir / "module.json").write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        if with_panels:
            (mod_dir / "panel.html").write_text(PANEL_HTML_FIXTURE, encoding="utf-8")
            (mod_dir / "companion.html").write_text(COMPANION_HTML_FIXTURE, encoding="utf-8")
        if with_hud:
            (mod_dir / "hud.html").write_text(HUD_HTML_FIXTURE, encoding="utf-8")
        return mod_dir

    def test_clean_module_passes_repo_and_target_modes(self) -> None:
        self._write_module(self.modules_dir, author_id="community_dev")
        rc, out, err = self._run_validator([])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("0 error(s), 0 warning(s)", out)

        ext_dir = self.tmp_path / "external"
        target_mod = self._write_module(ext_dir, author_id=None)
        rc_t, out_t, err_t = self._run_validator(["--target", str(target_mod)])
        self.assertEqual(rc_t, 0, msg=err_t)
        self.assertIn("0 error(s), 0 warning(s)", out_t)

        # Signed extension inside official soleneth/ folder passes cleanly.
        official_dir = self._write_module(self.modules_dir, author_id="soleneth")
        (official_dir / "extension.py").write_text("VALUE = 1\n", encoding="utf-8")
        sign_dir(official_dir, self.private_key, module_id="sample_game")
        rc_s, out_s, err_s = self._run_validator([])
        self.assertEqual(rc_s, 0, msg=err_s)
        self.assertIn("1 signed extension(s)", out_s)

    def test_multiple_authors_same_game_pass_without_warning(self) -> None:
        self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="soleneth",
            manifest=make_base_manifest(
                "star_citizen", author="Soleneth", executables=["StarCitizen.exe"]
            ),
        )
        self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="joe",
            manifest=make_base_manifest(
                "star_citizen", author="Joe", executables=["StarCitizen.exe"]
            ),
        )
        self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="sally",
            manifest=make_base_manifest(
                "star_citizen", author="Sally", executables=["StarCitizen.exe"]
            ),
        )
        rc, out, err = self._run_validator(["--strict"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Validated 3 module(s)", out)
        self.assertIn("0 error(s), 0 warning(s)", out)

    def test_legacy_flat_layout_fails_in_repo_mode(self) -> None:
        self._write_module(self.modules_dir, module_id="sample_game", author_id=None)
        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR]", err)
        self.assertIn("loose files are not allowed directly inside modules/sample_game/", err)
        self.assertIn("must contain at least one <author_id> subfolder", err)

    def test_anti_spoofing_reserved_author_names_and_extensions(self) -> None:
        # Reserved author folder names fail
        for reserved in ("official", "soleneth_official", "retholtz"):
            self._write_module(
                self.modules_dir,
                module_id=f"game_{reserved}",
                author_id=reserved,
                manifest=make_base_manifest(f"game_{reserved}", author="Someone"),
            )
        rc_res, _, err_res = self._run_validator([])
        self.assertEqual(rc_res, 1)
        self.assertIn("reserved author folder name 'official'", err_res)
        self.assertIn("reserved author folder name 'soleneth_official'", err_res)
        self.assertIn("reserved author folder name 'retholtz'", err_res)

        # Community spoofing display name, official flag, and .py extension all fail
        spoof_dir = self._write_module(
            self.modules_dir,
            module_id="spoof_game",
            author_id="attacker",
            manifest={
                **make_base_manifest("spoof_game", author="Soleneth Official"),
                "official": True,
            },
        )
        (spoof_dir / "extension.py").write_text("EVIL = True\n", encoding="utf-8")
        rc_sp, _, err_sp = self._run_validator([])
        self.assertEqual(rc_sp, 1)
        self.assertIn("cannot spoof reserved official author name", err_sp)
        self.assertIn("may be marked official", err_sp)
        self.assertIn("only allowed in official modules/<game_id>/soleneth/", err_sp)

        # Official folder with non-Soleneth author string fails
        self._write_module(
            self.modules_dir,
            module_id="mismatch_official",
            author_id="soleneth",
            manifest=make_base_manifest("mismatch_official", author="Impostor"),
        )
        rc_off, _, err_off = self._run_validator([])
        self.assertEqual(rc_off, 1)
        self.assertIn("must use author 'Soleneth'", err_off)

    def test_pr_author_permission_gate(self) -> None:
        self._write_module(self.modules_dir, module_id="sample_game", author_id="joe_pilot")

        # Non-maintainer modifying official soleneth/ folder fails
        rc_block, _, err_block = self._run_validator(
            [
                "--pr-author",
                "joe",
                "--changed-file",
                "modules/elite_dangerous/soleneth/module.json",
                "--official-actor",
                "Retholtz",
            ]
        )
        self.assertEqual(rc_block, 1)
        self.assertIn("unauthorized change to official 'soleneth/' module by '@joe'", err_block)

        # Non-maintainer (@joe-smith) modifying another user's folder (joe_pilot) fails
        rc_other, _, err_other = self._run_validator(
            [
                "--pr-author",
                "joe-smith",
                "--changed-file",
                "modules/sample_game/joe_pilot/module.json",
                "--official-actor",
                "Retholtz",
            ]
        )
        self.assertEqual(rc_other, 1)
        self.assertIn("unauthorized change to folder 'modules/sample_game/joe_pilot/' by '@joe-smith'", err_other)
        self.assertIn("modules/<game_id>/joe_smith/", err_other)

        # Non-maintainer (@Joe-Pilot) modifying their own normalized folder (joe_pilot) succeeds
        rc_ok_comm, _, err_ok_comm = self._run_validator(
            [
                "--pr-author",
                "Joe-Pilot",
                "--changed-file",
                "modules/sample_game/joe_pilot/module.json",
                "--official-actor",
                "Retholtz",
            ]
        )
        self.assertEqual(rc_ok_comm, 0, msg=err_ok_comm)

        # Maintainer modifying official soleneth/ folder AND community folders succeeds
        rc_ok_owner, _, err_ok_owner = self._run_validator(
            [
                "--pr-author",
                "Retholtz",
                "--changed-file",
                "modules/elite_dangerous/soleneth/module.json",
                "--changed-file",
                "modules/sample_game/joe_pilot/module.json",
                "--official-actor",
                "Retholtz",
            ]
        )
        self.assertEqual(rc_ok_owner, 0, msg=err_ok_owner)

    def test_cross_game_duplicate_executable_warns(self) -> None:
        self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="soleneth",
            manifest=make_base_manifest(
                "star_citizen", author="Soleneth", executables=["StarCitizen.exe"]
            ),
        )
        self._write_module(
            self.modules_dir,
            module_id="starcitizen",
            author_id="joe",
            manifest=make_base_manifest(
                "starcitizen", author="Joe", executables=["StarCitizen.exe"]
            ),
        )
        rc_warn, out_warn, err_warn = self._run_validator([])
        self.assertEqual(rc_warn, 0, msg=err_warn)
        self.assertIn("[WARN]", err_warn)
        self.assertIn("already claimed by game 'star_citizen'", err_warn)
        self.assertIn("1 warning(s)", out_warn)

        rc_strict, _, _ = self._run_validator(["--strict"])
        self.assertEqual(rc_strict, 1)

    def test_build_index_metadata_and_sorting(self) -> None:
        self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="sally",
            manifest=make_base_manifest(
                "star_citizen", author="Sally", executables=["StarCitizen.exe"]
            ),
            with_panels=False,
        )
        self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="joe",
            manifest=make_base_manifest(
                "star_citizen", author="Joe", executables=["StarCitizen.exe"]
            ),
            with_panels=True,
            with_hud=True,
        )
        official_dir = self._write_module(
            self.modules_dir,
            module_id="star_citizen",
            author_id="soleneth",
            manifest={
                **make_base_manifest(
                    "star_citizen", author="Soleneth", executables=["StarCitizen.exe"]
                ),
                "telemetry": {"provider_type": "vision_hud"},
            },
            with_panels=True,
            with_hud=True,
        )
        (official_dir / "extension.py").write_text("X = 1\n", encoding="utf-8")
        sign_dir(official_dir, self.private_key, module_id="star_citizen")

        catalog = build_index.build_catalog()
        mods = catalog["modules"]
        self.assertEqual(len(mods), 3)
        self.assertEqual(
            [m["package_id"] for m in mods],
            ["star_citizen/soleneth", "star_citizen/joe", "star_citizen/sally"],
        )
        self.assertEqual(
            [m["id"] for m in mods],
            ["star_citizen", "star_citizen__joe", "star_citizen__sally"],
        )
        self.assertTrue(mods[0]["official"])
        self.assertFalse(mods[1]["official"])
        self.assertTrue(mods[0]["has_hud"])
        self.assertTrue(mods[0]["hud_url"].endswith("/modules/star_citizen/soleneth/hud.html"))
        self.assertTrue(mods[0]["has_extension"])
        self.assertIn("Official", mods[0]["features"])
        self.assertIn("HUD Overlay", mods[0]["features"])
        self.assertIn("Signed Extension", mods[0]["features"])
        self.assertIn("Vision HUD", mods[0]["features"])
        self.assertEqual(mods[0]["stats"]["trigger_count"], 3)
        self.assertEqual(mods[0]["stats"]["keybind_count"], 2)
        self.assertEqual(mods[0]["stats"]["telemetry_provider"], "vision_hud")
        self.assertEqual(mods[2]["features"], ["Keybind Scanner", "Voice Triggers", "VR Presets", "Companion Deck"])

    def test_sign_extension_resolves_nested_module_id(self) -> None:
        official_dir = self._write_module(self.modules_dir, author_id="soleneth")
        (official_dir / "extension.py").write_text("OK = True\n", encoding="utf-8")
        key_path = self.tmp_path / "test_key.pem"
        pem_bytes = self.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        key_path.write_bytes(pem_bytes)

        rc_sign = sign_extension.sign_module(official_dir, key_path)
        self.assertEqual(rc_sign, 0)
        sig_doc = json.loads((official_dir / "extension.sig.json").read_text(encoding="utf-8"))
        self.assertEqual(sig_doc["module_id"], "sample_game")

        rc_val, out_val, err_val = self._run_validator(["--strict"])
        self.assertEqual(rc_val, 0, msg=err_val)
        self.assertIn("1 signed extension(s)", out_val)

        # Passing the parent game container folder resolves cleanly to soleneth/
        (official_dir / "extension.sig.json").unlink()
        rc_parent = sign_extension.sign_module(self.modules_dir / "sample_game", key_path)
        self.assertEqual(rc_parent, 0)
        self.assertFalse((self.modules_dir / "sample_game" / "extension.sig.json").exists())
        self.assertTrue((official_dir / "extension.sig.json").is_file())
        rc_val2, _, err_val2 = self._run_validator(["--strict"])
        self.assertEqual(rc_val2, 0, msg=err_val2)

    def test_sign_extension_normalizes_crlf_to_lf(self) -> None:
        official_dir = self._write_module(self.modules_dir, author_id="soleneth")
        ext_path = official_dir / "extension.py"
        crlf_content = b"OK = True\r\nVALUE = 1\r\n"
        lf_content = b"OK = True\nVALUE = 1\n"
        ext_path.write_bytes(crlf_content)
        key_path = self.tmp_path / "test_key.pem"
        pem_bytes = self.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        key_path.write_bytes(pem_bytes)

        rc_sign = sign_extension.sign_module(official_dir, key_path)
        self.assertEqual(rc_sign, 0)
        self.assertEqual(ext_path.read_bytes(), lf_content)
        sig_doc = json.loads((official_dir / "extension.sig.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sig_doc["files"]["extension.py"],
            hashlib.sha256(lf_content).hexdigest(),
        )
        rc_val, _, err_val = self._run_validator(["--strict"])
        self.assertEqual(rc_val, 0, msg=err_val)

    def test_duplicate_trigger_id_and_duplicate_sequence_id_fail(self) -> None:
        manifest = make_base_manifest()
        manifest["default_triggers"].append(dict(manifest["default_triggers"][0]))
        mod_dir = self._write_module(self.modules_dir, manifest=manifest)

        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR]", err)
        self.assertIn("duplicate id 'auto_attack_prep'", err)

        # Duplicate raw JSON key inside sequences must also fail.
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
        target_mod = self._write_module(ext_root, author_id=None)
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

    def test_game_agnostic_sound_packs_validate_and_index(self) -> None:
        valid_sha_a = "a" * 64
        valid_sha_b = "B" * 64
        manifest = make_base_manifest()
        manifest["sound_packs"] = {
            "music/ambient": {
                "id": "music/ambient",
                "label": "Ambient Docking Music",
                "version": "1.2.0",
                "subdir": "music/ambient",
                "category": "music",
                "description": "Optional CC0 ambient loops.",
                "license": "CC0-1.0",
                "tags": ["music", "ambient"],
                "size_bytes": 12_345_678,
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/sounds-v1/ambient.zip",
                "sha256": valid_sha_a,
                "custom_field": "open-ended metadata ok",
            },
            "sfx/ui_beeps": {
                "id": "sfx/ui_beeps",
                "label": "UI Beeps",
                "version": "1.0.0",
                "subdir": "sfx/ui_beeps",
                "category": "sfx",
                "license": "CC0",
                "notes": "Short tooltip note",
                "download_url": "https://raw.githubusercontent.com/Example/Sounds/main/ui_beeps.zip",
                "sha256": valid_sha_b,
            },
        }
        self._write_module(self.modules_dir, manifest=manifest)

        rc, out, err = self._run_validator(["--strict"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("0 error(s), 0 warning(s)", out)

        catalog = build_index.build_catalog()
        mod = catalog["modules"][0]
        self.assertTrue(mod["has_sound_packs"])
        self.assertFalse(mod["has_ship_pets"])
        self.assertIn("Sound Packs", mod["features"])
        self.assertNotIn("Ship Pets", mod["features"])
        self.assertEqual(mod["stats"]["sound_pack_count"], 2)
        self.assertEqual(sorted(mod["sound_packs"].keys()), ["music/ambient", "sfx/ui_beeps"])
        music_pack = mod["sound_packs"]["music/ambient"]
        self.assertEqual(music_pack["category"], "music")
        self.assertEqual(music_pack["description"], "Optional CC0 ambient loops.")
        self.assertEqual(music_pack["license"], "CC0-1.0")
        self.assertEqual(music_pack["tags"], ["music", "ambient"])
        self.assertEqual(music_pack["size_bytes"], 12_345_678)
        self.assertEqual(music_pack["sha256"], "a" * 64)
        self.assertEqual(mod["sound_packs"]["sfx/ui_beeps"]["sha256"], "b" * 64)
        self.assertEqual(mod["sound_packs"]["sfx/ui_beeps"]["license"], "CC0")
        self.assertEqual(mod["sound_packs"]["sfx/ui_beeps"]["notes"], "Short tooltip note")

    def test_invalid_sound_packs_fail_validation(self) -> None:
        manifest = make_base_manifest()
        manifest["sound_packs"] = {
            "bad/http": {
                "id": "bad/http",
                "version": "1.0.0",
                "subdir": "bad/http",
                "download_url": "http://github.com/Retholtz/Soleneth-Modules/releases/download/v1/a.zip",
                "sha256": "a" * 64,
            },
            "bad/host": {
                "id": "bad/host",
                "version": "1.0.0",
                "subdir": "bad/host",
                "download_url": "https://example.com/a.zip",
                "sha256": "b" * 64,
            },
            "bad/traversal": {
                "id": "bad/traversal",
                "version": "1.0.0",
                "subdir": "../escape",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/b.zip",
                "sha256": "c" * 64,
            },
            "bad/backslash": {
                "id": "bad/backslash",
                "version": "1.0.0",
                "subdir": "a\\b",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/c.zip",
                "sha256": "d" * 64,
            },
            "bad/drive": {
                "id": "bad/drive",
                "version": "1.0.0",
                "subdir": "C:/x",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/d.zip",
                "sha256": "e" * 64,
            },
            "bad/sha": {
                "id": "bad/sha",
                "version": "1.0.0",
                "subdir": "bad/sha",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/e.zip",
                "sha256": "not-a-sha",
            },
            "bad/mismatch": {
                "id": "other/id",
                "version": "1.0.0",
                "subdir": "bad/mismatch",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/f.zip",
                "sha256": "f" * 64,
            },
            "dup/one": {
                "id": "dup/one",
                "version": "1.0.0",
                "subdir": "shared/dir",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/g.zip",
                "sha256": "1" * 64,
            },
            "dup/two": {
                "id": "dup/two",
                "version": "1.0.0",
                "subdir": "Shared/Dir",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/h.zip",
                "sha256": "2" * 64,
            },
            "bad/size": {
                "id": "bad/size",
                "version": "1.0.0",
                "subdir": "bad/size",
                "size_bytes": validate_modules.MAX_SOUND_PACK_ZIP_BYTES + 1,
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/i.zip",
                "sha256": "3" * 64,
            },
        }
        self._write_module(self.modules_dir, manifest=manifest)

        rc, _, err = self._run_validator([])
        self.assertEqual(rc, 1)
        self.assertIn("must use https://", err)
        self.assertIn("host 'example.com'", err)
        self.assertIn("sound_packs['bad/traversal'].subdir", err)
        self.assertIn("sound_packs['bad/backslash'].subdir", err)
        self.assertIn("sound_packs['bad/drive'].subdir", err)
        self.assertIn("64-character hex digest", err)
        self.assertIn("must match key 'bad/mismatch'", err)
        self.assertIn("conflicts with sound_packs['dup/one'].subdir", err)
        self.assertIn("exceeds 50 MB limit", err)

    def test_ship_pets_validation_and_warnings(self) -> None:
        # Valid ship_pets + matching sound_packs passes --strict
        valid_manifest = make_base_manifest()
        valid_manifest["ship_pets"] = {
            "enabled": True,
            "default_pet": "cat",
            "pets": [
                {
                    "id": "cat",
                    "label": "Cat",
                    "icon": "🐱",
                    "sound_pack_id": "pets/cat",
                    "sound_subdir": "pets/cat",
                }
            ],
        }
        valid_manifest["sound_packs"] = {
            "pets/cat": {
                "id": "pets/cat",
                "label": "Ship Cat",
                "version": "1.0.0",
                "subdir": "pets/cat",
                "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/ed-sounds-v1/Elite_Dangerous_Cat_V1.zip",
                "sha256": "b254e559ba613c5dbf792893285fae9d29de10dd3f4802df56e537f2ff49f22d",
            }
        }
        self._write_module(self.modules_dir, manifest=valid_manifest)
        rc_ok, out_ok, err_ok = self._run_validator(["--strict"])
        self.assertEqual(rc_ok, 0, msg=err_ok)
        self.assertIn("0 error(s), 0 warning(s)", out_ok)

        catalog = build_index.build_catalog()
        mod = catalog["modules"][0]
        self.assertTrue(mod["has_sound_packs"])
        self.assertTrue(mod["has_ship_pets"])
        self.assertIn("Sound Packs", mod["features"])
        self.assertIn("Ship Pets", mod["features"])

        # Invalid ship_pets fails (missing id/label, duplicate id, unknown default_pet, subdir mismatch)
        bad_manifest = make_base_manifest()
        bad_manifest["sound_packs"] = valid_manifest["sound_packs"]
        bad_manifest["ship_pets"] = {
            "enabled": True,
            "default_pet": "ghost",
            "pets": [
                {
                    "id": "cat",
                    "label": "Cat",
                    "sound_pack_id": "pets/cat",
                    "sound_subdir": "pets/other",
                },
                {
                    "id": "cat",
                    "label": "Duplicate Cat",
                },
                {
                    "id": "",
                    "label": "",
                },
            ],
        }
        self._write_module(self.modules_dir, manifest=bad_manifest)
        rc_bad, _, err_bad = self._run_validator([])
        self.assertEqual(rc_bad, 1)
        self.assertIn("duplicate id 'cat' in 'ship_pets.pets'", err_bad)
        self.assertIn("ship_pets.pets[2].id must be a non-empty string", err_bad)
        self.assertIn("ship_pets.pets[2].label must be a non-empty string", err_bad)
        self.assertIn("ship_pets.default_pet", err_bad)
        self.assertIn("does not match sound_packs['pets/cat'].subdir", err_bad)

        # Unlinked sound_pack_id emits warning (0 normally, 1 under --strict)
        warn_manifest = make_base_manifest()
        warn_manifest["ship_pets"] = {
            "enabled": True,
            "default_pet": "dog",
            "pets": [
                {
                    "id": "dog",
                    "label": "Dog",
                    "sound_pack_id": "pets/dog_upcoming",
                    "sound_subdir": "pets/dog",
                }
            ],
        }
        self._write_module(self.modules_dir, manifest=warn_manifest)
        rc_w, out_w, err_w = self._run_validator([])
        self.assertEqual(rc_w, 0, msg=err_w)
        self.assertIn("[WARN]", err_w)
        self.assertIn("pets/dog_upcoming", err_w)
        self.assertIn("1 warning(s)", out_w)

        rc_ws, _, _ = self._run_validator(["--strict"])
        self.assertEqual(rc_ws, 1)

    def test_sounds_dir_ignored_for_signed_target_but_rejected_in_repo(self) -> None:
        ext_root = self.tmp_path / "ext_sounds" / "modules"
        target_mod = self._write_module(ext_root, author_id="soleneth")
        (target_mod / "extension.py").write_text("VALUE = 42\n", encoding="utf-8")
        sign_dir(target_mod, self.private_key, module_id="sample_game")

        sounds_dir = target_mod / "sounds" / "pets" / "cat"
        sounds_dir.mkdir(parents=True)
        (sounds_dir / "Cat_Meow_01.opus").write_bytes(b"OggSfakeopus")
        (sounds_dir / ".sound_pack.json").write_text(
            json.dumps({"version": "1.0.0", "sha256": "a" * 64}),
            encoding="utf-8",
        )
        # Even a .py placed inside sounds/ must be ignored by discover_python_files.
        (sounds_dir / "ignored.py").write_text("IGNORED = True\n", encoding="utf-8")

        self.assertEqual(
            list(sign_extension.discover_python_files(target_mod)),
            [target_mod / "extension.py"],
        )
        rc_t, out_t, err_t = self._run_validator(
            ["--target", str(target_mod), "--require-signature", "--strict"]
        )
        self.assertEqual(rc_t, 0, msg=err_t)
        self.assertIn("1 signed extension(s)", out_t)

        # Committing sounds/ inside repo modules/ must fail for community folders.
        repo_mod = self._write_module(self.modules_dir, author_id="community_dev")
        repo_sounds = repo_mod / "sounds" / "pets" / "cat"
        repo_sounds.mkdir(parents=True)
        (repo_sounds / "Cat_Meow_01.opus").write_bytes(b"OggSfakeopus")

        rc_r, _, err_r = self._run_validator([])
        self.assertEqual(rc_r, 1)
        self.assertIn("self-hosted in your own GitHub repository", err_r)
        self.assertIn("sounds/", err_r)

    def test_official_soundpacks_dir_validation_and_index_autopopulate(self) -> None:
        zip_bytes = b"PK\x03\x04fake-official-soundpack"
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()
        official_url = (
            "https://raw.githubusercontent.com/Retholtz/Soleneth-Modules/main/"
            "modules/sample_game/soleneth/soundpacks/Pack_V1.zip"
        )
        manifest = make_base_manifest(author="Soleneth")
        manifest["sound_packs"] = {
            "pets/cat": {
                "id": "pets/cat",
                "label": "Official Cat",
                "version": "1.0.0",
                "subdir": "pets/cat",
                "download_url": official_url,
                "sha256": zip_sha,
                "license": "Original / Official Soleneth Asset",
            }
        }
        official_dir = self._write_module(self.modules_dir, author_id="soleneth", manifest=manifest)
        (official_dir / "extension.py").write_text("VALUE = 1\n", encoding="utf-8")
        sign_dir(official_dir, self.private_key, module_id="sample_game")

        soundpacks_dir = official_dir / "soundpacks"
        soundpacks_dir.mkdir(parents=True)
        zip_path = soundpacks_dir / "Pack_V1.zip"
        zip_path.write_bytes(zip_bytes)

        # Signed official extension + valid soundpacks/*.zip passes --strict
        self.assertEqual(
            list(sign_extension.discover_python_files(official_dir)),
            [official_dir / "extension.py"],
        )
        rc_ok, out_ok, err_ok = self._run_validator(["--strict"])
        self.assertEqual(rc_ok, 0, msg=err_ok)
        self.assertIn("1 signed extension(s)", out_ok)

        # Missing referenced official zip fails
        zip_path.unlink()
        rc_missing, _, err_missing = self._run_validator([])
        self.assertEqual(rc_missing, 1)
        self.assertIn("missing official soundpack", err_missing)

        # SHA-256 mismatch against zip on disk fails
        zip_path.write_bytes(b"PK\x03\x04different-bytes")
        rc_mismatch, _, err_mismatch = self._run_validator([])
        self.assertEqual(rc_mismatch, 1)
        self.assertIn("sha256 mismatch", err_mismatch)

        # Restore matching zip, then check non-.zip file inside soundpacks/ fails
        zip_path.write_bytes(zip_bytes)
        bad_file = soundpacks_dir / "stray.opus"
        bad_file.write_bytes(b"OggS")
        rc_nonzip, _, err_nonzip = self._run_validator([])
        self.assertEqual(rc_nonzip, 1)
        self.assertIn("only .zip archives are allowed inside official soundpacks/", err_nonzip)
        bad_file.unlink()

        # Oversized official zip (> MAX_SOUND_PACK_ZIP_BYTES) fails
        orig_max = validate_modules.MAX_SOUND_PACK_ZIP_BYTES
        try:
            validate_modules.MAX_SOUND_PACK_ZIP_BYTES = 10
            rc_big, _, err_big = self._run_validator([])
            self.assertEqual(rc_big, 1)
            self.assertIn("exceeds 50 MB limit", err_big)
        finally:
            validate_modules.MAX_SOUND_PACK_ZIP_BYTES = orig_max

        # Omitted sha256 on official pack warns (0 normally, 1 under --strict)
        # and build_index auto-populates sha256 from disk.
        del manifest["sound_packs"]["pets/cat"]["sha256"]
        (official_dir / "module.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        rc_warn, out_warn, err_warn = self._run_validator([])
        self.assertEqual(rc_warn, 0, msg=err_warn)
        self.assertIn("strongly recommended for official sound packs", err_warn)
        self.assertIn("1 warning(s)", out_warn)

        catalog = build_index.build_catalog()
        idx_pack = catalog["modules"][0]["sound_packs"]["pets/cat"]
        self.assertEqual(idx_pack["sha256"], zip_sha)

        # Verify soundpacks/ also ignored by discover_python_files even if a .py is inside
        stray_py = soundpacks_dir / "ignored.py"
        stray_py.write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(
            list(sign_extension.discover_python_files(official_dir)),
            [official_dir / "extension.py"],
        )
        self.assertEqual(
            list(validate_modules.discover_python_files(official_dir).keys()),
            ["extension.py"],
        )
        stray_py.unlink()

    def test_community_soundpacks_restrictions_and_external_url_rules(self) -> None:
        # Community folder rejects soundpacks/ subfolder, .zip, and audio files
        comm_dir = self._write_module(self.modules_dir, author_id="community_dev")
        (comm_dir / "soundpacks").mkdir()
        (comm_dir / "soundpacks" / "My_Pack.zip").write_bytes(b"PK\x03\x04")
        (comm_dir / "loose.zip").write_bytes(b"PK\x03\x04")
        (comm_dir / "clip.opus").write_bytes(b"OggS")
        rc_comm, _, err_comm = self._run_validator([])
        self.assertEqual(rc_comm, 1)
        self.assertIn("soundpacks/' directory is not allowed in community module folders", err_comm)
        self.assertIn("audio/archive file 'loose.zip' is not allowed", err_comm)
        self.assertIn("audio/archive file 'clip.opus' is not allowed", err_comm)

        # External URL rules: reject non-.zip, /tree/, /blob/, missing sha256; warn on missing license
        bad_manifest = make_base_manifest()
        bad_manifest["sound_packs"] = {
            "bad/folder": {
                "id": "bad/folder",
                "version": "1.0.0",
                "subdir": "bad/folder",
                "download_url": "https://github.com/SomeUser/Repo/tree/main/soundpacks",
                "sha256": "a" * 64,
                "license": "CC0",
            },
            "bad/blob": {
                "id": "bad/blob",
                "version": "1.0.0",
                "subdir": "bad/blob",
                "download_url": "https://github.com/SomeUser/Repo/blob/main/pack.zip",
                "sha256": "b" * 64,
                "license": "CC0",
            },
            "bad/nonzip": {
                "id": "bad/nonzip",
                "version": "1.0.0",
                "subdir": "bad/nonzip",
                "download_url": "https://raw.githubusercontent.com/SomeUser/Repo/main/pack.opus",
                "sha256": "c" * 64,
                "license": "CC0",
            },
            "bad/nosha": {
                "id": "bad/nosha",
                "version": "1.0.0",
                "subdir": "bad/nosha",
                "download_url": "https://github.com/SomeUser/Repo/releases/download/v1/pack.zip",
                "license": "CC0",
            },
        }
        clean_comm = self._write_module(
            self.modules_dir,
            module_id="other_game",
            author_id="community_dev",
            manifest=bad_manifest,
        )
        rc_bad, _, err_bad = self._run_validator([])
        self.assertEqual(rc_bad, 1)
        self.assertIn("must point directly to a .zip file", err_bad)
        self.assertIn("not a GitHub webpage", err_bad)
        self.assertIn("mandatory (64-character hex digest) for external sound packs", err_bad)

        # Missing license on external pack emits warning (exit 0 normally, exit 1 under --strict)
        warn_manifest = make_base_manifest(module_id="other_game", executables=["OtherGame.exe"])
        warn_manifest["sound_packs"] = {
            "sfx/ext": {
                "id": "sfx/ext",
                "version": "1.0.0",
                "subdir": "sfx/ext",
                "download_url": "https://github.com/SomeUser/Repo/releases/download/v1/pack.zip",
                "sha256": "d" * 64,
            }
        }
        (clean_comm / "module.json").write_text(
            json.dumps(warn_manifest, indent=2) + "\n", encoding="utf-8"
        )
        # Clean comm_dir so only other_game runs cleanly
        for extra in ("soundpacks", "loose.zip", "clip.opus"):
            p = comm_dir / extra
            if p.is_dir():
                for c in p.iterdir():
                    c.unlink()
                p.rmdir()
            elif p.exists():
                p.unlink()
        rc_w, out_w, err_w = self._run_validator([])
        self.assertEqual(rc_w, 0, msg=err_w)
        self.assertIn("license is recommended for community/external sound packs", err_w)
        self.assertIn("1 warning(s)", out_w)

        rc_ws, _, _ = self._run_validator(["--strict"])
        self.assertEqual(rc_ws, 1)

    def test_repo_mode_validates_index_json_sound_packs(self) -> None:
        self._write_module(self.modules_dir, author_id="community_dev")
        index_path = self.repo_dir / "index.json"

        # Valid index.json sound_packs passes --strict
        valid_index = {
            "schema_version": 1,
            "modules": [
                {
                    "id": "sample_game__community_dev",
                    "package_id": "sample_game/community_dev",
                    "sound_packs": {
                        "sfx/alerts": {
                            "id": "sfx/alerts",
                            "label": "Alerts",
                            "version": "1.0.0",
                            "subdir": "sfx/alerts",
                            "download_url": "https://github.com/Retholtz/Soleneth-Modules/releases/download/v1/alerts.zip",
                            "sha256": "a" * 64,
                            "license": "CC0",
                        }
                    },
                }
            ],
        }
        index_path.write_text(json.dumps(valid_index, indent=2) + "\n", encoding="utf-8")
        rc_ok, _, err_ok = self._run_validator(["--strict"])
        self.assertEqual(rc_ok, 0, msg=err_ok)

        # Invalid download_url and sha256 in index.json fail validation
        bad_index = {
            "schema_version": 1,
            "modules": [
                {
                    "id": "sample_game__community_dev",
                    "package_id": "sample_game/community_dev",
                    "sound_packs": {
                        "sfx/alerts": {
                            "id": "sfx/alerts",
                            "version": "1.0.0",
                            "subdir": "sfx/alerts",
                            "download_url": "http://evil.example/alerts.zip",
                            "sha256": "short",
                        }
                    },
                }
            ],
        }
        index_path.write_text(json.dumps(bad_index, indent=2) + "\n", encoding="utf-8")
        rc_bad, _, err_bad = self._run_validator([])
        self.assertEqual(rc_bad, 1)
        self.assertIn("index.json", err_bad)
        self.assertIn("must use https://", err_bad)
        self.assertIn("64-character hex digest", err_bad)


if __name__ == "__main__":
    unittest.main()
