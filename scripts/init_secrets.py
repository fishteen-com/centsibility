"""Initialize production Docker secret files on the host (e.g., /data/centsibility/secrets).

Writes mode-0600 files outside Git:
- `ui_passphrase_hash.txt`: Argon2id hash of the Centsibility web UI passphrase
- `session_secret.txt`: 32-byte (64 hex chars) CSPRNG cookie signing secret

Never prints plaintext secrets to stdout.
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
from pathlib import Path

from argon2 import PasswordHasher


def _write_secret_file(path: Path, content: str, *, force: bool) -> bool:
    """Write a secret file with chmod 600. Returns True if written, False if skipped."""
    if path.exists() and not force:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content.strip() + "\n")
    os.chmod(path, 0o600)
    return True


def init_secrets_dir(
    secrets_dir: Path,
    *,
    ui_passphrase: str,
    force: bool = False,
) -> dict[str, str]:
    """Create the required Docker secret files in `secrets_dir`."""
    if len(ui_passphrase.strip()) < 12:
        raise ValueError("ui_passphrase must be at least 12 characters")

    hasher = PasswordHasher()
    ui_hash = hasher.hash(ui_passphrase.strip())
    session_secret = secrets.token_hex(32)

    files = {
        "ui_passphrase_hash.txt": ui_hash,
        "session_secret.txt": session_secret,
    }

    statuses: dict[str, str] = {}
    for filename, value in files.items():
        written = _write_secret_file(secrets_dir / filename, value, force=force)
        statuses[filename] = "written" if written else "kept_existing"
    return statuses


def _prompt_nonempty(label: str, *, min_len: int = 1) -> str:
    while True:
        first = getpass.getpass(f"{label}: ")
        if len(first.strip()) < min_len:
            print(f"Must be at least {min_len} characters.")
            continue
        second = getpass.getpass(f"Confirm {label}: ")
        if first != second:
            print("Values did not match. Try again.")
            continue
        return first


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Initialize production Docker secret files for Centsibility."
    )
    parser.add_argument(
        "--secrets-dir",
        type=Path,
        default=Path("/data/centsibility/secrets"),
        help="Target secrets directory on the host (default: /data/centsibility/secrets)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing secret files",
    )
    args = parser.parse_args()

    print(f"Initializing secrets in {args.secrets_dir}")
    ui_pw = _prompt_nonempty("Centsibility UI passphrase (>=12 chars)", min_len=12)

    statuses = init_secrets_dir(
        args.secrets_dir,
        ui_passphrase=ui_pw,
        force=args.force,
    )
    for name, status in statuses.items():
        print(f"  {name}: {status}")
    print("\nReminder: run `sudo chown -R 10001:10001 /data/centsibility` on the host.")


if __name__ == "__main__":
    main()
