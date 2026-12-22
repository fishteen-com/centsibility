"""Shared pytest fixtures backed exclusively by synthetic data in tmp_path."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.generate_fixtures import FixtureManifest, generate_all_fixtures


@pytest.fixture()
def synthetic_env(tmp_path: Path) -> FixtureManifest:
    """Create a fresh synthetic fixture tree (config and brokerage CSVs) in tmp_path."""
    return generate_all_fixtures(tmp_path / "dev_data", seed=2026, with_docker_secrets=False)
