"""FastAPI backend for the Annealing Sync application."""

import hmac
import os
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from firebase_admin import firestore
from pydantic import BaseModel, Field

from app.excel_parser import normalize_roll_id, parse_excel_incremental
from app.firebase_db import get_db

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

META_COLLECTION = "system_meta"
META_DOCUMENT = "annealing_sync"
INDEX_COLLECTION = "roll_annealing_index"
ALLOWED_EXTENSIONS = {".xlsx", ".xlsm"}
BATCH_LIMIT = 400

app = FastAPI(title="退火紀錄增量同步工具", version="2.0.0")


class SyncRequest(BaseModel):
    pending_writes: Dict[str, List[str]] = Field(..., description="Mapping of sheet number to roll IDs")
    max_sheet_processed: int = Field(..., ge=0)


class AdminVerifyRequest(BaseModel):
    password: str


class AdminDeleteRequest(BaseModel):
    password: str
    bad_sheets: List[int] = Field(..., min_length=1)
    target_last_sheet: Optional[int] = Field(default=None, ge=0)


def _get_last_sheet(db: firestore.Client) -> int:
    meta_ref = db.collection(META_COLLECTION).document(META_DOCUMENT)
    meta_doc = meta_ref.get()
    if not meta_doc.exists:
        return 0
    return int(meta_doc.to_dict().get("last_sheet", 0))


def _verify_admin_password(password: str) -> None:
    expected = os.getenv("ADMIN_PASSWORD")
    if not expected:
        raise HTTPException(
            status_code=500,
            detail="系統尚未設定管理員密碼 (ADMIN_PASSWORD)，請在環境變數或 Cloud Run Secret 中設定。",
        )
    if not hmac.compare_digest(password, expected):
        raise HTTPException(status_code=403, detail="管理員密碼錯誤")


@app.get("/api/health")
def health_check():
    """Lightweight health check endpoint for Cloud Run."""
    return {"status": "ok"}


@app.get("/api/status")
def get_status():
    """Return current sync progress and admin configuration state."""
    try:
        db = get_db()
        last_sheet = _get_last_sheet(db)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"無法連線至 Firebase：{exc}") from exc

    return {
        "last_sheet": last_sheet,
        "admin_password_configured": bool(os.getenv("ADMIN_PASSWORD")),
    }


@app.post("/api/preview")
def preview_excel(file: UploadFile = File(...)):
    """Parse an uploaded Excel workbook and preview sheets newer than last_sheet."""
    filename = file.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="僅支援 .xlsx 或 .xlsm 格式的 Excel 檔案。")

    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="上傳的檔案內容為空。")

    try:
        db = get_db()
        last_sheet = _get_last_sheet(db)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"無法連線至 Firebase：{exc}") from exc

    try:
        result = parse_excel_incremental(file_bytes, last_sheet)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Excel 解析失敗：{exc}") from exc

    result["filename"] = filename
    return result


@app.post("/api/sync")
def execute_sync(payload: SyncRequest):
    """Commit parsed incremental sheet records to Firestore in batches."""
    if not payload.pending_writes:
        raise HTTPException(status_code=400, detail="沒有待寫入的資料。")

    try:
        db = get_db()
        batch = db.batch()
        batch_ops = 0
        total_written = 0
        sheets_written = 0

        for sheet_key, ids in payload.pending_writes.items():
            sheet_int = int(sheet_key)
            if not ids:
                continue
            sheets_written += 1
            for rid in ids:
                safe_rid = normalize_roll_id(rid)
                if not safe_rid:
                    continue
                doc_ref = db.collection(INDEX_COLLECTION).document(safe_rid)
                batch.set(doc_ref, {"sheets": firestore.ArrayUnion([sheet_int])}, merge=True)
                batch_ops += 1
                total_written += 1

                if batch_ops >= BATCH_LIMIT:
                    batch.commit()
                    batch = db.batch()
                    batch_ops = 0

        if batch_ops > 0:
            batch.commit()

        meta_ref = db.collection(META_COLLECTION).document(META_DOCUMENT)
        meta_ref.set({"last_sheet": payload.max_sheet_processed}, merge=True)

        return {
            "last_sheet": payload.max_sheet_processed,
            "written_count": total_written,
            "sheets_count": sheets_written,
            "message": f"同步完成！已寫入 {total_written} 筆資料，最新進度更新至第 {payload.max_sheet_processed} 頁。",
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"分頁格式錯誤：{exc}") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"寫入 Firebase 失敗：{exc}") from exc


@app.get("/api/search")
def search_roll_id(id: str = Query(..., min_length=1, description="退火編號")):
    """Look up all sheets recorded for a given roll ID."""
    safe_id = normalize_roll_id(id)
    if not safe_id:
        raise HTTPException(status_code=400, detail="請輸入有效的退火編號。")

    try:
        db = get_db()
        doc_ref = db.collection(INDEX_COLLECTION).document(safe_id)
        doc = doc_ref.get()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"查詢 Firebase 失敗：{exc}") from exc

    if doc.exists:
        data = doc.to_dict() or {}
        sheets = sorted(data.get("sheets", []))
        return {"found": True, "id": safe_id, "sheets": sheets}

    return {"found": False, "id": safe_id, "sheets": []}


@app.post("/api/admin/verify")
def verify_admin(payload: AdminVerifyRequest):
    """Verify the admin password to unlock maintenance actions."""
    expected = os.getenv("ADMIN_PASSWORD")
    if not expected:
        raise HTTPException(
            status_code=500,
            detail="系統尚未設定管理員密碼 (ADMIN_PASSWORD)，請在環境變數或 Cloud Run Secret 中設定。",
        )
    valid = hmac.compare_digest(payload.password, expected)
    return {"valid": valid}


@app.post("/api/admin/delete")
def delete_sheets(payload: AdminDeleteRequest):
    """Remove specified sheet numbers from Firestore records and optionally roll back last_sheet."""
    _verify_admin_password(payload.password)

    bad_sheets = sorted(set(payload.bad_sheets))
    bad_sheets_set = set(bad_sheets)

    try:
        db = get_db()
        batch = db.batch()
        batch_ops = 0
        deleted_count = 0
        modified_count = 0
        processed_doc_ids = set()

        # Firestore array_contains_any supports at most 10 elements per query
        for i in range(0, len(bad_sheets), 10):
            chunk = bad_sheets[i : i + 10]
            query = db.collection(INDEX_COLLECTION).where("sheets", "array_contains_any", chunk)
            for doc in query.stream():
                if doc.id in processed_doc_ids:
                    continue

                processed_doc_ids.add(doc.id)
                data = doc.to_dict() or {}
                current_sheets = data.get("sheets", [])
                new_sheets = [s for s in current_sheets if s not in bad_sheets_set]

                if not new_sheets:
                    batch.delete(doc.reference)
                    deleted_count += 1
                else:
                    batch.update(doc.reference, {"sheets": firestore.ArrayRemove(bad_sheets)})
                    modified_count += 1

                batch_ops += 1
                if batch_ops >= BATCH_LIMIT:
                    batch.commit()
                    batch = db.batch()
                    batch_ops = 0

        if batch_ops > 0:
            batch.commit()

        if payload.target_last_sheet is not None:
            meta_ref = db.collection(META_COLLECTION).document(META_DOCUMENT)
            meta_ref.set({"last_sheet": payload.target_last_sheet}, merge=True)
            new_last_sheet = payload.target_last_sheet
            msg_suffix = f"系統進度已退回至第 {payload.target_last_sheet} 頁。"
        else:
            new_last_sheet = _get_last_sheet(db)
            msg_suffix = "系統進度保持不變。"

        return {
            "deleted_count": deleted_count,
            "modified_count": modified_count,
            "last_sheet": new_last_sheet,
            "message": f"成功刪除 {deleted_count} 筆空文件，修改 {modified_count} 筆紀錄。{msg_suffix}",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"刪除作業失敗：{exc}") from exc


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_index():
    """Serve the single-page HTML frontend."""
    return FileResponse(str(STATIC_DIR / "index.html"))
