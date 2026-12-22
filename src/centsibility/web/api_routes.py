"""JSON API routes for OSS onboarding (first-run auth, demo loader) and v2 generic entities.

Provides clean, UI-framework-agnostic JSON endpoints for:
- First-run passphrase setup when secrets are unmounted (`/api/auth/status`, `/api/auth/setup`)
- Supported US state tax profiles (`/api/states`)
- Generic multi-property, multi-loan real estate CRUD (`/api/properties`)
- Generic income streams CRUD (`/api/income-streams`)
- One-click synthetic demo household loader (`/api/demo/load`)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from centsibility.config import IncomeStreamConfig, RealEstatePropertyConfig
from centsibility.demo import (
    build_synthetic_demo_data as build_synthetic_demo_data,
)
from centsibility.demo import (
    seed_synthetic_demo_store,
)
from centsibility.domain.state_taxes import load_state_tax_profiles
from centsibility.security.auth import hash_passphrase, load_secret
from centsibility.security.csrf import (
    get_or_create_csrf_token,
    require_csrf,
    rotate_csrf_token,
)
from centsibility.storage.db import CentsibilityStore

api_router = APIRouter(prefix="/api", tags=["api"])


def _secrets_dir() -> Path:
    return Path(os.environ.get("SECRETS_DIR", "/run/secrets"))


def has_configured_passphrase(store: CentsibilityStore | None = None) -> bool:
    """Return True if a passphrase hash is configured via Docker secrets or SQLite `app_auth`."""
    if load_secret(_secrets_dir(), "ui_passphrase_hash") is not None:
        return True
    st = store or CentsibilityStore()
    try:
        return st.get_auth_value("ui_passphrase_hash") is not None
    except Exception:
        return False


def _require_api_csrf(request: Request) -> None:
    """Enforce synchronizer CSRF token via `X-CSRF-Token` header on all mutating API routes."""
    token = request.headers.get("X-CSRF-Token", "")
    require_csrf(request, token)


class FirstRunSetupPayload(BaseModel):
    passphrase: str = Field(min_length=8, max_length=256)


@api_router.get("/auth/status", response_class=JSONResponse)
def auth_status(request: Request) -> dict[str, Any]:
    """Public readiness check indicating whether a passphrase has been initialized."""
    store = CentsibilityStore()
    return {
        "initialized": has_configured_passphrase(store),
        "csrf_token": get_or_create_csrf_token(request),
    }


@api_router.post(
    "/auth/setup",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def first_run_auth_setup(payload: FirstRunSetupPayload, request: Request) -> dict[str, Any]:
    """Initialize the local passphrase on first boot (only allowed when none is configured)."""
    store = CentsibilityStore()
    if has_configured_passphrase(store):
        raise HTTPException(
            status_code=409,
            detail="Passphrase is already configured; use /login instead.",
        )
    pw_hash = hash_passphrase(payload.passphrase)
    store.set_auth_value("ui_passphrase_hash", pw_hash)
    request.session["authenticated"] = True
    new_csrf = rotate_csrf_token(request)
    return {"status": "initialized", "csrf_token": new_csrf}


@api_router.get("/states", response_class=JSONResponse)
def get_states() -> list[dict[str, Any]]:
    """Return all supported US state tax profiles (all 50 states + DC)."""
    profiles = load_state_tax_profiles()
    return [
        {
            "code": p.code,
            "name": p.name,
            "mode": p.mode.value,
            "medicaid_expansion": p.medicaid_expansion,
            "hsa_conforming": p.hsa_conforming,
            "exempts_social_security": p.exempts_social_security,
            "exempts_retirement_distributions": p.exempts_retirement_distributions,
        }
        for _, p in sorted(profiles.items())
    ]


@api_router.get("/properties", response_class=JSONResponse)
def list_properties() -> list[dict[str, Any]]:
    store = CentsibilityStore()
    profile = store.get_profile()
    if profile is None:
        return []
    return [p.model_dump(mode="json") for p in profile.properties]


@api_router.post(
    "/properties",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def upsert_property(prop: RealEstatePropertyConfig) -> dict[str, Any]:
    store = CentsibilityStore()
    profile = store.get_profile()
    if profile is None:
        raise HTTPException(status_code=400, detail="Create a household profile first.")
    updated_list = [p for p in profile.properties if p.id != prop.id]
    updated_list.append(prop)
    store.save_profile(profile.model_copy(update={"properties": updated_list}))
    return prop.model_dump(mode="json")


@api_router.delete(
    "/properties/{prop_id}",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def delete_property(prop_id: str) -> dict[str, Any]:
    store = CentsibilityStore()
    profile = store.get_profile()
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found.")
    updated_list = [p for p in profile.properties if p.id != prop_id]
    if len(updated_list) == len(profile.properties):
        raise HTTPException(status_code=404, detail=f"Property {prop_id!r} not found.")
    store.save_profile(profile.model_copy(update={"properties": updated_list}))
    return {"deleted": prop_id}


@api_router.get("/income-streams", response_class=JSONResponse)
def list_income_streams() -> list[dict[str, Any]]:
    store = CentsibilityStore()
    profile = store.get_profile()
    if profile is None:
        return []
    return [s.model_dump(mode="json") for s in profile.income_streams]


@api_router.post(
    "/income-streams",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def upsert_income_stream(stream: IncomeStreamConfig) -> dict[str, Any]:
    store = CentsibilityStore()
    profile = store.get_profile()
    if profile is None:
        raise HTTPException(status_code=400, detail="Create a household profile first.")
    updated_list = [s for s in profile.income_streams if s.id != stream.id]
    updated_list.append(stream)
    store.save_profile(profile.model_copy(update={"income_streams": updated_list}))
    return stream.model_dump(mode="json")


@api_router.delete(
    "/income-streams/{stream_id}",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def delete_income_stream(stream_id: str) -> dict[str, Any]:
    store = CentsibilityStore()
    profile = store.get_profile()
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found.")
    updated_list = [s for s in profile.income_streams if s.id != stream_id]
    if len(updated_list) == len(profile.income_streams):
        raise HTTPException(status_code=404, detail=f"Income stream {stream_id!r} not found.")
    store.save_profile(profile.model_copy(update={"income_streams": updated_list}))
    return {"deleted": stream_id}


@api_router.post(
    "/demo/load",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def load_demo_household() -> dict[str, Any]:
    """Load a synthetic demo household into the local SQLite database."""
    store = CentsibilityStore()
    counts = seed_synthetic_demo_store(store)
    return {"status": "loaded", **counts}


@api_router.post(
    "/demo/clear",
    response_class=JSONResponse,
    dependencies=[Depends(_require_api_csrf)],
)
def clear_demo_household() -> dict[str, Any]:
    """Clear sample household data while preserving login auth and schema state."""
    store = CentsibilityStore()
    store.clear_household_data()
    return {"status": "cleared"}
