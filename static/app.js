"use strict";

(() => {
  // =========================================================================
  // Application State
  // =========================================================================
  const state = {
    lastSheet: null,
    adminConfigured: true,
    adminUnlocked: false,
    adminPassword: "",
    previewData: null,
    pendingDelete: null, // { badSheets: number[], targetLastSheet: number | null }
    isDeleting: false,
    isSyncing: false,
  };

  // =========================================================================
  // DOM References
  // =========================================================================
  const el = {
    themeToggleBtn: document.getElementById("theme-toggle-btn"),
    themeToggleLabel: document.getElementById("theme-toggle-label"),
    themeColorMeta: document.querySelector('meta[name="theme-color"]'),
    headerLastSheet: document.getElementById("header-last-sheet"),
    maintenanceLastSheet: document.getElementById("maintenance-last-sheet"),
    refreshStatusBtn: document.getElementById("refresh-status-btn"),
    globalErrorBanner: document.getElementById("global-error-banner"),

    // Upload & Sync
    dropzone: document.getElementById("dropzone"),
    fileInput: document.getElementById("excel-file-input"),
    selectedFileBar: document.getElementById("selected-file-bar"),
    selectedFileName: document.getElementById("selected-file-name"),
    selectedFileSize: document.getElementById("selected-file-size"),
    clearFileBtn: document.getElementById("clear-file-btn"),
    parseLoading: document.getElementById("parse-loading"),
    uploadMessage: document.getElementById("upload-message"),
    previewPanel: document.getElementById("preview-panel"),
    statNewSheets: document.getElementById("stat-new-sheets"),
    statTotalUpdates: document.getElementById("stat-total-updates"),
    statTargetSheet: document.getElementById("stat-target-sheet"),
    previewTableBody: document.getElementById("preview-table-body"),
    syncWarningText: document.getElementById("sync-warning-text"),
    cancelPreviewBtn: document.getElementById("cancel-preview-btn"),
    confirmSyncBtn: document.getElementById("confirm-sync-btn"),

    // Search
    searchForm: document.getElementById("search-form"),
    searchIdInput: document.getElementById("search-id-input"),
    searchSubmitBtn: document.getElementById("search-submit-btn"),
    searchLoading: document.getElementById("search-loading"),
    searchResult: document.getElementById("search-result"),

    // Maintenance
    maintenanceToggleBtn: document.getElementById("maintenance-toggle-btn"),
    maintenanceBody: document.getElementById("maintenance-body"),
    deleteResultBanner: document.getElementById("delete-result-banner"),
    adminAuthForm: document.getElementById("admin-auth-form"),
    adminPasswordInput: document.getElementById("admin-password-input"),
    adminVerifyBtn: document.getElementById("admin-verify-btn"),
    adminAuthStatus: document.getElementById("admin-auth-status"),
    tabRangeBtn: document.getElementById("tab-range-btn"),
    tabSpecificBtn: document.getElementById("tab-specific-btn"),
    panelRange: document.getElementById("panel-range"),
    panelSpecific: document.getElementById("panel-specific"),
    rollbackRangeInput: document.getElementById("rollback-range-input"),
    rangeDeleteBtn: document.getElementById("range-delete-btn"),
    specificSheetsInput: document.getElementById("specific-sheets-input"),
    specificDeleteBtn: document.getElementById("specific-delete-btn"),
    deleteValidationError: document.getElementById("delete-validation-error"),

    // Modal
    modalBackdrop: document.getElementById("delete-modal-backdrop"),
    modalTargetSummary: document.getElementById("modal-target-summary"),
    modalProgressSummary: document.getElementById("modal-progress-summary"),
    modalCancelBtn: document.getElementById("modal-cancel-btn"),
    modalConfirmDeleteBtn: document.getElementById("modal-confirm-delete-btn"),

    // Toast
    toastStack: document.getElementById("toast-stack"),
  };

  // =========================================================================
  // Utilities
  // =========================================================================
  function formatFileSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function showToast(message, type = "default") {
    const toast = document.createElement("div");
    toast.className = `toast${type !== "default" ? ` toast-${type}` : ""}`;
    toast.textContent = message;
    el.toastStack.appendChild(toast);

    window.setTimeout(() => {
      toast.style.opacity = "0";
      toast.style.transition = "opacity 200ms ease";
      window.setTimeout(() => toast.remove(), 220);
    }, 3600);
  }

  function setBanner(node, message, variant = "info") {
    node.className = `banner banner-${variant}`;
    node.textContent = message;
    node.classList.remove("hidden");
  }

  function hideNode(node) {
    node.classList.add("hidden");
  }

  async function apiRequest(url, options = {}) {
    const response = await fetch(url, options);
    if (response.status === 401) {
      window.location.reload();
      throw new Error("登入已逾時，正在導回驗證頁面...");
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      // Non-JSON response fallback
    }
    if (!response.ok) {
      const detail = (data && data.detail) || `請求失敗 (HTTP ${response.status})`;
      throw new Error(detail);
    }
    return data;
  }

  function updateLastSheetDisplay(value) {
    state.lastSheet = value;
    const text = value === null || value === undefined ? "--" : String(value);
    el.headerLastSheet.textContent = text;
    el.maintenanceLastSheet.textContent = text;
  }

  function updateDeleteButtonsState() {
    el.rangeDeleteBtn.disabled =
      !state.adminUnlocked || !el.rollbackRangeInput.value.trim();
    el.specificDeleteBtn.disabled =
      !state.adminUnlocked || !el.specificSheetsInput.value.trim();
  }

  // =========================================================================
  // Theme Management (Light / Dark Mode)
  // =========================================================================
  const THEME_STORAGE_KEY = "annealing-theme";
  const THEME_COLOR_LIGHT = "#f5f3ee";
  const THEME_COLOR_DARK = "#121316";
  const darkMediaQuery =
    window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function getSavedTheme() {
    try {
      const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
      return saved === "dark" || saved === "light" ? saved : null;
    } catch {
      return null;
    }
  }

  function getEffectiveTheme() {
    const saved = getSavedTheme();
    if (saved) return saved;
    return darkMediaQuery && darkMediaQuery.matches ? "dark" : "light";
  }

  function applyTheme(theme, persist = false) {
    const resolved = theme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = resolved;

    if (el.themeColorMeta) {
      el.themeColorMeta.setAttribute(
        "content",
        resolved === "dark" ? THEME_COLOR_DARK : THEME_COLOR_LIGHT
      );
    }

    if (el.themeToggleBtn) {
      const isDark = resolved === "dark";
      const nextActionLabel = isDark ? "切換為淺色模式" : "切換為深色模式";
      el.themeToggleBtn.setAttribute("aria-pressed", String(isDark));
      el.themeToggleBtn.setAttribute("aria-label", nextActionLabel);
      el.themeToggleBtn.setAttribute("title", nextActionLabel);
    }

    if (el.themeToggleLabel) {
      el.themeToggleLabel.textContent = resolved === "dark" ? "淺色" : "深色";
    }

    if (persist) {
      try {
        window.localStorage.setItem(THEME_STORAGE_KEY, resolved);
      } catch {
        // Ignore storage errors (e.g., private browsing restrictions)
      }
    }
  }

  function initTheme() {
    applyTheme(getEffectiveTheme(), false);

    if (el.themeToggleBtn) {
      el.themeToggleBtn.addEventListener("click", () => {
        const current = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
        applyTheme(current === "dark" ? "light" : "dark", true);
      });
    }

    if (darkMediaQuery) {
      const handleSystemChange = (event) => {
        if (!getSavedTheme()) {
          applyTheme(event.matches ? "dark" : "light", false);
        }
      };
      if (typeof darkMediaQuery.addEventListener === "function") {
        darkMediaQuery.addEventListener("change", handleSystemChange);
      } else if (typeof darkMediaQuery.addListener === "function") {
        darkMediaQuery.addListener(handleSystemChange);
      }
    }

    window.addEventListener("storage", (event) => {
      if (event.key === THEME_STORAGE_KEY) {
        applyTheme(getEffectiveTheme(), false);
      }
    });
  }

  // =========================================================================
  // Status Loading
  // =========================================================================
  async function loadStatus(showFeedback = false) {
    el.refreshStatusBtn.classList.add("spinning");
    hideNode(el.globalErrorBanner);

    try {
      const data = await apiRequest("/api/status");
      updateLastSheetDisplay(data.last_sheet);
      state.adminConfigured = Boolean(data.admin_password_configured);

      if (!state.adminConfigured) {
        setBanner(
          el.adminAuthStatus,
          "系統尚未設定管理員密碼 (ADMIN_PASSWORD)，請在環境變數或 Cloud Run Secret 中設定。",
          "danger"
        );
      }

      if (showFeedback) {
        showToast(`已更新最新進度：第 ${data.last_sheet} 頁`);
      }
    } catch (err) {
      updateLastSheetDisplay("--");
      setBanner(el.globalErrorBanner, err.message, "danger");
    } finally {
      el.refreshStatusBtn.classList.remove("spinning");
    }
  }

  // =========================================================================
  // Upload & Incremental Sync
  // =========================================================================
  function resetUploadState() {
    state.previewData = null;
    el.fileInput.value = "";
    hideNode(el.selectedFileBar);
    hideNode(el.parseLoading);
    hideNode(el.uploadMessage);
    hideNode(el.previewPanel);
    el.previewTableBody.textContent = "";
  }

  function renderPreview(data) {
    state.previewData = data;
    updateLastSheetDisplay(data.last_sheet);

    if (!data.preview || data.preview.length === 0) {
      hideNode(el.previewPanel);
      setBanner(
        el.uploadMessage,
        "檔案解析完畢，目前沒有需要新增的分頁資料（皆已同步過或無有效退火編號）。",
        "success"
      );
      return;
    }

    hideNode(el.uploadMessage);
    el.statNewSheets.textContent = String(data.new_sheet_count);
    el.statTotalUpdates.textContent = String(data.total_updates);
    el.statTargetSheet.textContent = String(data.max_sheet_processed);

    el.previewTableBody.textContent = "";
    const fragment = document.createDocumentFragment();

    for (const row of data.preview) {
      const tr = document.createElement("tr");

      const tdSheet = document.createElement("td");
      tdSheet.className = "mono";
      tdSheet.style.fontWeight = "600";
      tdSheet.textContent = String(row.sheet);
      tr.appendChild(tdSheet);

      const tdCount = document.createElement("td");
      tdCount.className = "mono";
      tdCount.textContent = `${row.count} 筆`;
      tr.appendChild(tdCount);

      const tdIds = document.createElement("td");
      const chipsWrap = document.createElement("div");
      chipsWrap.className = "id-chips";

      for (const rid of row.sample_ids) {
        const chip = document.createElement("span");
        chip.className = "chip mono";
        chip.textContent = rid;
        chipsWrap.appendChild(chip);
      }

      if (row.has_more) {
        const more = document.createElement("span");
        more.className = "chip chip-more mono";
        more.textContent = `+${row.count - row.sample_ids.length}`;
        chipsWrap.appendChild(more);
      }

      tdIds.appendChild(chipsWrap);
      tr.appendChild(tdIds);
      fragment.appendChild(tr);
    }

    el.previewTableBody.appendChild(fragment);
    el.syncWarningText.textContent = `確認無誤後，將會把這 ${data.total_updates} 筆更新寫入 Firebase，並把最新進度更新至第 ${data.max_sheet_processed} 頁。`;
    el.previewPanel.classList.remove("hidden");
  }

  async function handleFileSelected(file) {
    if (!file) return;

    const lowerName = file.name.toLowerCase();
    if (!lowerName.endsWith(".xlsx") && !lowerName.endsWith(".xlsm")) {
      setBanner(el.uploadMessage, "僅支援 .xlsx 或 .xlsm 格式的 Excel 檔案。", "danger");
      return;
    }

    el.selectedFileName.textContent = file.name;
    el.selectedFileSize.textContent = formatFileSize(file.size);
    el.selectedFileBar.classList.remove("hidden");

    hideNode(el.uploadMessage);
    hideNode(el.previewPanel);
    el.parseLoading.classList.remove("hidden");

    const formData = new FormData();
    formData.append("file", file);

    try {
      const data = await apiRequest("/api/preview", {
        method: "POST",
        body: formData,
      });
      renderPreview(data);
    } catch (err) {
      state.previewData = null;
      setBanner(el.uploadMessage, err.message, "danger");
    } finally {
      hideNode(el.parseLoading);
    }
  }

  async function executeSync() {
    if (!state.previewData || state.isSyncing) return;

    state.isSyncing = true;
    const originalBtnHTML = el.confirmSyncBtn.innerHTML;
    el.confirmSyncBtn.disabled = true;
    el.cancelPreviewBtn.disabled = true;
    el.confirmSyncBtn.innerHTML = '<span class="spinner" aria-hidden="true"></span> 寫入 Firebase 中...';

    try {
      const result = await apiRequest("/api/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pending_writes: state.previewData.pending_writes,
          max_sheet_processed: state.previewData.max_sheet_processed,
        }),
      });

      updateLastSheetDisplay(result.last_sheet);
      resetUploadState();
      setBanner(el.uploadMessage, result.message, "success");
      showToast(`同步完成！最新進度：第 ${result.last_sheet} 頁`, "success");
    } catch (err) {
      setBanner(el.uploadMessage, err.message, "danger");
      showToast(err.message, "error");
    } finally {
      state.isSyncing = false;
      el.confirmSyncBtn.disabled = false;
      el.cancelPreviewBtn.disabled = false;
      el.confirmSyncBtn.innerHTML = originalBtnHTML;
    }
  }

  // =========================================================================
  // Reverse Lookup Search
  // =========================================================================
  async function handleSearch(event) {
    event.preventDefault();
    const rawQuery = el.searchIdInput.value.trim();
    if (!rawQuery) {
      hideNode(el.searchResult);
      return;
    }

    hideNode(el.searchResult);
    el.searchLoading.classList.remove("hidden");
    el.searchSubmitBtn.disabled = true;

    try {
      const data = await apiRequest(`/api/search?id=${encodeURIComponent(rawQuery)}`);
      el.searchResult.textContent = "";

      if (data.found) {
        const box = document.createElement("div");
        box.className = "banner banner-success";
        box.style.marginTop = "0";
        box.style.flexDirection = "column";
        box.style.gap = "8px";

        const title = document.createElement("div");
        title.append("找到了！編號 ");
        const strongId = document.createElement("strong");
        strongId.className = "mono";
        strongId.textContent = data.id;
        title.append(strongId, ` 共出現於 ${data.sheets.length} 個分頁：`);
        box.appendChild(title);

        const chipsRow = document.createElement("div");
        chipsRow.className = "result-sheets";
        for (const sheetNum of data.sheets) {
          const chip = document.createElement("span");
          chip.className = "chip chip-sheet mono";
          chip.textContent = `第 ${sheetNum} 頁`;
          chipsRow.appendChild(chip);
        }
        box.appendChild(chipsRow);
        el.searchResult.appendChild(box);
      } else {
        const box = document.createElement("div");
        box.className = "banner banner-warning";
        box.style.marginTop = "0";
        box.append("在 Firebase 中找不到編號 ");
        const strongId = document.createElement("strong");
        strongId.className = "mono";
        strongId.textContent = data.id;
        box.append(strongId, " 的紀錄。");
        el.searchResult.appendChild(box);
      }

      el.searchResult.classList.remove("hidden");
    } catch (err) {
      el.searchResult.textContent = "";
      const box = document.createElement("div");
      box.className = "banner banner-danger";
      box.style.marginTop = "0";
      box.textContent = err.message;
      el.searchResult.appendChild(box);
      el.searchResult.classList.remove("hidden");
    } finally {
      hideNode(el.searchLoading);
      el.searchSubmitBtn.disabled = false;
    }
  }

  // =========================================================================
  // Maintenance: Admin Unlock, Tabs, Validation & Confirmation Modal
  // =========================================================================
  function toggleMaintenance() {
    const expanded = el.maintenanceToggleBtn.getAttribute("aria-expanded") === "true";
    el.maintenanceToggleBtn.setAttribute("aria-expanded", String(!expanded));
    el.maintenanceBody.classList.toggle("hidden", expanded);
  }

  async function handleAdminVerify(event) {
    event.preventDefault();
    const password = el.adminPasswordInput.value;
    if (!password) {
      setBanner(el.adminAuthStatus, "請先輸入管理員密碼。", "warning");
      return;
    }

    el.adminVerifyBtn.disabled = true;
    try {
      const data = await apiRequest("/api/admin/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });

      if (data.valid) {
        state.adminUnlocked = true;
        state.adminPassword = password;
        setBanner(el.adminAuthStatus, "密碼正確，下方刪除功能已解鎖。", "success");
        showToast("管理員功能已解鎖", "success");
      } else {
        state.adminUnlocked = false;
        state.adminPassword = "";
        setBanner(el.adminAuthStatus, "管理員密碼錯誤，請重新輸入。", "danger");
      }
    } catch (err) {
      state.adminUnlocked = false;
      state.adminPassword = "";
      setBanner(el.adminAuthStatus, err.message, "danger");
    } finally {
      el.adminVerifyBtn.disabled = false;
      updateDeleteButtonsState();
    }
  }

  function switchTab(mode) {
    const isRange = mode === "range";
    el.tabRangeBtn.setAttribute("aria-selected", String(isRange));
    el.tabSpecificBtn.setAttribute("aria-selected", String(!isRange));
    el.panelRange.classList.toggle("hidden", !isRange);
    el.panelSpecific.classList.toggle("hidden", isRange);
    hideNode(el.deleteValidationError);
  }

  function openDeleteModal(badSheets, targetLastSheet) {
    state.pendingDelete = { badSheets, targetLastSheet };

    if (targetLastSheet !== null) {
      const minSheet = Math.min(...badSheets);
      const maxSheet = Math.max(...badSheets);
      el.modalTargetSummary.textContent = `即將從所有紀錄中移除分頁區間：${minSheet} 到 ${maxSheet}（共 ${badSheets.length} 頁）`;
      el.modalProgressSummary.textContent = `系統進度 (last_sheet) 將自動退回至：${targetLastSheet}`;
    } else {
      el.modalTargetSummary.textContent = `即將從所有紀錄中移除特定分頁：${badSheets.join(", ")}`;
      el.modalProgressSummary.textContent = "系統進度 (last_sheet) 將保持不變。";
    }

    el.modalBackdrop.classList.remove("hidden");
    el.modalConfirmDeleteBtn.focus();
  }

  function closeDeleteModal() {
    if (state.isDeleting) return;
    state.pendingDelete = null;
    el.modalBackdrop.classList.add("hidden");
  }

  function prepareRangeDelete() {
    hideNode(el.deleteValidationError);
    const raw = el.rollbackRangeInput.value.trim();
    const parts = raw.split("-");
    if (parts.length !== 2) {
      setBanner(
        el.deleteValidationError,
        "格式錯誤：請確保輸入格式為「數字-數字」，例如 2100-2116。",
        "danger"
      );
      return;
    }

    const n1 = Number.parseInt(parts[0].trim(), 10);
    const n2 = Number.parseInt(parts[1].trim(), 10);
    if (!Number.isInteger(n1) || !Number.isInteger(n2) || String(n1) !== parts[0].trim() || String(n2) !== parts[1].trim()) {
      setBanner(
        el.deleteValidationError,
        "格式錯誤：起始與結束分頁皆須為正整數，例如 2100-2116。",
        "danger"
      );
      return;
    }

    const startSheet = Math.min(n1, n2);
    const endSheet = Math.max(n1, n2);
    if (startSheet < 0) {
      setBanner(el.deleteValidationError, "分頁號碼不可為負數。", "danger");
      return;
    }

    const badSheets = [];
    for (let s = startSheet; s <= endSheet; s += 1) {
      badSheets.push(s);
    }
    const targetLastSheet = Math.max(0, startSheet - 1);
    openDeleteModal(badSheets, targetLastSheet);
  }

  function prepareSpecificDelete() {
    hideNode(el.deleteValidationError);
    const raw = el.specificSheetsInput.value.trim();
    const tokens = raw
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);

    if (tokens.length === 0) {
      setBanner(el.deleteValidationError, "請輸入有效的分頁號碼。", "danger");
      return;
    }

    const badSheetsSet = new Set();
    for (const token of tokens) {
      if (!/^\d+$/.test(token)) {
        setBanner(
          el.deleteValidationError,
          "格式錯誤：請確保輸入的都是正整數，並使用半形逗號分隔。",
          "danger"
        );
        return;
      }
      badSheetsSet.add(Number.parseInt(token, 10));
    }

    const badSheets = Array.from(badSheetsSet).sort((a, b) => a - b);
    openDeleteModal(badSheets, null);
  }

  async function executeDelete() {
    if (!state.pendingDelete || !state.adminUnlocked || state.isDeleting) return;

    state.isDeleting = true;
    const originalText = el.modalConfirmDeleteBtn.textContent;
    el.modalConfirmDeleteBtn.disabled = true;
    el.modalCancelBtn.disabled = true;
    el.modalConfirmDeleteBtn.innerHTML =
      '<span class="spinner" aria-hidden="true"></span> 精準掃描與刪除中...';

    try {
      const result = await apiRequest("/api/admin/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          password: state.adminPassword,
          bad_sheets: state.pendingDelete.badSheets,
          target_last_sheet: state.pendingDelete.targetLastSheet,
        }),
      });

      updateLastSheetDisplay(result.last_sheet);
      el.rollbackRangeInput.value = "";
      el.specificSheetsInput.value = "";
      updateDeleteButtonsState();

      setBanner(el.deleteResultBanner, result.message, "success");
      showToast("分頁資料刪除完成", "success");

      state.isDeleting = false;
      closeDeleteModal();
    } catch (err) {
      setBanner(el.deleteValidationError, err.message, "danger");
      showToast(err.message, "error");
      state.isDeleting = false;
      closeDeleteModal();
    } finally {
      state.isDeleting = false;
      el.modalConfirmDeleteBtn.disabled = false;
      el.modalCancelBtn.disabled = false;
      el.modalConfirmDeleteBtn.textContent = originalText;
    }
  }

  // =========================================================================
  // Event Listeners
  // =========================================================================
  el.refreshStatusBtn.addEventListener("click", () => loadStatus(true));

  // Upload events
  el.fileInput.addEventListener("change", (event) => {
    const file = event.target.files && event.target.files[0];
    if (file) handleFileSelected(file);
  });

  ["dragenter", "dragover"].forEach((evtName) => {
    el.dropzone.addEventListener(evtName, (event) => {
      event.preventDefault();
      el.dropzone.classList.add("drag-over");
    });
  });

  ["dragleave", "drop"].forEach((evtName) => {
    el.dropzone.addEventListener(evtName, (event) => {
      event.preventDefault();
      el.dropzone.classList.remove("drag-over");
    });
  });

  el.dropzone.addEventListener("drop", (event) => {
    const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
    if (file) handleFileSelected(file);
  });

  el.clearFileBtn.addEventListener("click", resetUploadState);
  el.cancelPreviewBtn.addEventListener("click", resetUploadState);
  el.confirmSyncBtn.addEventListener("click", executeSync);

  // Search events
  el.searchForm.addEventListener("submit", handleSearch);

  // Maintenance events
  el.maintenanceToggleBtn.addEventListener("click", toggleMaintenance);
  el.adminAuthForm.addEventListener("submit", handleAdminVerify);

  el.adminPasswordInput.addEventListener("input", () => {
    if (state.adminUnlocked && el.adminPasswordInput.value !== state.adminPassword) {
      state.adminUnlocked = false;
      state.adminPassword = "";
      hideNode(el.adminAuthStatus);
      updateDeleteButtonsState();
    }
  });

  el.tabRangeBtn.addEventListener("click", () => switchTab("range"));
  el.tabSpecificBtn.addEventListener("click", () => switchTab("specific"));

  el.rollbackRangeInput.addEventListener("input", updateDeleteButtonsState);
  el.specificSheetsInput.addEventListener("input", updateDeleteButtonsState);

  el.rangeDeleteBtn.addEventListener("click", prepareRangeDelete);
  el.specificDeleteBtn.addEventListener("click", prepareSpecificDelete);

  // Modal events
  el.modalCancelBtn.addEventListener("click", closeDeleteModal);
  el.modalConfirmDeleteBtn.addEventListener("click", executeDelete);
  el.modalBackdrop.addEventListener("click", (event) => {
    if (event.target === el.modalBackdrop) {
      closeDeleteModal();
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !el.modalBackdrop.classList.contains("hidden")) {
      closeDeleteModal();
    }
  });

  // Initial boot
  initTheme();
  loadStatus(false);
})();
