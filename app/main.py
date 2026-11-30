"""FastAPI backend for the Annealing Sync application.

內建與 roll-check-app-v5 網頁版同等級的安全驗證與防護：
1. HMAC-SHA256 簽章登入 Cookie（含過期時間與隨機 Nonce）
2. 登入與管理員密碼防暴力破解限流 + 錯誤延遲 + 驗證稽核紀錄
3. 受控靜態資源服務（僅放行登入頁樣式，封鎖直接存取 index.html，防止路徑穿越）
4. 全站安全標頭、防搜尋引擎收錄（robots.txt / X-Robots-Tag）、正式環境關閉 OpenAPI 文件
5. 上傳檔案大小上限與 Excel ZIP Magic Bytes 真實格式驗證
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import os
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
)
from firebase_admin import firestore
from pydantic import BaseModel, Field

from app.excel_parser import normalize_roll_id, parse_excel_incremental
from app.firebase_db import get_db
from app.security import (
    SlidingWindowRateLimiter,
    extract_client_ip,
    parse_positive_int_env,
    validate_excel_upload,
)

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

META_COLLECTION = "system_meta"
META_DOCUMENT = "annealing_sync"
INDEX_COLLECTION = "roll_annealing_index"
BATCH_LIMIT = 400

# 僅在明確設定 APP_ENV=DEV 時開放互動式 OpenAPI 文件，避免正式環境暴露所有路由與參數
_IS_DEV_ENV = os.environ.get("APP_ENV", "PROD").strip().upper() == "DEV"
app = FastAPI(
    title="退火紀錄增量同步工具",
    version="2.1.0",
    docs_url="/docs" if _IS_DEV_ENV else None,
    redoc_url="/redoc" if _IS_DEV_ENV else None,
    openapi_url="/openapi.json" if _IS_DEV_ENV else None,
)

# 登入頁唯一需要的公開靜態檔；其餘靜態資源（如 app.js）必須登入後才可讀取
PUBLIC_STATIC_FILES = frozenset({"styles.css"})
# 禁止透過 /static/index.html 直接存取主頁，一律經由首頁路由 "/" 驗證
BLOCKED_STATIC_FILES = frozenset({"index.html"})

MAX_UPLOAD_MB = parse_positive_int_env("MAX_UPLOAD_MB", 25)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

RATE_LIMIT_PER_MIN = parse_positive_int_env("RATE_LIMIT_PER_MIN", 30)
_rate_limiter = SlidingWindowRateLimiter(max_requests=RATE_LIMIT_PER_MIN, window_seconds=60)

# 登入失敗防暴力破解限流：預設同 IP 10 分鐘內最多失敗 8 次
LOGIN_MAX_ATTEMPTS = parse_positive_int_env("LOGIN_MAX_ATTEMPTS", 8)
LOGIN_WINDOW_SECONDS = parse_positive_int_env("LOGIN_WINDOW_SECONDS", 600)
_login_rate_limiter = SlidingWindowRateLimiter(
    max_requests=LOGIN_MAX_ATTEMPTS,
    window_seconds=LOGIN_WINDOW_SECONDS,
)

# 管理員維護密碼防暴力破解限流：預設同 IP 10 分鐘內最多失敗 8 次
_admin_rate_limiter = SlidingWindowRateLimiter(
    max_requests=LOGIN_MAX_ATTEMPTS,
    window_seconds=LOGIN_WINDOW_SECONDS,
)

# SSO 快速登入端點限流：預設同 IP 每分鐘最多 20 次
SSO_RATE_LIMIT_PER_MIN = parse_positive_int_env("SSO_RATE_LIMIT_PER_MIN", 20)
_sso_rate_limiter = SlidingWindowRateLimiter(
    max_requests=SSO_RATE_LIMIT_PER_MIN,
    window_seconds=60,
)

# 登入 Session 有效期限（預設 7 天），由後端簽章驗證強制執行
SESSION_TTL_SECONDS = parse_positive_int_env("SESSION_TTL_SECONDS", 86400 * 7)

# 若未設定 SECRET_AUTH_TOKEN，使用本次行程動態產生的隨機金鑰，避免寫死預設值遭繞過
_RUNTIME_FALLBACK_SECRET = secrets.token_hex(32)
_warned_missing_secret = False

# 記錄已使用過的一次性 SSO nonce（key: nonce, value: 過期時間戳），防止重放攻擊
SSO_TOKEN_TTL_SECONDS = parse_positive_int_env("SSO_TOKEN_TTL_SECONDS", 60)
_used_sso_nonces: Dict[str, float] = {}


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """為全站回應補上基礎安全標頭與防搜尋引擎收錄標頭。"""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
    return response


def _is_auth_disabled() -> bool:
    return os.environ.get("DISABLE_AUTH", "false").strip().lower() in {"true", "1", "t", "yes"}


def _get_system_password() -> Optional[str]:
    return os.environ.get("SYSTEM_PASSWORD")


def _get_login_fail_delay_seconds() -> float:
    """密碼錯誤時加入短暫延遲（毫秒），增加暴力猜測成本。"""
    delay_ms = parse_positive_int_env("LOGIN_FAIL_DELAY_MS", 400)
    return delay_ms / 1000.0


def _get_secret_token() -> str:
    """取得 Cookie 簽章用密鑰；若未設定環境變數則退回行程隨機金鑰並印出警告。"""
    global _warned_missing_secret
    env_secret = (os.environ.get("SECRET_AUTH_TOKEN") or "").strip()
    if env_secret:
        return env_secret
    if not _warned_missing_secret:
        _warned_missing_secret = True
        print("⚠️ [安全警告] 未設定 SECRET_AUTH_TOKEN 環境變數，已改用本次行程隨機金鑰（重啟後所有登入將失效）。")
    return _RUNTIME_FALLBACK_SECRET


def _get_sso_shared_secret() -> str:
    return os.environ.get("SSO_SHARED_SECRET", "").strip()


def _get_client_ip(request: Request) -> str:
    return extract_client_ip(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
    )


def _log_auth_event(event: str, client_ip: str, request: Request, detail: str = "") -> None:
    """輸出精簡的驗證稽核 Log（絕不記錄密碼或權杖內容），供 Cloud Logging 追蹤異常。"""
    ua = (request.headers.get("user-agent") or "-").replace("\n", " ").replace("\r", " ")[:120]
    suffix = f" detail={detail}" if detail else ""
    print(f"[AUTH] event={event} ip={client_ip} ua={ua}{suffix}")


def _is_https_request(request: Request) -> bool:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


def _issue_session_cookie_value(ttl_seconds: Optional[int] = None) -> str:
    """簽發含過期時間戳與隨機 Nonce 的 HMAC-SHA256 登入 Cookie 值。"""
    ttl = SESSION_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    exp_ts = str(int(time.time()) + ttl)
    nonce = secrets.token_hex(16)
    payload = f"v1.{exp_ts}.{nonce}"
    sig = hmac.new(
        _get_secret_token().encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_cookie(token: str) -> bool:
    """驗證登入 Cookie 的 HMAC-SHA256 簽章與伺服器端過期時間。"""
    if not token:
        return False

    parts = token.split(".")
    if len(parts) != 4:
        return False

    version, exp_str, nonce, sig = parts
    if version != "v1" or not nonce or not sig:
        return False

    try:
        exp_ts = int(exp_str)
    except ValueError:
        return False

    if exp_ts <= int(time.time()):
        return False

    payload = f"{version}.{exp_str}.{nonce}"
    expected_sig = hmac.new(
        _get_secret_token().encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def _set_auth_cookie(resp: RedirectResponse, request: Request) -> None:
    """統一核發含安全旗標的登入 Cookie。"""
    resp.set_cookie(
        key="auth_token",
        value=_issue_session_cookie_value(),
        httponly=True,
        secure=_is_https_request(request),
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )


def _verify_sso_token(token: str) -> bool:
    """驗證短期一次性 HMAC-SHA256 簽章權杖（需設定 SSO_SHARED_SECRET）。"""
    sso_secret = _get_sso_shared_secret()
    if not sso_secret or not token:
        return False

    parts = token.split(".")
    if len(parts) != 3:
        return False

    ts_str, nonce, sig = parts
    if not nonce or not sig:
        return False

    try:
        issued_at = int(ts_str)
    except ValueError:
        return False

    now = time.time()
    expired = [k for k, exp in _used_sso_nonces.items() if exp <= now]
    for k in expired:
        _used_sso_nonces.pop(k, None)

    if abs(now - issued_at) > SSO_TOKEN_TTL_SECONDS:
        return False

    if nonce in _used_sso_nonces:
        return False

    payload = f"{ts_str}.{nonce}"
    expected_sig = hmac.new(
        sso_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(sig, expected_sig):
        return False

    _used_sso_nonces[nonce] = now + SSO_TOKEN_TTL_SECONDS + 5
    return True


def _is_authenticated(request: Request) -> bool:
    if _is_auth_disabled():
        return True
    token = request.cookies.get("auth_token", "")
    return _verify_session_cookie(token)


def _require_auth(request: Request) -> None:
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="尚未登入或登入已逾時，請重新驗證。")


def _enforce_api_rate_limit(request: Request) -> None:
    client_ip = _get_client_ip(request)
    allowed, retry_after = _rate_limiter.allow(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"請求過於頻繁，請於 {retry_after} 秒後再試。",
            headers={"Retry-After": str(retry_after)},
        )


def _render_login_html(error_msg: str = "") -> str:
    err_block = (
        f'<div class="banner banner-danger login-error" role="alert">{html.escape(error_msg)}</div>'
        if error_msg
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="theme-color" content="#f5f3ee" />
  <meta name="robots" content="noindex, nofollow" />
  <title>系統驗證 — 退火紀錄增量同步工具</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link
    href="https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@500;600;700&display=swap"
    rel="stylesheet"
  />
  <script>
    (function () {{
      try {{
        var saved = localStorage.getItem("annealing-theme");
        var prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
        var theme = saved === "dark" || saved === "light" ? saved : (prefersDark ? "dark" : "light");
        document.documentElement.dataset.theme = theme;
        var meta = document.querySelector('meta[name="theme-color"]');
        if (meta) meta.setAttribute("content", theme === "dark" ? "#121316" : "#f5f3ee");
      }} catch (e) {{}}
    }})();
  </script>
  <link rel="stylesheet" href="/static/styles.css" />
</head>
<body class="login-body">
  <button
    id="theme-toggle-btn"
    type="button"
    class="utility-btn theme-toggle-btn login-theme-toggle"
    title="切換深淺色模式"
    aria-label="切換深淺色模式"
    aria-pressed="false"
  >
    <svg class="icon-moon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" />
    </svg>
    <svg class="icon-sun" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2" />
      <path d="M12 20v2" />
      <path d="m4.93 4.93 1.41 1.41" />
      <path d="m17.66 17.66 1.41 1.41" />
      <path d="M2 12h2" />
      <path d="M20 12h2" />
      <path d="m6.34 17.66-1.41 1.41" />
      <path d="m19.07 4.93-1.41 1.41" />
    </svg>
    <span id="theme-toggle-label">深色</span>
  </button>
  <main class="login-card">
    <div class="login-brand">
      <div class="brand-mark login-brand-mark" aria-hidden="true">
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>
        </svg>
      </div>
      <h1>退火紀錄增量同步工具</h1>
      <p class="login-subtitle">請輸入系統密碼以解鎖進入</p>
    </div>
    {err_block}
    <form action="/auth/login" method="post" class="login-form">
      <label class="sr-only" for="login-password">系統密碼</label>
      <input
        id="login-password"
        type="password"
        name="password"
        class="text-input login-input"
        placeholder="請輸入系統密碼"
        autocomplete="current-password"
        required
        autofocus
      />
      <button type="submit" class="btn btn-primary login-submit-btn">解鎖進入</button>
    </form>
  </main>
  <script>
    (function () {{
      var key = "annealing-theme";
      var btn = document.getElementById("theme-toggle-btn");
      var label = document.getElementById("theme-toggle-label");
      var meta = document.querySelector('meta[name="theme-color"]');
      var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

      function getSaved() {{
        try {{
          var v = localStorage.getItem(key);
          return v === "dark" || v === "light" ? v : null;
        }} catch (e) {{
          return null;
        }}
      }}

      function apply(theme, persist) {{
        var resolved = theme === "dark" ? "dark" : "light";
        document.documentElement.dataset.theme = resolved;
        if (meta) meta.setAttribute("content", resolved === "dark" ? "#121316" : "#f5f3ee");
        if (btn) {{
          var isDark = resolved === "dark";
          var text = isDark ? "切換為淺色模式" : "切換為深色模式";
          btn.setAttribute("aria-pressed", String(isDark));
          btn.setAttribute("aria-label", text);
          btn.setAttribute("title", text);
        }}
        if (label) label.textContent = resolved === "dark" ? "淺色" : "深色";
        if (persist) {{
          try {{ localStorage.setItem(key, resolved); }} catch (e) {{}}
        }}
      }}

      apply(getSaved() || (mq && mq.matches ? "dark" : "light"), false);

      if (btn) {{
        btn.addEventListener("click", function () {{
          var next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
          apply(next, true);
        }});
      }}

      if (mq) {{
        var onChange = function (e) {{
          if (!getSaved()) apply(e.matches ? "dark" : "light", false);
        }};
        if (typeof mq.addEventListener === "function") mq.addEventListener("change", onChange);
        else if (typeof mq.addListener === "function") mq.addListener(onChange);
      }}
    }})();
  </script>
</body>
</html>"""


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


async def _verify_admin_password(request: Request, password: str) -> bool:
    """驗證管理員密碼並套用防暴力破解限流與失敗延遲。"""
    client_ip = _get_client_ip(request)
    allowed, retry_after = _admin_rate_limiter.check(client_ip)
    if not allowed:
        _log_auth_event("admin_rate_limited", client_ip, request, detail=f"retry_after={retry_after}s")
        raise HTTPException(
            status_code=429,
            detail=f"管理員密碼嘗試次數過多，請於 {retry_after} 秒後再試。",
            headers={"Retry-After": str(retry_after)},
        )

    expected = os.getenv("ADMIN_PASSWORD")
    if not expected:
        raise HTTPException(
            status_code=500,
            detail="系統尚未設定管理員密碼 (ADMIN_PASSWORD)，請在環境變數或 Cloud Run Secret 中設定。",
        )

    if hmac.compare_digest(password, expected):
        _admin_rate_limiter.reset(client_ip)
        _log_auth_event("admin_verify_success", client_ip, request)
        return True

    _admin_rate_limiter.record(client_ip)
    _log_auth_event("admin_verify_failed", client_ip, request)
    delay = _get_login_fail_delay_seconds()
    if delay > 0:
        await asyncio.sleep(delay)
    return False


# ============================================================================
# 公開健康檢查與爬蟲封鎖端點
# ============================================================================


@app.get("/healthz")
@app.get("/api/health")
def health_check():
    """Lightweight health check endpoint for Cloud Run."""
    return {"status": "ok"}


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """告知搜尋引擎與爬蟲禁止索引全站內容。"""
    return PlainTextResponse(
        content="User-agent: *\nDisallow: /\n",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ============================================================================
# 登入 / 登出 / SSO 驗證端點
# ============================================================================


@app.post("/auth/login")
async def login(request: Request, password: str = Form(...)):
    client_ip = _get_client_ip(request)
    allowed, retry_after = _login_rate_limiter.check(client_ip)
    if not allowed:
        _log_auth_event("login_rate_limited", client_ip, request, detail=f"retry_after={retry_after}s")
        return HTMLResponse(
            content=_render_login_html(f"登入嘗試次數過多，請於 {retry_after} 秒後再試。"),
            status_code=429,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )

    sys_pw = _get_system_password()
    if not sys_pw:
        return HTMLResponse(
            content=_render_login_html("伺服器尚未設定 SYSTEM_PASSWORD 環境變數，請聯絡管理員。"),
            status_code=500,
            headers={"Cache-Control": "no-store"},
        )

    if hmac.compare_digest(password, sys_pw):
        _login_rate_limiter.reset(client_ip)
        _log_auth_event("login_success", client_ip, request)
        resp = RedirectResponse(url="/", status_code=303)
        _set_auth_cookie(resp, request)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    _login_rate_limiter.record(client_ip)
    _log_auth_event("login_failed", client_ip, request)
    delay = _get_login_fail_delay_seconds()
    if delay > 0:
        await asyncio.sleep(delay)

    return HTMLResponse(
        content=_render_login_html("密碼錯誤，請重新輸入。"),
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/auth/logout")
async def logout(request: Request):
    _log_auth_event("logout", _get_client_ip(request), request)
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie("auth_token", path="/")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/auth/sso")
async def sso_login(request: Request, token: str = ""):
    """接收短期一次性 HMAC-SHA256 簽章權杖，驗證通過後直接核發登入 Cookie。"""
    if _is_auth_disabled() or _is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)

    client_ip = _get_client_ip(request)
    allowed, retry_after = _sso_rate_limiter.allow(client_ip)
    if not allowed:
        _log_auth_event("sso_rate_limited", client_ip, request, detail=f"retry_after={retry_after}s")
        return HTMLResponse(
            content=_render_login_html(f"快速登入請求過於頻繁，請於 {retry_after} 秒後再試。"),
            status_code=429,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )

    if _verify_sso_token(token):
        _log_auth_event("sso_success", client_ip, request)
        resp = RedirectResponse(url="/", status_code=303)
        _set_auth_cookie(resp, request)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    _log_auth_event("sso_failed", client_ip, request)
    return HTMLResponse(
        content=_render_login_html("快速登入連結已逾時或無效，請輸入系統密碼登入。"),
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )


# ============================================================================
# 受控靜態檔案與首頁路由
# ============================================================================


@app.get("/static/{file_path:path}", include_in_schema=False)
async def serve_static(request: Request, file_path: str):
    """受控靜態檔服務：僅放行登入頁所需 CSS，其餘前端腳本需先通過登入驗證。"""
    if not STATIC_DIR.exists():
        raise HTTPException(status_code=404, detail="找不到靜態資源目錄")

    normalized = file_path.lstrip("/")
    if normalized in BLOCKED_STATIC_FILES:
        raise HTTPException(status_code=404, detail="找不到檔案")

    if normalized not in PUBLIC_STATIC_FILES:
        _require_auth(request)

    static_root = STATIC_DIR.resolve()
    target = (static_root / normalized).resolve()
    # 防止路徑穿越（Path Traversal）讀取靜態目錄以外的檔案
    if static_root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="找不到檔案")

    headers = {"Cache-Control": "private, no-cache"} if normalized not in PUBLIC_STATIC_FILES else {}
    return FileResponse(str(target), headers=headers)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def serve_index(request: Request):
    """未登入時顯示系統密碼驗證頁；通過驗證後提供主介面。"""
    if not _is_authenticated(request):
        return HTMLResponse(
            content=_render_login_html(),
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )

    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=500, detail="找不到前端介面檔案 index.html")
    return FileResponse(
        str(index_file),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


# ============================================================================
# 受保護的業務 API 端點
# ============================================================================


@app.get("/api/status")
def get_status(request: Request):
    """Return current sync progress and admin configuration state."""
    _require_auth(request)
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
async def preview_excel(request: Request, file: UploadFile = File(...)):
    """Parse an uploaded Excel workbook and preview sheets newer than last_sheet."""
    _require_auth(request)
    _enforce_api_rate_limit(request)

    filename = file.filename or ""
    file_bytes = await file.read(MAX_UPLOAD_BYTES + 1 if MAX_UPLOAD_BYTES > 0 else -1)
    validation_err = validate_excel_upload(filename, file_bytes, MAX_UPLOAD_BYTES)
    if validation_err:
        status_code, detail = validation_err
        raise HTTPException(status_code=status_code, detail=detail)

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
def execute_sync(request: Request, payload: SyncRequest):
    """Commit parsed incremental sheet records to Firestore in batches."""
    _require_auth(request)
    _enforce_api_rate_limit(request)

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
def search_roll_id(request: Request, id: str = Query(..., min_length=1, description="退火編號")):
    """Look up all sheets recorded for a given roll ID."""
    _require_auth(request)
    _enforce_api_rate_limit(request)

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
async def verify_admin(request: Request, payload: AdminVerifyRequest):
    """Verify the admin password to unlock maintenance actions."""
    _require_auth(request)
    valid = await _verify_admin_password(request, payload.password)
    return {"valid": valid}


@app.post("/api/admin/delete")
async def delete_sheets(request: Request, payload: AdminDeleteRequest):
    """Remove specified sheet numbers from Firestore records and optionally roll back last_sheet."""
    _require_auth(request)
    if not await _verify_admin_password(request, payload.password):
        raise HTTPException(status_code=403, detail="管理員密碼錯誤")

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
