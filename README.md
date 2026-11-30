# 退火紀錄增量同步工具 (Annealing Sync)

將原本的 Streamlit 單檔應用重構為 **HTML + CSS + Vanilla JS 前端** 與 **FastAPI 後端** 架構，並配置完整的 **系統登入驗證與安全防護**、**Docker** 與 **Google Cloud Run** 部署設定。

## 安全驗證與防護機制

- **網頁入口密碼驗證**：未登入時存取 `/` 顯示系統密碼驗證頁，需通過 `SYSTEM_PASSWORD` 驗證後才可進入主介面。
- **HMAC-SHA256 簽章 Session Cookie**：登入後核發 `v1.<exp>.<nonce>.<sig>` 格式的 `HttpOnly` / `SameSite=Lax` / `Secure`（HTTPS）Cookie，由伺服器端強制驗證簽章與有效期限（預設 7 天）。
- **防暴力破解與限流**：登入端點與管理員密碼驗證均套用單一 IP 滑動視窗限流（預設 10 分鐘最多失敗 8 次）與失敗延遲（預設 400ms）；業務 API 另有限流（預設每分鐘 30 次）。
- **受控靜態檔案與防爬蟲**：未登入時僅放行登入頁樣式（`styles.css`），封鎖 `/static/index.html` 與未驗證讀取 `app.js`，並防範路徑穿越；正式環境（`APP_ENV=PROD`）關閉 `/docs`、`/redoc`、`/openapi.json`，全站加上安全標頭與 `robots.txt` 禁止索引。
- **檔案上傳安全驗證**：`/api/preview` 強制檢查檔案大小上限（預設 25 MB）與 OpenXML ZIP Magic Bytes，避免偽造副檔名或超大檔耗盡記憶體。

## 專案結構

```text
Annealing_sync/
├── app/
│   ├── __init__.py
│   ├── main.py            # FastAPI 路由、登入驗證、安全標頭與受控靜態檔案服務
│   ├── security.py        # 滑動視窗限流器、真實 IP 擷取與 Excel 上傳驗證
│   ├── firebase_db.py     # Firestore 連線初始化 (支援 ADC / JSON 環境變數 / 金鑰檔)
│   └── excel_parser.py    # Excel 分頁解析與退火編號抽取邏輯
├── static/
│   ├── index.html         # 主頁面 (HTML5)
│   ├── styles.css         # 樣式系統 (Vanilla CSS，含登入頁樣式)
│   └── app.js             # 前端互動邏輯 (Vanilla JS)
├── tests/
│   └── test_security_and_auth.py  # 登入驗證與安全防護自動化測試
├── Dockerfile             # Cloud Run 專用容器映像檔
├── .dockerignore
├── docker-compose.yml     # 本地 Docker 測試設定
├── .env.example           # 環境變數範本
└── requirements.txt
```

## 本地開發啟動

### 方式 A：直接使用 Python

```bash
cp .env.example .env
# 編輯 .env 填入 SYSTEM_PASSWORD、SECRET_AUTH_TOKEN、ADMIN_PASSWORD 與 Firebase 憑證

pip install -r requirements.txt
uvicorn app.main:app --reload --port 8080
```

開啟瀏覽器前往 `http://localhost:8080`。

### 方式 B：使用 Docker Compose

```bash
cp .env.example .env
# 編輯 .env（若使用金鑰 JSON 檔，請參考 docker-compose.yml 掛載 volume）

docker compose up --build
```

## 部署至 Google Cloud Run

### 1. 準備 Secret（建議使用 Secret Manager）

```bash
# 建立系統入口登入密碼 Secret
printf "你的系統登入密碼" | gcloud secrets create annealing-system-password --data-file=-

# 建立 Session Cookie 簽章密鑰 Secret（建議隨機 64 字元 hex）
python3 -c "import secrets; print(secrets.token_hex(32), end='')" | gcloud secrets create annealing-secret-auth-token --data-file=-

# 建立管理員密碼 Secret（系統維護刪除用）
printf "你的管理員密碼" | gcloud secrets create annealing-admin-password --data-file=-

# （選用）若 Firebase 專案與 Cloud Run 不在同一個 GCP 專案，可將 Service Account JSON 存成 Secret
gcloud secrets create annealing-firebase-sa --data-file=path/to/firebase-service-account.json
```

> 若 Firestore 與 Cloud Run 在**同一個 GCP 專案**，只需要讓 Cloud Run 使用的 Service Account 具備 `roles/datastore.user`（Cloud Datastore User）權限，即可自動透過 ADC 連線，無需設定 `FIREBASE_SERVICE_ACCOUNT_JSON`。

### 2. 一鍵從原始碼建置並部署至 Cloud Run

```bash
gcloud run deploy annealing-sync \
  --source . \
  --region asia-east1 \
  --allow-unauthenticated \
  --set-secrets="SYSTEM_PASSWORD=annealing-system-password:latest,SECRET_AUTH_TOKEN=annealing-secret-auth-token:latest,ADMIN_PASSWORD=annealing-admin-password:latest"
```

若使用跨專案的 Firebase Service Account Secret，請加上 `FIREBASE_SERVICE_ACCOUNT_JSON=annealing-firebase-sa:latest`。

## API 與驗證端點一覽

| 方法 | 路徑 | 需登入 | 說明 |
| --- | --- | --- | --- |
| `GET` | `/healthz`、`/api/health` | 否 | Cloud Run 健康檢查 |
| `GET` | `/robots.txt` | 否 | 禁止搜尋引擎索引全站 |
| `POST` | `/auth/login` | 否 | 驗證 `SYSTEM_PASSWORD` 並核發簽章 Session Cookie |
| `GET` | `/auth/logout` | 否 | 清除登入 Cookie 並導回登入頁 |
| `GET` | `/auth/sso` | 否 | （選用）驗證一次性短期 HMAC 權杖快速登入（需設定 `SSO_SHARED_SECRET`） |
| `GET` | `/api/status` | 是 | 取得目前 `last_sheet` 進度與管理員密碼設定狀態 |
| `POST` | `/api/preview` | 是 | 上傳 `.xlsx` / `.xlsm` 並回傳大於 `last_sheet` 的新增分頁預覽 |
| `POST` | `/api/sync` | 是 | 批次寫入新增退火紀錄並更新 `last_sheet` |
| `GET` | `/api/search?id=...` | 是 | 反查指定退火編號出現的所有分頁 |
| `POST` | `/api/admin/verify` | 是 | 驗證管理員密碼（含防暴力破解限流） |
| `POST` | `/api/admin/delete` | 是 | 刪除指定分頁（區間退回或指定單頁/多頁抽除） |
