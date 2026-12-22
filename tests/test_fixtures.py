"""Tests for synthetic fixture generation, privacy ignore rules, and localhost seeder guard."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from centsibility.config import load_config
from scripts.generate_fixtures import (
    DEV_SYNTHETIC_UI_PASSPHRASE,
    FixtureManifest,
    generate_all_fixtures,
)


def test_generate_fixtures_creates_valid_artifacts(synthetic_env: FixtureManifest) -> None:
    cfg = load_config(synthetic_env.config_path)
    assert cfg.household.filing_status == "mfj"

    expected_csvs = {
        "fidelity_lots_2026Q3.csv",
        "vanguard_lots_2026Q3.csv",
        "schwab_lots_2026Q3.csv",
    }
    found_csvs = {p.name for p in synthetic_env.brokerage_dir.glob("*.csv")}
    assert found_csvs == expected_csvs

    seed_data = json.loads(synthetic_env.actual_seed_path.read_text(encoding="utf-8"))
    assert seed_data["currency"] == "USD"
    assert seed_data["months_count"] == 36
    assert len(seed_data["transactions"]) == 36 * 11
    assert set(synthetic_env.expected_trailing_spend_usd.keys()) == {12, 24, 36}


def test_generate_fixtures_is_reproducible(tmp_path: Path) -> None:
    a = generate_all_fixtures(tmp_path / "run_a", seed=99)
    b = generate_all_fixtures(tmp_path / "run_b", seed=99)
    assert a.actual_seed_path.read_text(encoding="utf-8") == b.actual_seed_path.read_text(
        encoding="utf-8"
    )


def test_generate_fixtures_docker_secrets_permissions_and_argon2(tmp_path: Path) -> None:
    from argon2 import PasswordHasher

    manifest = generate_all_fixtures(tmp_path / "sec_run", with_docker_secrets=True)
    assert manifest.secrets_dir is not None
    assert stat.S_IMODE(manifest.secrets_dir.stat().st_mode) == 0o700

    for name in (
        "actual_password.txt",
        "actual_e2ee_us.txt",
        "ui_passphrase_hash.txt",
        "session_secret.txt",
    ):
        secret_file = manifest.secrets_dir / name
        assert secret_file.exists()
        assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600

    ui_hash = (manifest.secrets_dir / "ui_passphrase_hash.txt").read_text(encoding="utf-8").strip()
    assert PasswordHasher().verify(ui_hash, DEV_SYNTHETIC_UI_PASSPHRASE)


def test_privacy_ignore_files_block_sensitive_patterns() -> None:
    root = Path(__file__).resolve().parent.parent
    required = [
        "*.sqlite",
        "*.db",
        "*.csv",
        "*.ofx",
        "*.qfx",
        "*.pdf",
        ".env",
        "config.yaml",
        "srv/",
    ]
    for filename in (".gitignore", ".aiexclude", ".geminiignore"):
        content = (root / filename).read_text(encoding="utf-8")
        for pattern in required:
            assert pattern in content, f"{pattern} missing from {filename}"
