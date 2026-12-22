"""FastAPI dependency providers shared across web routers."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from starlette.datastructures import FormData

from centsibility.security.csrf import require_csrf
from centsibility.storage.db import CentsibilityStore
from centsibility.web.forms import fstr


def get_store() -> CentsibilityStore:
    """FastAPI dependency returning a SQLite store handle."""
    return CentsibilityStore()


async def validated_form(request: Request) -> FormData:
    """Parse a POST form body and enforce the synchronizer CSRF token."""
    form = await request.form()
    require_csrf(request, fstr(form, "csrf_token"))
    return form


StoreDep = Annotated[CentsibilityStore, Depends(get_store)]
CsrfFormDep = Annotated[FormData, Depends(validated_form)]
