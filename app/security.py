"""安全防護與驗證工具模組。

提供與 roll-check-app-v5 網頁版同等級的後端防護：
1. 上傳檔案大小上限與真實 ZIP Magic Bytes 檢查（擋掉假副檔名與超大檔）
2. 單一 IP 滑動視窗頻率限制（防暴力破解與 API 惡意狂刷）
3. Cloud Run 代理層真實客戶端 IP 擷取（防止偽造 X-Forwarded-For 繞過限流）
"""

from __future__ import annotations

from collections import deque
import os
import threading
import time
from typing import Deque, Dict, Optional, Tuple

# .xlsx 與 .xlsm 本質皆為 OpenXML ZIP 壓縮檔，檔案開頭必為 PK 簽章
EXCEL_ZIP_SIGNATURES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
ALLOWED_EXCEL_EXTENSIONS = (".xlsx", ".xlsm")


def parse_positive_int_env(name: str, default: int) -> int:
    """從環境變數安全讀取非負整數，格式不合法時退回預設值。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def extract_client_ip(
    x_forwarded_for: Optional[str],
    fallback_host: Optional[str],
    trust_proxy_hops: Optional[int] = None,
) -> str:
    """取得呼叫端真實 IP，避免客戶端偽造 X-Forwarded-For 繞過頻率限制。

    在 Cloud Run（Google Front End）架構下，代理層會將真實客戶端 IP 附加於
    X-Forwarded-For 清單末端；預設取右側第 1 個（可透過 TRUST_PROXY_HOPS 調整）。
    """
    if x_forwarded_for:
        ips = [ip.strip() for ip in x_forwarded_for.split(",") if ip.strip()]
        if ips:
            hops = (
                trust_proxy_hops
                if trust_proxy_hops is not None
                else parse_positive_int_env("TRUST_PROXY_HOPS", 1)
            )
            if hops <= 0:
                hops = 1
            idx = max(0, len(ips) - hops)
            return ips[idx]
    return (fallback_host or "").strip() or "unknown"


def validate_excel_upload(
    filename: Optional[str],
    contents: bytes,
    max_bytes: int,
) -> Optional[Tuple[int, str]]:
    """驗證上傳檔案的副檔名、大小與真實 Magic Bytes。

    驗證通過時回傳 None；失敗時回傳 (HTTP 狀態碼, 繁體中文錯誤訊息)。
    """
    if not (filename or "").lower().endswith(ALLOWED_EXCEL_EXTENSIONS):
        return (400, "僅支援 .xlsx 或 .xlsm 格式的 Excel 檔案。")

    if not contents:
        return (400, "上傳的檔案內容為空，請確認後重試。")

    if max_bytes > 0 and len(contents) > max_bytes:
        max_mb = max(1, round(max_bytes / (1024 * 1024)))
        return (413, f"上傳檔案過大，上限為 {max_mb} MB。")

    if not contents.startswith(EXCEL_ZIP_SIGNATURES):
        return (400, "檔案內容非有效的 Excel 格式，請確認檔案未損毀且確實為 .xlsx / .xlsm。")

    return None


class SlidingWindowRateLimiter:
    """單一 IP 滑動視窗頻率限制器（純記憶體、執行緒安全）。"""

    def __init__(self, max_requests: int = 20, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def _prune_stale_locked(self, cutoff: float) -> None:
        """定期清理過期 IP 記錄，避免長時間運行造成記憶體累積。"""
        if len(self._hits) > 1000:
            stale_ips = [ip for ip, q in self._hits.items() if not q or q[-1] <= cutoff]
            for ip in stale_ips:
                del self._hits[ip]

    def check(self, client_ip: str, now: Optional[float] = None) -> Tuple[bool, int]:
        """僅檢查該 IP 目前是否已達限流門檻，不計入新紀錄。"""
        if self.max_requests <= 0:
            return (True, 0)

        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds

        with self._lock:
            self._prune_stale_locked(cutoff)
            queue = self._hits.get(client_ip)
            if not queue:
                return (True, 0)

            while queue and queue[0] <= cutoff:
                queue.popleft()

            if len(queue) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (current - queue[0])) + 1)
                return (False, retry_after)

            return (True, 0)

    def record(self, client_ip: str, now: Optional[float] = None) -> None:
        """記錄一次事件（例如登入失敗），計入滑動視窗。"""
        if self.max_requests <= 0:
            return

        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds

        with self._lock:
            self._prune_stale_locked(cutoff)
            queue = self._hits.setdefault(client_ip, deque())
            while queue and queue[0] <= cutoff:
                queue.popleft()
            queue.append(current)

    def reset(self, client_ip: str) -> None:
        """清除指定 IP 的限流紀錄（例如登入成功後重置失敗次數）。"""
        with self._lock:
            self._hits.pop(client_ip, None)

    def clear_all(self) -> None:
        """清除所有 IP 的限流紀錄（主要供單元測試隔離使用）。"""
        with self._lock:
            self._hits.clear()

    def allow(self, client_ip: str, now: Optional[float] = None) -> Tuple[bool, int]:
        """檢查該 IP 是否在允許頻率內，若放行則同時計入本次請求。"""
        if self.max_requests <= 0:
            return (True, 0)

        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds

        with self._lock:
            self._prune_stale_locked(cutoff)
            queue = self._hits.setdefault(client_ip, deque())
            while queue and queue[0] <= cutoff:
                queue.popleft()

            if len(queue) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (current - queue[0])) + 1)
                return (False, retry_after)

            queue.append(current)
            return (True, 0)
