# 退火紀錄增量同步工具 (Annealing Sync)

將原本的 Streamlit 單檔應用重構為 **HTML + CSS + Vanilla JS 前端** 與 **FastAPI 後端** 架構，並配置完整的 **Docker** 與 **Google Cloud Run** 部署設定。

## 專案結構

```text
Annealing_sync/
├── app/
│   ├── __init__.py
│   ├── main.py            # FastAPI 路由與靜態檔案服務
│   ├── firebase_db.py     # Firestore 連線初始化 (支援 ADC / JSON 環境變數 / 金鑰檔)
│   └── excel_parser.py    # Excel 分頁解析與退火編號抽取邏輯
├── static/
│   ├── index.html         # 主頁面 (HTML5)
│   ├── styles.css         # 樣式系統 (Vanilla CSS)
│   └── app.js             # 前端互動邏輯 (Vanilla JS)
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
# 編輯 .env 填入 ADMIN_PASSWORD 與 Firebase 憑證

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
# 建立管理員密碼 Secret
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
  --set-secrets="ADMIN_PASSWORD=annealing-admin-password:latest"
```

若使用跨專案的 Firebase Service Account Secret，請加上：

```bash
gcloud run deploy annealing-sync \
  --source . \
  --region asia-east1 \
  --allow-unauthenticated \
  --set-secrets="ADMIN_PASSWORD=annealing-admin-password:latest,FIREBASE_SERVICE_ACCOUNT_JSON=annealing-firebase-sa:latest"
```

## API 端點一覽

| 方法 | 路徑 | 說明 |
| --- | --- | --- |
| `GET` | `/api/health` | Cloud Run 健康檢查 |
| `GET` | `/api/status` | 取得目前 `last_sheet` 進度與管理員密碼設定狀態 |
| `POST` | `/api/preview` | 上傳 `.xlsx` / `.xlsm` 並回傳大於 `last_sheet` 的新增分頁預覽 |
| `POST` | `/api/sync` | 批次寫入新增退火紀錄並更新 `last_sheet` |
| `GET` | `/api/search?id=...` | 反查指定退火編號出現的所有分頁 |
| `POST` | `/api/admin/verify` | 驗證管理員密碼 |
| `POST` | `/api/admin/delete` | 刪除指定分頁（區間退回或指定單頁/多頁抽除） |
