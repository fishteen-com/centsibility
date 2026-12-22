"""Setup Backup & Restore routes: export and restore full SQLite plan snapshots as JSON."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from centsibility.storage.models import PlanExportSnapshot
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import (
    MEDIA_TYPE_JSON,
    download_response,
    format_validation_error,
    read_bounded_upload,
    set_flash,
)
from centsibility.web.templating import templates

router = APIRouter()


@router.get("/backup", response_class=HTMLResponse)
def setup_backup_view(request: Request, store: StoreDep) -> Response:
    return templates.TemplateResponse(
        request,
        "setup_backup.html",
        {
            "active_tab": "backup",
            "progress": store.get_setup_progress(),
            "db_path": str(store.db_path),
        },
    )


@router.get("/backup/export.json")
def export_backup_json(store: StoreDep) -> Response:
    snapshot = store.export_snapshot()
    return download_response(
        snapshot.model_dump_json(indent=2).encode("utf-8"),
        "centsibility_backup.json",
        media_type=MEDIA_TYPE_JSON,
    )


@router.post("/backup/import")
async def import_backup_json(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        upload = form.get("backup_file")
        if not isinstance(upload, UploadFile):
            raise ValueError("Choose a Centsibility JSON backup file")
        raw_bytes = await read_bounded_upload(upload, label="JSON backup")
        if not raw_bytes:
            raise ValueError("Uploaded backup file is empty")
        raw = raw_bytes.decode("utf-8")
        snapshot = PlanExportSnapshot.model_validate_json(raw)
        store.import_snapshot(snapshot)
        set_flash(request, ok="Restored plan state from JSON backup.")
    except (
        ValueError,
        ValidationError,
        TypeError,
        ArithmeticError,
        sqlite3.IntegrityError,
        UnicodeDecodeError,
    ) as exc:
        set_flash(request, err=f"Backup restore failed: {format_validation_error(exc)}")
    return RedirectResponse("/setup/backup", status_code=303)
