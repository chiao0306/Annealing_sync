"""Annealing Sync 登入驗證與安全防護自動化測試。"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
import unittest
from unittest.mock import MagicMock, patch

from app.security import (
    SlidingWindowRateLimiter,
    extract_client_ip,
    parse_positive_int_env,
    validate_excel_upload,
)

try:
    from fastapi.testclient import TestClient
    import app.main as main_module
    from app.main import app as fastapi_app

    HAS_TESTCLIENT = True
except Exception:
    main_module = None
    fastapi_app = None
    HAS_TESTCLIENT = False


class SecurityPrimitivesTests(unittest.TestCase):
    def test_extract_client_ip_respects_trust_proxy_hops(self):
        # 模擬客戶端偽造左側 IP，Cloud Run GFE 附加真實 IP 在末端
        xff = "1.2.3.4, 203.0.113.55"
        self.assertEqual(extract_client_ip(xff, "10.0.0.1", trust_proxy_hops=1), "203.0.113.55")
        self.assertEqual(extract_client_ip(xff, "10.0.0.1", trust_proxy_hops=2), "1.2.3.4")
        self.assertEqual(extract_client_ip(None, "10.0.0.1"), "10.0.0.1")
        self.assertEqual(extract_client_ip(None, None), "unknown")

    def test_parse_positive_int_env(self):
        with patch.dict(os.environ, {"TEST_INT_VALID": "42", "TEST_INT_BAD": "abc", "TEST_INT_NEG": "-5"}):
            self.assertEqual(parse_positive_int_env("TEST_INT_VALID", 10), 42)
            self.assertEqual(parse_positive_int_env("TEST_INT_BAD", 10), 10)
            self.assertEqual(parse_positive_int_env("TEST_INT_NEG", 10), 10)
            self.assertEqual(parse_positive_int_env("TEST_INT_MISSING", 10), 10)

    def test_validate_excel_upload(self):
        valid_zip = b"PK\x03\x04fake-xlsx-content"
        self.assertIsNone(validate_excel_upload("book.xlsx", valid_zip, 1024))
        self.assertIsNone(validate_excel_upload("book.XLSM", valid_zip, 1024))

        # 副檔名不符
        err_ext = validate_excel_upload("book.csv", valid_zip, 1024)
        self.assertIsNotNone(err_ext)
        self.assertEqual(err_ext[0], 400)

        # 空檔案
        err_empty = validate_excel_upload("book.xlsx", b"", 1024)
        self.assertIsNotNone(err_empty)
        self.assertEqual(err_empty[0], 400)

        # 超過上限
        err_big = validate_excel_upload("book.xlsx", valid_zip, 5)
        self.assertIsNotNone(err_big)
        self.assertEqual(err_big[0], 413)

        # 偽造副檔名（非 ZIP Magic Bytes）
        err_magic = validate_excel_upload("fake.xlsx", b"<html>not excel</html>", 1024)
        self.assertIsNotNone(err_magic)
        self.assertEqual(err_magic[0], 400)

    def test_sliding_window_rate_limiter(self):
        limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
        self.assertEqual(limiter.allow("1.1.1.1", now=100.0)[0], True)
        self.assertEqual(limiter.allow("1.1.1.1", now=110.0)[0], True)
        allowed, retry_after = limiter.allow("1.1.1.1", now=120.0)
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)
        # 視窗滑過後恢復放行
        self.assertEqual(limiter.allow("1.1.1.1", now=161.0)[0], True)


@unittest.skipUnless(HAS_TESTCLIENT, "環境未安裝 fastapi/httpx，跳過路由整合測試")
class AuthAndSecurityRouteTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = patch.dict(
            os.environ,
            {
                "SYSTEM_PASSWORD": "test-system-password",
                "SECRET_AUTH_TOKEN": "test-cookie-secret-token",
                "ADMIN_PASSWORD": "test-admin-password",
                "DISABLE_AUTH": "false",
                "LOGIN_FAIL_DELAY_MS": "0",
            },
            clear=False,
        )
        self.env_patcher.start()
        main_module._login_rate_limiter.clear_all()
        main_module._admin_rate_limiter.clear_all()
        main_module._sso_rate_limiter.clear_all()
        main_module._rate_limiter.clear_all()
        main_module._used_sso_nonces.clear()
        self.client = TestClient(fastapi_app)

    def tearDown(self):
        self.env_patcher.stop()

    def _login(self):
        resp = self.client.post(
            "/auth/login",
            data={"password": "test-system-password"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        return resp

    def test_health_endpoints_accessible_without_auth(self):
        for path in ("/healthz", "/api/health"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"status": "ok"})

    def test_robots_txt_and_security_headers(self):
        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn("Disallow: /", robots.text)

        login_page = self.client.get("/")
        self.assertEqual(login_page.status_code, 200)
        self.assertIn('name="robots" content="noindex, nofollow"', login_page.text)
        self.assertIn('action="/auth/login"', login_page.text)
        self.assertEqual(login_page.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(login_page.headers.get("x-frame-options"), "DENY")
        self.assertEqual(login_page.headers.get("referrer-policy"), "no-referrer")
        self.assertIn("noindex", login_page.headers.get("x-robots-tag", ""))
        self.assertIn("no-store", login_page.headers.get("cache-control", ""))

    def test_unauthenticated_api_endpoints_blocked(self):
        self.assertEqual(self.client.get("/api/status").status_code, 401)
        self.assertEqual(self.client.get("/api/search?id=A123").status_code, 401)
        self.assertEqual(
            self.client.post("/api/sync", json={"pending_writes": {"1": ["A1"]}, "max_sheet_processed": 1}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/api/admin/verify", json={"password": "test-admin-password"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/api/admin/delete", json={"password": "test-admin-password", "bad_sheets": [1]}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/preview",
                files={"file": ("test.xlsx", b"PK\x03\x04abc", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            ).status_code,
            401,
        )

    def test_static_files_and_docs_protected(self):
        # 未登入時：styles.css 放行（供登入頁使用）、app.js 需驗證、index.html 直接封鎖
        self.assertEqual(self.client.get("/static/styles.css").status_code, 200)
        self.assertEqual(self.client.get("/static/app.js").status_code, 401)
        self.assertEqual(self.client.get("/static/index.html").status_code, 404)

        # 正式環境預設應關閉 OpenAPI 文件頁
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/redoc").status_code, 404)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)

        # 登入後可讀取 app.js，但 /static/index.html 與路徑穿越依然封鎖
        self._login()
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)
        self.assertEqual(self.client.get("/static/index.html").status_code, 404)
        self.assertEqual(self.client.get("/static/..%2Frequirements.txt").status_code, 404)

    def test_login_access_and_logout_flow(self):
        # 錯誤密碼回 401
        bad = self.client.post("/auth/login", data={"password": "wrong-password"})
        self.assertEqual(bad.status_code, 401)
        self.assertIn("密碼錯誤", bad.text)

        # 正確密碼取得簽章 Cookie
        ok = self._login()
        self.assertIn("auth_token", ok.cookies)
        self.assertTrue(ok.cookies.get("auth_token", "").startswith("v1."))

        # 登入後可取得主頁 HTML
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn('id="dropzone"', home.text)
        self.assertIn('/auth/logout', home.text)

        # 登入後可存取 /api/status（mock Firebase）
        mock_db = MagicMock()
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {"last_sheet": 123}
        mock_db.collection.return_value.document.return_value.get.return_value = mock_doc
        with patch.object(main_module, "get_db", return_value=mock_db):
            status_resp = self.client.get("/api/status")
            self.assertEqual(status_resp.status_code, 200)
            self.assertEqual(status_resp.json()["last_sheet"], 123)

        # 登出清除 Cookie，再次存取 API 回 401
        logout = self.client.get("/auth/logout", follow_redirects=False)
        self.assertEqual(logout.status_code, 303)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_signed_session_cookie_rejects_expired_tampered_and_raw_secret(self):
        ok = self._login()
        cookie_val = ok.cookies.get("auth_token", "")
        self.assertTrue(cookie_val.startswith("v1."))
        self.assertNotEqual(cookie_val, "test-cookie-secret-token")

        for bad_cookie in ("test-cookie-secret-token", "default-random-token-xyz", "v1.9999999999.abc.tampered"):
            self.client.cookies.set("auth_token", bad_cookie)
            self.assertEqual(self.client.get("/api/status").status_code, 401)

        expired_cookie = main_module._issue_session_cookie_value(ttl_seconds=-10)
        self.client.cookies.set("auth_token", expired_cookie)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

        with patch.dict(os.environ, {"SECRET_AUTH_TOKEN": ""}, clear=False):
            fallback = main_module._get_secret_token()
            self.assertGreaterEqual(len(fallback), 32)

    def test_login_brute_force_rate_limit_and_reset(self):
        small_limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=600)
        with patch.object(main_module, "_login_rate_limiter", small_limiter):
            headers = {"x-forwarded-for": "198.51.100.77"}
            for _ in range(3):
                resp = self.client.post("/auth/login", data={"password": "wrong"}, headers=headers)
                self.assertEqual(resp.status_code, 401)

            # 第 4 次即使輸入正確密碼也應被 429 擋下
            blocked = self.client.post(
                "/auth/login",
                data={"password": "test-system-password"},
                headers=headers,
                follow_redirects=False,
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)

            # 不同 IP 不受影響，且登入成功後重置失敗次數
            other_headers = {"x-forwarded-for": "198.51.100.88"}
            self.assertEqual(
                self.client.post("/auth/login", data={"password": "wrong"}, headers=other_headers).status_code,
                401,
            )
            ok = self.client.post(
                "/auth/login",
                data={"password": "test-system-password"},
                headers=other_headers,
                follow_redirects=False,
            )
            self.assertEqual(ok.status_code, 303)
            self.assertEqual(small_limiter.check("198.51.100.88"), (True, 0))

    def test_admin_verify_rate_limit(self):
        self._login()
        small_admin_limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=600)
        with patch.object(main_module, "_admin_rate_limiter", small_admin_limiter):
            headers = {"x-forwarded-for": "203.0.113.44"}
            r1 = self.client.post("/api/admin/verify", json={"password": "wrong"}, headers=headers)
            self.assertEqual(r1.status_code, 200)
            self.assertFalse(r1.json()["valid"])

            r2 = self.client.post("/api/admin/verify", json={"password": "wrong"}, headers=headers)
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.json()["valid"])

            r3 = self.client.post("/api/admin/verify", json={"password": "test-admin-password"}, headers=headers)
            self.assertEqual(r3.status_code, 429)
            self.assertIn("Retry-After", r3.headers)

    def test_preview_rejects_fake_excel_magic_bytes(self):
        self._login()
        resp = self.client.post(
            "/api/preview",
            files={"file": ("fake.xlsx", b"not-a-real-zip-file", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("非有效的 Excel 格式", resp.json()["detail"])

    def test_sso_login_flow(self):
        def make_token(secret: str, ts: int, nonce: str) -> str:
            payload = f"{ts}.{nonce}"
            sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
            return f"{payload}.{sig}"

        # 未設定 SSO_SHARED_SECRET 時應拒絕
        with patch.dict(os.environ, {"SSO_SHARED_SECRET": ""}, clear=False):
            tok = make_token("shared-sso-secret", int(time.time()), "nonce-unconfigured")
            self.assertEqual(self.client.get(f"/auth/sso?token={tok}", follow_redirects=False).status_code, 401)

        with patch.dict(os.environ, {"SSO_SHARED_SECRET": "shared-sso-secret"}, clear=False):
            # 過期權杖應拒絕
            expired_tok = make_token("shared-sso-secret", int(time.time()) - 120, "nonce-expired")
            self.assertEqual(self.client.get(f"/auth/sso?token={expired_tok}", follow_redirects=False).status_code, 401)

            # 有效權杖應核發 Cookie 並 303 導向首頁
            valid_tok = make_token("shared-sso-secret", int(time.time()), "nonce-valid-once")
            resp_ok = self.client.get(f"/auth/sso?token={valid_tok}", follow_redirects=False)
            self.assertEqual(resp_ok.status_code, 303)
            self.assertEqual(resp_ok.headers.get("location"), "/")
            self.assertIn("auth_token", resp_ok.cookies)

            # 登出後重放同一組權杖應被一次性 nonce 防護擋下
            self.client.get("/auth/logout", follow_redirects=False)
            self.assertEqual(self.client.get(f"/auth/sso?token={valid_tok}", follow_redirects=False).status_code, 401)


if __name__ == "__main__":
    unittest.main()
