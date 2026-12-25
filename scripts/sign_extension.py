#!/usr/bin/env python3
"""Sign first-party Soleneth Python extensions with Ed25519."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

DEFAULT_KEY_PATH = Path.home() / ".soleneth" / "signing_key.pem"
ENV_KEY_VAR = "SOLENETH_SIGNING_KEY"
EXTENSION_SIG_FILENAME = "extension.sig.json"
SCHEMA_VERSION = 1
ALGORITHM = "ed25519"


def canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize the signable manifest payload to canonical UTF-8 JSON bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def discover_python_files(module_dir: Path) -> list[Path]:
    """Return sorted *.py files inside module_dir, excluding __pycache__, sounds/, and soundpacks/."""
    py_files: list[Path] = []
    for path in module_dir.rglob("*.py"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(module_dir).parts
        if "__pycache__" in rel_parts:
            continue
        if rel_parts and rel_parts[0] in ("sounds", "soundpacks"):
            continue
        py_files.append(path)
    py_files.sort(key=lambda p: p.relative_to(module_dir).as_posix())
    return py_files


def init_keypair(key_path: Path, force: bool = False) -> int:
    """Generate a new Ed25519 private key in PKCS8 PEM format and print its public key."""
    resolved_path = key_path.expanduser()
    if resolved_path.exists() and not force:
        print(
            f"ERROR: Private key already exists at {resolved_path}. "
            "Pass --force to overwrite it.",
            file=sys.stderr,
        )
        return 1

    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(resolved_path.parent, 0o700)
        except OSError:
            pass

    private_key = Ed25519PrivateKey.generate()
    pem_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    with open(resolved_path, "wb") as handle:
        handle.write(pem_bytes)

    if os.name != "nt":
        try:
            os.chmod(resolved_path, 0o600)
        except OSError:
            pass

    raw_public = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(raw_public).decode("ascii")

    print(f"Generated Ed25519 private key: {resolved_path}")
    print("\nPublic Key (raw 32-byte Base64):")
    print(f"  {public_b64}")
    print(
        "\nPaste this public key into OFFICIAL_PUBLIC_KEY_B64 in:\n"
        "  - scripts/validate_modules.py\n"
        "  - Soleneth core's core/game_extensions.py"
    )
    return 0


def load_private_key(key_path: Path | None) -> Ed25519PrivateKey:
    """Resolve and load an Ed25519 private key from CLI arg, env var, or default path."""
    pem_bytes: bytes | None = None
    source_desc: str

    if key_path is not None:
        resolved = key_path.expanduser()
        source_desc = str(resolved)
        if not resolved.is_file():
            raise FileNotFoundError(f"Signing key not found: {resolved}")
        pem_bytes = resolved.read_bytes()
    else:
        env_value = os.environ.get(ENV_KEY_VAR, "").strip()
        if env_value:
            if "-----BEGIN" in env_value:
                source_desc = f"environment variable {ENV_KEY_VAR}"
                pem_bytes = env_value.encode("utf-8")
            else:
                resolved = Path(env_value).expanduser()
                source_desc = f"{ENV_KEY_VAR} ({resolved})"
                if not resolved.is_file():
                    raise FileNotFoundError(
                        f"Signing key from {ENV_KEY_VAR} not found: {resolved}"
                    )
                pem_bytes = resolved.read_bytes()
        else:
            resolved = DEFAULT_KEY_PATH.expanduser()
            source_desc = str(resolved)
            if not resolved.is_file():
                raise FileNotFoundError(
                    f"Signing key not found at default path: {resolved}. "
                    "Run --init-key or specify --key-path / SOLENETH_SIGNING_KEY."
                )
            pem_bytes = resolved.read_bytes()

    loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(loaded, Ed25519PrivateKey):
        raise TypeError(f"Key loaded from {source_desc} is not an Ed25519 private key.")
    return loaded


def _resolve_module_id(resolved_dir: Path, explicit_id: str | None) -> str:
    """Resolve canonical game module_id for extension.sig.json."""
    if explicit_id and explicit_id.strip():
        return explicit_id.strip()

    module_json = resolved_dir / "module.json"
    if module_json.is_file():
        try:
            data = json.loads(module_json.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                mid = str(
                    data.get("module_id") or data.get("id") or data.get("game_id") or ""
                ).strip()
                if mid:
                    return mid
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

    if resolved_dir.parent.parent.name == "modules":
        return resolved_dir.parent.name
    return resolved_dir.name


def sign_module(
    module_dir: Path,
    key_path: Path | None,
    module_id: str | None = None,
) -> int:
    """Hash all .py files in module_dir and write extension.sig.json."""
    resolved_dir = module_dir.resolve()
    if not resolved_dir.is_dir():
        print(f"ERROR: Module directory not found: {module_dir}", file=sys.stderr)
        return 1

    if not (resolved_dir / "module.json").is_file():
        official_subdir = resolved_dir / "soleneth"
        if (official_subdir / "module.json").is_file():
            resolved_dir = official_subdir.resolve()
            print(
                f"Note: resolved game folder '{module_dir}' -> official pack '{resolved_dir}'."
            )
        elif any(
            child.is_dir() and (child / "module.json").is_file()
            for child in resolved_dir.iterdir()
        ):
            print(
                f"ERROR: '{module_dir}' is a game container folder, not a pack directory. "
                "Pass modules/<game_id>/soleneth instead.",
                file=sys.stderr,
            )
            return 1

    py_files = discover_python_files(resolved_dir)
    if not py_files:
        print(
            f"ERROR: No .py files found inside {resolved_dir}. "
            "Nothing to sign.",
            file=sys.stderr,
        )
        return 1

    try:
        private_key = load_private_key(key_path)
    except (OSError, ValueError, TypeError) as exc:
        print(f"ERROR: Failed to load signing key: {exc}", file=sys.stderr)
        return 1

    resolved_module_id = _resolve_module_id(resolved_dir, module_id)

    files_hashes: dict[str, str] = {}
    normalized_files: list[str] = []
    for py_file in py_files:
        rel_path = py_file.relative_to(resolved_dir).as_posix()
        raw_bytes = py_file.read_bytes()
        if b"\r\n" in raw_bytes:
            raw_bytes = raw_bytes.replace(b"\r\n", b"\n")
            py_file.write_bytes(raw_bytes)
            normalized_files.append(rel_path)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        files_hashes[rel_path] = digest

    if normalized_files:
        print(
            f"Normalized CRLF -> LF in {len(normalized_files)} file(s) to match "
            f".gitattributes: {', '.join(normalized_files)}"
        )

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "module_id": resolved_module_id,
        "algorithm": ALGORITHM,
        "files": dict(sorted(files_hashes.items())),
    }

    signature_bytes = private_key.sign(canonical_payload_bytes(payload))
    signature_b64 = base64.b64encode(signature_bytes).decode("ascii")

    output_doc = {
        **payload,
        "signature": signature_b64,
    }
    sig_path = resolved_dir / EXTENSION_SIG_FILENAME
    with open(sig_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(output_doc, handle, indent=2)
        handle.write("\n")

    print(
        f"Signed {len(files_hashes)} Python file(s) for '{resolved_module_id}' -> "
        f"{sig_path}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate Ed25519 signing keys or sign first-party module Python extensions."
    )
    parser.add_argument(
        "module_dir",
        nargs="?",
        type=Path,
        help="Path to the module directory to sign (e.g. modules/elite_dangerous/soleneth).",
    )
    parser.add_argument(
        "--module-id",
        default=None,
        help="Override canonical module_id written to extension.sig.json.",
    )
    parser.add_argument(
        "--init-key",
        action="store_true",
        help="Generate a new Ed25519 keypair and print the Base64 public key.",
    )
    parser.add_argument(
        "--key-path",
        type=Path,
        default=None,
        help=f"Path to PKCS8 PEM private key (default: {DEFAULT_KEY_PATH}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing private key when used with --init-key.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.init_key:
        if args.module_dir is not None:
            parser.error("--init-key cannot be combined with a module_dir argument.")
        target_key = args.key_path if args.key_path is not None else DEFAULT_KEY_PATH
        return init_keypair(target_key, force=args.force)

    if args.module_dir is None:
        parser.error("Provide modules/<game_id>/soleneth to sign, or pass --init-key.")

    return sign_module(args.module_dir, args.key_path, module_id=args.module_id)


if __name__ == "__main__":
    raise SystemExit(main())
