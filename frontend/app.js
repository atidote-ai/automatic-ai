/**
 * 送货单智能对账工作台 - 核心前端交互与审核状态机
 * 所有金额核账与汇总严格使用后端返回的精确十进制字符串，前端不做浮点数金额累加。
 */

const STATUS_LIGHT_META = {
  GREEN: { text: "🟢 绿灯", cls: "status-GREEN" },
  YELLOW: { text: "🟡 黄灯", cls: "status-YELLOW" },
  RED: { text: "🔴 红灯", cls: "status-RED" },
};

const AUDIT_LIST_META = {
  PENDING: { text: "待人工审核", cls: "audit-tag-PENDING" },
  CONFIRMED: { text: "✅ 已人工通过", cls: "audit-tag-CONFIRMED" },
  AUTO_PASSED: { text: "✅ 自动核验通过", cls: "audit-tag-AUTO_PASSED" },
};

const AUDIT_STAMP_META = {
  PENDING: { text: "⏳ 待人工审核", cls: "audit-stamp-PENDING" },
  CONFIRMED: { text: "✅ 已审核入账", cls: "audit-stamp-CONFIRMED" },
  AUTO_PASSED: { text: "✅ 系统自动通过", cls: "audit-stamp-AUTO_PASSED" },
};

const state = {
  filters: {
    date_field: "uploaded_at",
    start_date: "",
    end_date: "",
    status: "",
    keyword: "",
    preset: "all",
  },
  workflowTab: "all", // "all" | "pending" | "passed"
  allFilteredDocs: [], // 后端当前筛选结果全集
  visibleDocs: [], // 当前工作流 Tab 下的可见列表
  currentDoc: null,
  liveReport: null,
  liveIsDuplicate: false,
  isDirty: false,
  isUploading: false,
  revalidateTimer: null,
  revalidateSeq: 0,
  keywordTimer: null,
  dragCounter: 0,
};

const viewer = {
  scale: 1,
  tx: 0,
  ty: 0,
  rotation: 0,
  dragging: false,
  pointerId: null,
  startX: 0,
  startY: 0,
};

/* =========================================================================
   1. 纯字符串金额格式化与精确整数分比对（零浮点数误差）
   ========================================================================= */

function formatMoneyDisplay(decStr) {
  if (decStr === null || decStr === undefined || String(decStr).trim() === "") {
    return "-";
  }
  let raw = String(decStr).trim();
  let sign = "";
  if (raw.startsWith("-")) {
    sign = "-";
    raw = raw.slice(1);
  }
  const parts = raw.split(".");
  const intPart = (parts[0] || "0").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  let fracPart = parts[1] || "";
  if (fracPart.length === 0) {
    fracPart = "00";
  } else if (fracPart.length === 1) {
    fracPart = `${fracPart}0`;
  }
  return `${sign}${intPart}.${fracPart}`;
}

/**
 * 将十进制数字字符串转为万分之一元 BigInt，用于纯确定性比大小/求差（不经过 JS Number 浮点）
 */
function parseScaledBigInt(decStr) {
  if (decStr === null || decStr === undefined) return null;
  const cleaned = String(decStr).trim().replace(/,/g, "");
  const m = cleaned.match(/^(-?)(\d+)(?:\.(\d+))?$/);
  if (!m) return null;
  const sign = m[1] === "-" ? -1n : 1n;
  const intPart = BigInt(m[2]);
  const fracPadded = (m[3] || "").padEnd(4, "0").slice(0, 4);
  return sign * (intPart * 10000n + BigInt(fracPadded));
}

function formatScaledDiff(diffBigInt) {
  const absVal = diffBigInt < 0n ? -diffBigInt : diffBigInt;
  const intPart = absVal / 10000n;
  const rem = String(absVal % 10000n).padStart(4, "0").replace(/0+$/, "");
  const frac = rem.length <= 2 ? rem.padEnd(2, "0") : rem;
  return formatMoneyDisplay(`${intPart}.${frac}`);
}

function toEditableNumberStr(val, fallbackRaw = null) {
  if (val !== null && val !== undefined && String(val).trim() !== "") {
    return String(val).trim();
  }
  if (fallbackRaw !== null && fallbackRaw !== undefined && String(fallbackRaw).trim() !== "") {
    return String(fallbackRaw).trim();
  }
  return "";
}

function formatCompactTime(ts) {
  if (!ts) return "-";
  return String(ts).length >= 16 ? String(ts).slice(0, 16) : String(ts);
}

function formatLocalDate(dateObj) {
  const y = dateObj.getFullYear();
  const m = String(dateObj.getMonth() + 1).padStart(2, "0");
  const d = String(dateObj.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function computeDatePresetRange(preset) {
  const now = new Date();
  const todayStr = formatLocalDate(now);
  if (preset === "all") return { start: "", end: "" };
  if (preset === "today") return { start: todayStr, end: todayStr };
  if (preset === "last7") {
    return {
      start: formatLocalDate(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6)),
      end: todayStr,
    };
  }
  if (preset === "last30") {
    return {
      start: formatLocalDate(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 29)),
      end: todayStr,
    };
  }
  if (preset === "month") {
    return {
      start: formatLocalDate(new Date(now.getFullYear(), now.getMonth(), 1)),
      end: formatLocalDate(new Date(now.getFullYear(), now.getMonth() + 1, 0)),
    };
  }
  return { start: "", end: "" };
}

function buildFilterQueryParams(extra = {}) {
  const params = new URLSearchParams();
  params.set("date_field", state.filters.date_field);
  if (state.filters.start_date) params.set("start_date", state.filters.start_date);
  if (state.filters.end_date) params.set("end_date", state.filters.end_date);
  if (state.filters.status) params.set("status", state.filters.status);
  if (state.filters.keyword.trim()) params.set("keyword", state.filters.keyword.trim());

  for (const [k, v] of Object.entries(extra)) {
    if (v !== undefined && v !== null && v !== "") {
      params.set(k, String(v));
    }
  }
  return params;
}

async function apiRequest(url, options = {}) {
  const resp = await fetch(url, options);
  if (!resp.ok) {
    let errMsg = `请求失败（HTTP ${resp.status}）`;
    try {
      const errBody = await resp.json();
      if (errBody && errBody.message) errMsg = errBody.message;
    } catch {
      // ignore
    }
    throw new Error(errMsg);
  }
  return resp.json();
}

function showToast(message, type = "info") {
  const container = document.getElementById("toastContainer");
  const el = document.createElement("div");
  el.className = `toast ${type === "error" ? "toast-error" : type === "success" ? "toast-success" : ""}`;
  el.textContent = message;
  container.appendChild(el);
  window.setTimeout(() => el.remove(), 3200);
}

function askConfirm({ title = "请确认操作", message = "", okText = "确定" }) {
  return new Promise((resolve) => {
    const modal = document.getElementById("confirmModal");
    document.getElementById("confirmModalTitle").textContent = title;
    document.getElementById("confirmModalMessage").textContent = message;
    const okBtn = document.getElementById("confirmModalOkBtn");
    const cancelBtn = document.getElementById("confirmModalCancelBtn");
    okBtn.textContent = okText;
    modal.hidden = false;

    const cleanup = (res) => {
      modal.hidden = true;
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      resolve(res);
    };
    const onOk = () => cleanup(true);
    const onCancel = () => cleanup(false);

    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
  });
}

/* =========================================================================
   2. 告警文案结构化拆解（用于列表直出摘要、复核页强对比卡片与格下短提示）
   ========================================================================= */

function parseIssueMetrics(issue) {
  const msg = issue.message || "";
  if (issue.code === "ROW_MATH_MISMATCH") {
    const m = msg.match(
      /数量\s*([0-9.]+)\s*×\s*单价\s*([0-9.]+)\s*=\s*([0-9.]+).*?单据小计\s*([0-9.]+).*?差额\s*([0-9.]+)/
    );
    if (m) {
      const expBig = parseScaledBigInt(m[3]);
      const actBig = parseScaledBigInt(m[4]);
      const dir = expBig !== null && actBig !== null && actBig > expBig ? "多算" : "少算";
      return {
        kind: "row_math",
        qty: m[1],
        price: m[2],
        expected: m[3],
        actual: m[4],
        diff: m[5],
        dir,
      };
    }
  } else if (issue.code === "TOTAL_SUM_MISMATCH") {
    const m = msg.match(/各行小计加总为\s*([0-9.]+).*?单据小写合计\s*([0-9.]+).*?差额\s*([0-9.]+)/);
    if (m) {
      return { kind: "total_sum", computed: m[1], actual: m[2], diff: m[3] };
    }
  } else if (issue.code === "WORDS_FIGURES_MISMATCH") {
    const m = msg.match(/折算为\s*([0-9.]+).*?小写合计\s*([0-9.]+).*?差额\s*([0-9.]+)/);
    if (m) {
      return { kind: "words_diff", wordsVal: m[1], figuresVal: m[2], diff: m[3] };
    }
  }
  return null;
}

/**
 * 构造列表行内一眼可见的错误/风险摘要（无需点进详情即可知晓具体问题）
 */
function buildListIssueDigest(doc) {
  const issues = doc.issues || [];
  if (issues.length === 0) return null;

  const reds = issues.filter((i) => i.level === "RED");
  if (reds.length > 0) {
    const parts = [];
    for (const iss of reds) {
      const parsed = parseIssueMetrics(iss);
      if (parsed && parsed.kind === "row_math") {
        parts.push(`第 ${iss.row_index} 行小计${parsed.dir} ${formatMoneyDisplay(parsed.diff)}`);
      } else if (parsed && parsed.kind === "total_sum") {
        parts.push(`合计差 ${formatMoneyDisplay(parsed.diff)}`);
      } else if (parsed && parsed.kind === "words_diff") {
        parts.push(`大小写差 ${formatMoneyDisplay(parsed.diff)}`);
      } else if (iss.code === "WORDS_FIGURES_MISMATCH") {
        parts.push("大写金额异常");
      } else if (iss.code === "MISSING_REQUIRED_VALUE") {
        parts.push(`${iss.location_label}缺失`);
      } else {
        parts.push(iss.title);
      }
    }
    return { level: "RED", text: `❌ ${parts.join(" · ")}` };
  }

  // 黄灯风控汇总
  let altCount = 0;
  let stampCount = 0;
  let blurCount = 0;
  let hasDup = false;
  const missingHeaders = [];

  for (const iss of issues) {
    if (iss.code === "VISUAL_ALTERATION") altCount += 1;
    else if (iss.code === "VISUAL_STAMP_OCCLUSION") stampCount += 1;
    else if (iss.code === "VISUAL_BLUR") blurCount += 1;
    else if (iss.code === "DUPLICATE_DOCUMENT") hasDup = true;
    else if (iss.code === "MISSING_HEADER_FIELD") {
      missingHeaders.push(iss.location_label.replace("抬头 · ", "") + "缺失");
    }
  }

  const yParts = [];
  if (hasDup) {
    yParts.push(doc.duplicate_of_id ? `疑似与 #${doc.duplicate_of_id} 重单` : "疑似重单");
  }
  if (altCount > 0) yParts.push(`${altCount} 处手写涂改`);
  if (stampCount > 0) yParts.push(`${stampCount} 处红章遮挡`);
  if (blurCount > 0) yParts.push(`${blurCount} 处字迹模糊`);
  for (const mh of missingHeaders) yParts.push(mh);

  if (yParts.length === 0) return null;
  return { level: "YELLOW", text: `⚠️ ${yParts.join(" · ")}` };
}

/**
 * 为异常输入框正下方生成精简短提示
 */
function buildCellShortHint(issue) {
  const parsed = parseIssueMetrics(issue);
  if (parsed && parsed.kind === "row_math") {
    return `⚠ 应为 ${formatMoneyDisplay(parsed.expected)}（${parsed.dir} ${formatMoneyDisplay(parsed.diff)}）`;
  }
  if (parsed && parsed.kind === "total_sum") {
    return `⚠ 明细加总为 ${formatMoneyDisplay(parsed.computed)}（差 ${formatMoneyDisplay(parsed.diff)}）`;
  }
  if (parsed && parsed.kind === "words_diff") {
    return `⚠ 大写折算 ${formatMoneyDisplay(parsed.wordsVal)}，与小写差 ${formatMoneyDisplay(parsed.diff)}`;
  }
  switch (issue.code) {
    case "WORDS_FIGURES_MISMATCH":
      return "⚠ 大写金额无法解析，请核对";
    case "MISSING_REQUIRED_VALUE":
      return "⚠ 关键数值缺失或无效";
    case "VISUAL_ALTERATION":
      return "⚠ 存在手写划改，请核对原图";
    case "VISUAL_STAMP_OCCLUSION":
      return "⚠ 存在红章遮挡，请核对原图";
    case "VISUAL_BLUR":
      return "⚠ 字迹模糊，请核对原图";
    case "MISSING_HEADER_FIELD":
      return "⚠ 抬头缺失，请核实补录";
    case "DUPLICATE_DOCUMENT":
      return "⚠ 与历史单据重复，请核实";
    default:
      return `⚠ ${issue.title}`;
  }
}

/* =========================================================================
   3. 列表页：指标卡、工作流分组 Tab、主表渲染、上传与导出
   ========================================================================= */

async function loadDocuments() {
  try {
    const qs = buildFilterQueryParams().toString();
    const data = await apiRequest(`/api/documents?${qs}`);
    state.allFilteredDocs = data.items || [];
    renderKpiCards(data.summary);
    applyWorkflowTabAndRender();
    updateWorkbenchNavState();
    updateFooterActionState();
  } catch (err) {
    showToast(err.message || "加载单据列表失败", "error");
  }
}

function renderKpiCards(summary) {
  if (!summary) return;
  const pendingCount = summary.pending_count ?? 0;
  document.getElementById("sumTotalCount").textContent = String(summary.total_count ?? 0);
  document.getElementById("sumGreenCount").textContent = String(summary.green_count ?? 0);
  document.getElementById("sumYellowCount").textContent = String(summary.yellow_count ?? 0);
  document.getElementById("sumRedCount").textContent = String(summary.red_count ?? 0);
  document.getElementById("sumPendingCount").textContent = String(pendingCount);
  document
    .getElementById("kpiPendingCard")
    .classList.toggle("has-pending", pendingCount > 0);

  document.getElementById("sumConfirmedAmount").textContent = formatMoneyDisplay(
    summary.confirmed_total_amount ?? "0.00"
  );
  document.getElementById("sumAllAmount").textContent = formatMoneyDisplay(
    summary.all_total_amount ?? "0.00"
  );
}

function applyWorkflowTabAndRender() {
  const allDocs = state.allFilteredDocs;
  const pendingDocs = allDocs.filter((d) => d.confirm_status === "PENDING");
  const passedDocs = allDocs.filter(
    (d) => d.confirm_status === "CONFIRMED" || d.confirm_status === "AUTO_PASSED"
  );

  document.getElementById("tabCountAll").textContent = String(allDocs.length);
  const pendingBadge = document.getElementById("tabCountPending");
  pendingBadge.textContent = String(pendingDocs.length);
  pendingBadge.classList.toggle("has-items", pendingDocs.length > 0);
  document.getElementById("tabCountPassed").textContent = String(passedDocs.length);

  if (state.workflowTab === "pending") {
    state.visibleDocs = pendingDocs;
  } else if (state.workflowTab === "passed") {
    state.visibleDocs = passedDocs;
  } else {
    state.visibleDocs = allDocs;
  }

  renderDocumentsTable(state.visibleDocs);
}

function renderDocumentsTable(items) {
  const tbody = document.getElementById("documentsTbody");
  const tableEl = document.getElementById("documentsTable");
  const emptyEl = document.getElementById("emptyState");
  const emptyTitle = document.getElementById("emptyStateTitle");
  const emptyDesc = document.getElementById("emptyStateDesc");

  tbody.innerHTML = "";

  if (!items || items.length === 0) {
    tableEl.hidden = true;
    emptyEl.hidden = false;
    if (state.allFilteredDocs.length > 0 && state.workflowTab === "pending") {
      emptyTitle.textContent = "🎉 当前没有待人工审核的单据";
      emptyDesc.textContent = "所有单据均已完成审核入账，可切换至「全部单据」或导出对账报表。";
    } else if (
      state.filters.start_date ||
      state.filters.end_date ||
      state.filters.status ||
      state.filters.keyword.trim() ||
      state.workflowTab !== "all"
    ) {
      emptyTitle.textContent = "当前分组或筛选条件下暂无单据";
      emptyDesc.textContent = "可尝试切换上方分组标签，或点击「重置筛选」查看全部记录。";
    } else {
      emptyTitle.textContent = "尚未上传任何送货单";
      emptyDesc.textContent =
        "点击右上角「+ 上传送货单」或将图片直接拖入窗口，系统将自动提取明细并完成核账。";
    }
    return;
  }

  tableEl.hidden = false;
  emptyEl.hidden = true;

  for (const doc of items) {
    const tr = document.createElement("tr");
    tr.className = `row-bar-${doc.status}`;

    // 1. 核账状态灯
    const tdLight = document.createElement("td");
    const lightMeta = STATUS_LIGHT_META[doc.status] || { text: doc.status, cls: "" };
    const lightPill = document.createElement("span");
    lightPill.className = `status-pill ${lightMeta.cls}`;
    lightPill.textContent = lightMeta.text;
    tdLight.appendChild(lightPill);
    tr.appendChild(tdLight);

    // 2. 审核状态（三态鲜明区分）
    const tdAudit = document.createElement("td");
    const auditWrap = document.createElement("div");
    auditWrap.style.display = "flex";
    auditWrap.style.alignItems = "center";
    auditWrap.style.gap = "5px";
    auditWrap.style.flexWrap = "wrap";

    const auditMeta = AUDIT_LIST_META[doc.confirm_status] || {
      text: doc.confirm_status,
      cls: "",
    };
    const auditTag = document.createElement("span");
    auditTag.className = `audit-tag ${auditMeta.cls}`;
    auditTag.textContent = auditMeta.text;
    auditWrap.appendChild(auditTag);

    if (doc.is_manually_edited) {
      const editedTag = document.createElement("span");
      editedTag.className = "subtle-badge";
      editedTag.textContent = "已改数";
      auditWrap.appendChild(editedTag);
    }
    tdAudit.appendChild(auditWrap);
    tr.appendChild(tdAudit);

    // 3. 客户与核账摘要（干净无乱码文件名，红黄灯直接在行内亮出具体原因）
    const tdInfo = document.createElement("td");
    const titleDiv = document.createElement("div");
    titleDiv.className = "cell-main-title";
    titleDiv.textContent = doc.customer_name || "（待补录客户名称）";
    tdInfo.appendChild(titleDiv);

    if (doc.supplier_name) {
      const supDiv = document.createElement("div");
      supDiv.className = "cell-supplier-sub";
      supDiv.textContent = `供应商：${doc.supplier_name}`;
      tdInfo.appendChild(supDiv);
    }

    const digest = buildListIssueDigest(doc);
    if (digest) {
      const digestEl = document.createElement("div");
      digestEl.className = `row-issue-digest ${digest.level === "RED" ? "is-red" : "is-yellow"} num-font`;
      digestEl.textContent = digest.text;
      tdInfo.appendChild(digestEl);
    }
    tr.appendChild(tdInfo);

    // 4. 送货单号
    const tdOrder = document.createElement("td");
    tdOrder.className = "num-font";
    tdOrder.style.color = doc.order_no ? "var(--text-body)" : "var(--text-faint)";
    tdOrder.textContent = doc.order_no || "—";
    tr.appendChild(tdOrder);

    // 5. 单据日期
    const tdDocDate = document.createElement("td");
    tdDocDate.className = "num-font";
    tdDocDate.textContent = doc.document_date || "—";
    tr.appendChild(tdDocDate);

    // 6. 上传时间
    const tdUpTime = document.createElement("td");
    tdUpTime.className = "num-font";
    tdUpTime.style.color = "var(--text-muted)";
    tdUpTime.textContent = formatCompactTime(doc.uploaded_at);
    tr.appendChild(tdUpTime);

    // 7. 单据金额
    const tdAmt = document.createElement("td");
    tdAmt.className = "col-num num-font cell-amount-val";
    tdAmt.textContent = formatMoneyDisplay(doc.total_amount_figures);
    tr.appendChild(tdAmt);

    // 8. 操作列（待审核突出为深色主按钮「立即复核」）
    const tdAct = document.createElement("td");
    tdAct.className = "col-actions";

    const openBtn = document.createElement("button");
    openBtn.type = "button";
    const isPending = doc.confirm_status === "PENDING";
    openBtn.className = isPending ? "btn btn-primary btn-xs" : "btn btn-secondary btn-xs";
    openBtn.textContent = isPending ? "立即复核" : "查看详情";
    openBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openWorkbench(doc.id);
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-danger-icon";
    delBtn.textContent = "删除";
    delBtn.style.marginLeft = "6px";
    delBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      handleDeleteDocument(doc);
    });

    tdAct.append(openBtn, delBtn);
    tr.appendChild(tdAct);

    tr.addEventListener("click", () => openWorkbench(doc.id));
    tbody.appendChild(tr);
  }
}

async function handleUploadFiles(fileList) {
  if (!fileList || fileList.length === 0 || state.isUploading) return;

  state.isUploading = true;
  const compactStrip = document.getElementById("compactDropStrip");
  const loadingBar = document.getElementById("uploadLoadingBar");
  const progressTitle = document.getElementById("uploadProgressTitle");
  const uploadBtn = document.getElementById("uploadTriggerBtn");

  compactStrip.hidden = true;
  loadingBar.hidden = false;
  uploadBtn.disabled = true;
  progressTitle.textContent = `正在识别与核账（共 ${fileList.length} 张送货单），请稍候…`;

  const formData = new FormData();
  for (const file of fileList) {
    formData.append("files", file);
  }

  try {
    const batch = await apiRequest("/api/documents/upload", {
      method: "POST",
      body: formData,
    });
    renderUploadBatchBanner(batch);
    await loadDocuments();
    showToast(`上传完成：成功处理 ${batch.success_count} / ${batch.total_count} 张`, "success");
  } catch (err) {
    showToast(err.message || "上传识别失败", "error");
  } finally {
    state.isUploading = false;
    compactStrip.hidden = false;
    loadingBar.hidden = true;
    uploadBtn.disabled = false;
    document.getElementById("fileInput").value = "";
  }
}

function renderUploadBatchBanner(batch) {
  const banner = document.getElementById("uploadResultBanner");
  const summaryEl = document.getElementById("uploadResultSummary");
  const failList = document.getElementById("uploadFailureList");

  let green = 0;
  let yellow = 0;
  let red = 0;
  const failures = [];

  for (const item of batch.results || []) {
    if (item.success && item.document) {
      if (item.document.status === "GREEN") green += 1;
      else if (item.document.status === "YELLOW") yellow += 1;
      else if (item.document.status === "RED") red += 1;
    } else if (!item.success) {
      failures.push(item);
    }
  }

  summaryEl.textContent =
    `本次上传 ${batch.total_count} 张：成功 ${batch.success_count} 张` +
    `（🟢 绿灯 ${green} · 🟡 黄灯 ${yellow} · 🔴 红灯 ${red}）` +
    (batch.failed_count > 0 ? `，失败 ${batch.failed_count} 张` : "");

  failList.innerHTML = "";
  if (failures.length > 0) {
    for (const f of failures) {
      const li = document.createElement("li");
      li.textContent = `${f.original_filename}：${f.message}`;
      failList.appendChild(li);
    }
    failList.hidden = false;
  } else {
    failList.hidden = true;
  }
  banner.hidden = false;
}

async function handleExportExcel() {
  const exportBtn = document.getElementById("exportExcelBtn");
  const onlyConfirmedChecked = document.getElementById("onlyConfirmedCheck").checked;
  exportBtn.disabled = true;

  try {
    const extraParams = {};
    if (onlyConfirmedChecked || state.workflowTab === "passed") {
      extraParams.only_confirmed = "true";
    } else if (state.workflowTab === "pending") {
      extraParams.confirm_status = "PENDING";
    }

    const qs = buildFilterQueryParams(extraParams).toString();
    const resp = await fetch(`/api/documents/export?${qs}`);
    if (!resp.ok) {
      let msg = "导出 Excel 失败";
      try {
        const body = await resp.json();
        if (body && body.message) msg = body.message;
      } catch {
        // ignore
      }
      throw new Error(msg);
    }

    const blob = await resp.blob();
    let filename = "送货单对账报表.xlsx";
    const cd = resp.headers.get("Content-Disposition") || "";
    const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
    if (utf8Match && utf8Match[1]) {
      filename = decodeURIComponent(utf8Match[1]);
    }

    const objectUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objectUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objectUrl);
    showToast(`报表已导出：${filename}`, "success");
  } catch (err) {
    showToast(err.message || "导出 Excel 失败", "error");
  } finally {
    exportBtn.disabled = false;
  }
}

async function handleDeleteDocument(doc) {
  const label = doc.customer_name || doc.order_no || `#${doc.id}`;
  const confirmed = await askConfirm({
    title: "确认删除单据",
    message: `确定要删除单据「${label}」吗？删除后本地原图将一并清理且不可恢复。`,
    okText: "确认删除",
  });
  if (!confirmed) return;

  try {
    await apiRequest(`/api/documents/${doc.id}`, { method: "DELETE" });
    showToast("单据已删除", "success");
    await loadDocuments();
  } catch (err) {
    showToast(err.message || "删除单据失败", "error");
  }
}

/* =========================================================================
   4. 全屏复核工作台：原图缩放器、强对比诊断卡 + 点击定位脉冲、审核状态闭环
   ========================================================================= */

function applyViewerTransform() {
  const img = document.getElementById("previewImage");
  img.style.transform = `translate(${viewer.tx}px, ${viewer.ty}px) scale(${viewer.scale}) rotate(${viewer.rotation}deg)`;
  document.getElementById("zoomPercentText").textContent = `${Math.round(viewer.scale * 100)}%`;
}

function resetViewer() {
  viewer.scale = 1;
  viewer.tx = 0;
  viewer.ty = 0;
  viewer.rotation = 0;
  applyViewerTransform();
}

function zoomViewerBy(factor, clientX = null, clientY = null) {
  const viewport = document.getElementById("imageViewport");
  const prevScale = viewer.scale;
  const nextScale = Math.min(6.0, Math.max(0.25, prevScale * factor));
  if (nextScale === prevScale) return;

  if (clientX !== null && clientY !== null) {
    const rect = viewport.getBoundingClientRect();
    const dx = clientX - (rect.left + rect.width / 2);
    const dy = clientY - (rect.top + rect.height / 2);
    const ratio = nextScale / prevScale;
    viewer.tx = dx - (dx - viewer.tx) * ratio;
    viewer.ty = dy - (dy - viewer.ty) * ratio;
  }

  viewer.scale = nextScale;
  applyViewerTransform();
}

function setupImageViewerEvents() {
  const viewport = document.getElementById("imageViewport");

  viewport.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
      zoomViewerBy(factor, e.clientX, e.clientY);
    },
    { passive: false }
  );

  viewport.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    viewer.dragging = true;
    viewer.pointerId = e.pointerId;
    viewer.startX = e.clientX;
    viewer.startY = e.clientY;
    viewport.classList.add("is-dragging");
    viewport.setPointerCapture(e.pointerId);
  });

  viewport.addEventListener("pointermove", (e) => {
    if (!viewer.dragging || e.pointerId !== viewer.pointerId) return;
    viewer.tx += e.clientX - viewer.startX;
    viewer.ty += e.clientY - viewer.startY;
    viewer.startX = e.clientX;
    viewer.startY = e.clientY;
    applyViewerTransform();
  });

  const endDrag = (e) => {
    if (!viewer.dragging || e.pointerId !== viewer.pointerId) return;
    viewer.dragging = false;
    viewer.pointerId = null;
    viewport.classList.remove("is-dragging");
  };
  viewport.addEventListener("pointerup", endDrag);
  viewport.addEventListener("pointercancel", endDrag);
  viewport.addEventListener("dblclick", resetViewer);

  document.getElementById("zoomInBtn").addEventListener("click", () => zoomViewerBy(1.22));
  document.getElementById("zoomOutBtn").addEventListener("click", () => zoomViewerBy(1 / 1.22));
  document.getElementById("rotateRightBtn").addEventListener("click", () => {
    viewer.rotation = (viewer.rotation + 90) % 360;
    applyViewerTransform();
  });
  document.getElementById("resetViewBtn").addEventListener("click", resetViewer);
}

async function confirmDiscardIfDirty() {
  if (!state.isDirty) return true;
  return askConfirm({
    title: "放弃未保存修改",
    message: "当前单据有尚未保存的修改内容，确定放弃吗？",
    okText: "放弃修改",
  });
}

async function openWorkbench(docId) {
  try {
    const detail = await apiRequest(`/api/documents/${docId}`);
    state.currentDoc = detail;
    state.liveReport = detail.validation_report;
    state.liveIsDuplicate = detail.is_duplicate;
    state.isDirty = false;
    if (state.revalidateTimer) {
      window.clearTimeout(state.revalidateTimer);
      state.revalidateTimer = null;
    }

    document.body.classList.add("workbench-open");
    document.getElementById("listView").hidden = true;
    document.getElementById("workbenchView").hidden = false;
    document.getElementById("wbTelemetryPopover").hidden = true;

    document.getElementById("previewImage").src = detail.image_url;
    resetViewer();

    populateWorkbenchFromDoc(detail);
    updateWorkbenchNavState();
    document.getElementById("wbFormScroll").scrollTop = 0;
  } catch (err) {
    showToast(err.message || "加载单据详情失败", "error");
  }
}

async function closeWorkbench() {
  const ok = await confirmDiscardIfDirty();
  if (!ok) return;
  if (state.revalidateTimer) {
    window.clearTimeout(state.revalidateTimer);
    state.revalidateTimer = null;
  }
  state.currentDoc = null;
  state.isDirty = false;
  document.body.classList.remove("workbench-open");
  document.getElementById("workbenchView").hidden = true;
  document.getElementById("listView").hidden = false;
}

function getNavList() {
  return state.visibleDocs.length > 0 ? state.visibleDocs : state.allFilteredDocs;
}

function updateWorkbenchNavState() {
  if (!state.currentDoc) return;
  const list = getNavList();
  const idx = list.findIndex((d) => d.id === state.currentDoc.id);
  const posEl = document.getElementById("wbPositionText");
  const prevBtn = document.getElementById("prevDocBtn");
  const nextBtn = document.getElementById("nextDocBtn");

  if (idx === -1) {
    posEl.textContent = `1 / 1`;
    prevBtn.disabled = true;
    nextBtn.disabled = true;
  } else {
    posEl.textContent = `${idx + 1} / ${list.length}`;
    prevBtn.disabled = idx <= 0;
    nextBtn.disabled = idx >= list.length - 1;
  }
}

function findNextPendingDoc() {
  if (!state.currentDoc) return null;
  const list = state.allFilteredDocs;
  const currIdx = list.findIndex((d) => d.id === state.currentDoc.id);
  if (currIdx !== -1) {
    for (let i = currIdx + 1; i < list.length; i += 1) {
      if (list[i].confirm_status === "PENDING") return list[i];
    }
  }
  return (
    list.find((d) => d.confirm_status === "PENDING" && d.id !== state.currentDoc.id) || null
  );
}

function populateWorkbenchFromDoc(doc) {
  const fd = doc.final_data;

  // 顶栏标题与低调处理指标
  document.getElementById("wbTitlePrimary").textContent =
    fd.customer_name || fd.supplier_name || `单据 #${doc.id}`;
  document.getElementById("wbTitleSub").textContent = fd.order_no
    ? `单号 ${fd.order_no}`
    : `#${doc.id}`;

  const sec = Number(doc.elapsed_seconds || 0).toFixed(1);
  document.getElementById("wbTelemetryBtn").textContent =
    `${doc.rounds_used}轮 · ${sec}s`;
  document.getElementById("popFilename").textContent = doc.original_filename;
  document.getElementById("popRounds").textContent =
    doc.rounds_used >= 2 ? `${doc.rounds_used} 轮（含线索复查）` : "1 轮";
  document.getElementById("popElapsed").textContent = `${Number(doc.elapsed_seconds || 0).toFixed(2)} 秒`;
  document.getElementById("popTokens").textContent = `${doc.total_tokens} Tokens`;

  updateWorkbenchTopStamps(doc.validation_report.status, doc.confirm_status, doc.is_manually_edited);

  // 填充抬头与明细表单
  document.getElementById("fCustomerName").value = fd.customer_name || "";
  document.getElementById("fSupplierName").value = fd.supplier_name || "";
  document.getElementById("fDocumentDate").value = fd.document_date || fd.raw_document_date || "";
  document.getElementById("fOrderNo").value = fd.order_no || "";

  renderEditableItemsRows(fd.items || []);

  document.getElementById("fTotalWords").value = fd.total_amount_words || "";
  document.getElementById("fTotalFigures").value = toEditableNumberStr(
    fd.total_amount_figures,
    fd.raw_total_amount_figures
  );

  renderDiagnosticsAndHighlights(doc.validation_report);
  renderEditDiffPanel(doc.edit_diff || []);
  updateFooterActionState();
  document.getElementById("revalStateText").textContent = "";
}

function updateWorkbenchTopStamps(lightStatus, confirmStatus, isEdited) {
  const stampEl = document.getElementById("wbAuditStamp");
  const stampMeta = AUDIT_STAMP_META[confirmStatus] || { text: confirmStatus, cls: "" };
  stampEl.className = `audit-stamp ${stampMeta.cls}`;
  stampEl.textContent = stampMeta.text;

  const lightEl = document.getElementById("wbLightPill");
  const lightMeta = STATUS_LIGHT_META[lightStatus] || { text: lightStatus, cls: "" };
  lightEl.className = `status-pill ${lightMeta.cls}`;
  lightEl.textContent = lightMeta.text;

  document.getElementById("wbEditedBadge").hidden = !isEdited;
}

/**
 * 底部操作条严格随「审核状态 + 实时核账灯色 + 是否修改」切换，绝不误导用户
 */
function updateFooterActionState() {
  if (!state.currentDoc) return;
  const confirmStatus = state.currentDoc.confirm_status;
  const liveStatus = (state.liveReport && state.liveReport.status) || state.currentDoc.status;
  const isAlreadyPassed = confirmStatus === "CONFIRMED" || confirmStatus === "AUTO_PASSED";

  const resetBtn = document.getElementById("resetFormBtn");
  const draftBtn = document.getElementById("saveDraftBtn");
  const mainBtn = document.getElementById("confirmLedgerBtn");
  const nextPendingBtn = document.getElementById("nextPendingBtn");

  resetBtn.hidden = !state.isDirty;
  draftBtn.hidden = !(state.isDirty && !isAlreadyPassed);

  mainBtn.classList.remove("is-force-warn", "is-already-passed");

  if (isAlreadyPassed && !state.isDirty) {
    // 已审核或已自动通过，且表单未做新改动 -> 柔和绿色禁用态，明确告知“已审完”
    mainBtn.disabled = true;
    mainBtn.classList.add("is-already-passed");
    mainBtn.textContent = "✅ 已通过入账";
  } else if (liveStatus === "RED") {
    mainBtn.disabled = false;
    mainBtn.classList.add("is-force-warn");
    mainBtn.textContent = isAlreadyPassed ? "强制保存并入账" : "强制确认入账";
  } else if (isAlreadyPassed && state.isDirty) {
    mainBtn.disabled = false;
    mainBtn.textContent = "✓ 保存新修改";
  } else {
    mainBtn.disabled = false;
    mainBtn.textContent = "✓ 确认通过并入账";
  }

  // 当当前单据已通过且未处于编辑态时，若列表中还有其他待审核单据，亮出顺手跳转按钮
  const nextPending = findNextPendingDoc();
  if (isAlreadyPassed && !state.isDirty && nextPending) {
    const remainCount = state.allFilteredDocs.filter(
      (d) => d.confirm_status === "PENDING"
    ).length;
    nextPendingBtn.textContent = `处理下一张待审单 (${remainCount}) →`;
    nextPendingBtn.hidden = false;
  } else {
    nextPendingBtn.hidden = true;
  }
}

function renderEditableItemsRows(items) {
  const tbody = document.getElementById("editItemsTbody");
  tbody.innerHTML = "";
  items.forEach((item, idx) => {
    appendEditableItemRow({
      product_name: item.product_name || "",
      unit: item.unit || "",
      quantity: toEditableNumberStr(item.quantity, item.raw_quantity),
      unit_price: toEditableNumberStr(item.unit_price, item.raw_unit_price),
      amount: toEditableNumberStr(item.amount, item.raw_amount),
      rowNumber: idx + 1,
    });
  });
}

function appendEditableItemRow(rowData = {}) {
  const tbody = document.getElementById("editItemsTbody");
  const tr = document.createElement("tr");
  const rowIndex = rowData.rowNumber || tbody.children.length + 1;
  tr.dataset.rowIndex = String(rowIndex);

  const tdIdx = document.createElement("td");
  tdIdx.className = "row-idx-cell num-font";
  tdIdx.textContent = String(rowIndex);
  tr.appendChild(tdIdx);

  const makeCell = (field, val, isNum = false, placeholder = "") => {
    const td = document.createElement("td");
    const input = document.createElement("input");
    input.type = "text";
    input.className = `input-base ${isNum ? "input-num num-font" : ""}`;
    input.dataset.itemField = field;
    input.value = val ?? "";
    input.placeholder = placeholder;
    input.addEventListener("input", onFormFieldEdited);

    const msgDiv = document.createElement("div");
    msgDiv.className = "cell-inline-msg num-font";
    msgDiv.dataset.cellMsgFor = field;

    td.append(input, msgDiv);
    return td;
  };

  tr.appendChild(makeCell("product_name", rowData.product_name, false, "品名"));
  tr.appendChild(makeCell("unit", rowData.unit, false, "单位"));
  tr.appendChild(makeCell("quantity", rowData.quantity, true, "0"));
  tr.appendChild(makeCell("unit_price", rowData.unit_price, true, "0.00"));
  tr.appendChild(makeCell("amount", rowData.amount, true, "0.00"));

  const tdDel = document.createElement("td");
  tdDel.style.textAlign = "center";
  tdDel.style.paddingTop = "10px";
  const delBtn = document.createElement("button");
  delBtn.type = "button";
  delBtn.className = "btn-danger-icon";
  delBtn.textContent = "×";
  delBtn.setAttribute("aria-label", "删除此行");
  delBtn.addEventListener("click", () => {
    tr.remove();
    renumberItemRows();
    onFormFieldEdited();
  });
  tdDel.appendChild(delBtn);
  tr.appendChild(tdDel);

  tbody.appendChild(tr);
}

function renumberItemRows() {
  document.querySelectorAll("#editItemsTbody tr").forEach((tr, i) => {
    const rowNo = i + 1;
    tr.dataset.rowIndex = String(rowNo);
    const cell = tr.querySelector(".row-idx-cell");
    if (cell) cell.textContent = String(rowNo);
  });
}

function collectFormPayload() {
  const valOrNull = (id) => {
    const v = document.getElementById(id).value.trim();
    return v === "" ? null : v;
  };

  const items = [];
  document.querySelectorAll("#editItemsTbody tr").forEach((tr) => {
    const getCell = (field) => {
      const el = tr.querySelector(`[data-item-field="${field}"]`);
      if (!el) return null;
      const v = el.value.trim();
      return v === "" ? null : v;
    };
    items.push({
      product_name: getCell("product_name"),
      unit: getCell("unit"),
      quantity: getCell("quantity"),
      unit_price: getCell("unit_price"),
      amount: getCell("amount"),
    });
  });

  return {
    supplier_name: valOrNull("fSupplierName"),
    customer_name: valOrNull("fCustomerName"),
    document_date: valOrNull("fDocumentDate"),
    order_no: valOrNull("fOrderNo"),
    items,
    total_amount_words: valOrNull("fTotalWords"),
    total_amount_figures: valOrNull("fTotalFigures"),
  };
}

/**
 * 根据单条 ValidationIssue 解析其对应的表单输入框列表（供精准标红/标黄与点击平滑定位共用）
 */
function resolveIssueTargetInputs(issue) {
  const wb = document.getElementById("workbenchView");
  const targets = [];
  const loc = issue.location_label || "";

  const inferVisualSubfields = (label) => {
    const fields = [];
    if (label.includes("数量")) fields.push("quantity");
    if (label.includes("单价")) fields.push("unit_price");
    if (label.includes("金额") || label.includes("小计")) fields.push("amount");
    if (label.includes("品名")) fields.push("product_name");
    if (label.includes("单位")) fields.push("unit");
    return fields;
  };

  if (issue.row_index !== null && issue.row_index !== undefined) {
    const tr = wb.querySelector(`#editItemsTbody tr[data-row-index="${issue.row_index}"]`);
    if (tr) {
      if (issue.field === "visual_risks") {
        const subfields = inferVisualSubfields(loc);
        const chosen = subfields.length > 0 ? subfields : ["amount"];
        chosen.forEach((sf) => {
          const inp = tr.querySelector(`[data-item-field="${sf}"]`);
          if (inp) targets.push(inp);
        });
      } else {
        const inp = tr.querySelector(`[data-item-field="${issue.field}"]`);
        if (inp) targets.push(inp);
      }
    }
    return targets;
  }

  // 整单/抬头/汇总级别
  if (issue.field === "visual_risks") {
    if (loc.includes("行")) {
      const rowNums = [...loc.matchAll(/\d+/g)].map((m) => Number(m[0]));
      const subfields = inferVisualSubfields(loc);
      const chosen = subfields.length > 0 ? subfields : ["amount"];
      for (const rNo of rowNums) {
        const tr = wb.querySelector(`#editItemsTbody tr[data-row-index="${rNo}"]`);
        if (!tr) continue;
        chosen.forEach((sf) => {
          const inp = tr.querySelector(`[data-item-field="${sf}"]`);
          if (inp) targets.push(inp);
        });
      }
    }
    if (loc.includes("大写")) {
      const el = wb.querySelector('[data-field="total_amount_words"]');
      if (el) targets.push(el);
    }
    if (loc.includes("小写") || loc.includes("合计") || loc.includes("总计")) {
      const el = wb.querySelector('[data-field="total_amount_figures"]');
      if (el) targets.push(el);
    }
  } else {
    const el = wb.querySelector(`[data-field="${issue.field}"]`);
    if (el) targets.push(el);
    // 大小写金额矛盾涉及大写与小写两端，同时高亮单据小写合计框方便联动修改
    if (issue.code === "WORDS_FIGURES_MISMATCH") {
      const figEl = wb.querySelector('[data-field="total_amount_figures"]');
      if (figEl && !targets.includes(figEl)) targets.push(figEl);
    }
  }
  return targets;
}

/**
 * 点击顶部诊断卡片 -> 平滑滚动到对应出错输入框 + 1 秒醒目脉冲 + 聚焦选中文本
 */
function scrollToAndPulseTargets(targets, level) {
  if (!targets || targets.length === 0) return;
  const primary = targets[0];
  primary.scrollIntoView({ behavior: "smooth", block: "center" });

  const pulseCls = level === "RED" ? "pulse-red" : "pulse-yellow";
  targets.forEach((inp) => {
    inp.classList.remove("pulse-red", "pulse-yellow");
    // 强制重绘重新触发动画
    void inp.offsetWidth;
    inp.classList.add(pulseCls);
    window.setTimeout(() => inp.classList.remove(pulseCls), 1050);
  });

  window.setTimeout(() => {
    primary.focus({ preventScroll: true });
    if (typeof primary.select === "function") primary.select();
  }, 220);
}

/**
 * 渲染强对比诊断卡片 + 小写合计内联对照 + 格子强高亮与格下直出短提示（零原生 title 弹窗）
 */
function renderDiagnosticsAndHighlights(report) {
  if (!report) return;
  const container = document.getElementById("diagnosticContainer");
  container.innerHTML = "";

  const reds = report.red_errors || [];
  const yellows = report.yellow_warnings || [];

  if (reds.length === 0 && yellows.length === 0) {
    const okBanner = document.createElement("div");
    const needsApprove =
      state.currentDoc &&
      (state.currentDoc.confirm_status === "PENDING" || state.isDirty);
    okBanner.className = `diag-panel diag-panel-green ${needsApprove ? "is-action-ready" : ""}`;
    okBanner.textContent = needsApprove
      ? "✅ 账目已核平！请点击右下角「✓ 确认通过并入账」完成审核"
      : "✅ 全部账目核对无误，该单据已通过核验并入账";
    container.appendChild(okBanner);
  } else {
    if (reds.length > 0) {
      container.appendChild(buildDiagnosticPanel("RED", `🔴 发现 ${reds.length} 项账目错误（点击卡片可直接定位修改）`, reds));
    }
    if (yellows.length > 0) {
      container.appendChild(buildDiagnosticPanel("YELLOW", `🟡 发现 ${yellows.length} 项风控核对提醒（点击定位对应字段）`, yellows));
    }
  }

  // 更新大写折算提示与「单据小写合计 vs 明细加总」紧凑内联对照
  const wordsHint = document.getElementById("parsedWordsHint");
  wordsHint.textContent =
    report.parsed_words_amount !== null && report.parsed_words_amount !== undefined
      ? `大写折算：${formatMoneyDisplay(report.parsed_words_amount)}`
      : "";

  updateItemsSumInlineCompare(report);
  applyFieldHighlightsAndInlineHints(report);
}

function buildDiagnosticPanel(level, headerText, issues) {
  const panel = document.createElement("div");
  panel.className = `diag-panel ${level === "RED" ? "diag-panel-red" : "diag-panel-yellow"}`;

  const head = document.createElement("div");
  head.className = "diag-panel-header";
  head.textContent = headerText;
  panel.appendChild(head);

  const list = document.createElement("div");
  list.className = "diag-items-list";

  for (const iss of issues) {
    const row = document.createElement("div");
    row.className = "diag-item-row";

    const top = document.createElement("div");
    top.className = "diag-item-top";

    const title = document.createElement("span");
    title.className = "diag-item-title";
    title.textContent = `${iss.location_label} · ${iss.title}`;

    const locate = document.createElement("span");
    locate.className = "diag-locate-link";
    locate.textContent = level === "RED" ? "点击定位修改 →" : "点击定位核对 →";

    top.append(title, locate);
    row.appendChild(top);

    const makeChip = (labelText, boldText, extraText = "") => {
      const span = document.createElement("span");
      span.className = "cmp-chip";
      span.append(document.createTextNode(`${labelText} `));
      const b = document.createElement("b");
      b.textContent = boldText;
      span.appendChild(b);
      if (extraText) span.append(document.createTextNode(` ${extraText}`));
      return span;
    };
    const makeDiffBadge = (badgeText) => {
      const span = document.createElement("span");
      span.className = "cmp-diff-badge";
      span.textContent = badgeText;
      return span;
    };

    const parsed = parseIssueMetrics(iss);
    if (parsed && parsed.kind === "row_math") {
      const cmp = document.createElement("div");
      cmp.className = "diag-compare-line num-font";
      cmp.append(
        makeChip("单据实写", formatMoneyDisplay(parsed.actual)),
        makeChip("系统计算", formatMoneyDisplay(parsed.expected), `(${parsed.qty} × ${parsed.price})`),
        makeDiffBadge(`${parsed.dir} ${formatMoneyDisplay(parsed.diff)}`)
      );
      row.appendChild(cmp);
    } else if (parsed && parsed.kind === "total_sum") {
      const cmp = document.createElement("div");
      cmp.className = "diag-compare-line num-font";
      cmp.append(
        makeChip("单据小写合计", formatMoneyDisplay(parsed.actual)),
        makeChip("各行明细加总", formatMoneyDisplay(parsed.computed)),
        makeDiffBadge(`差额 ${formatMoneyDisplay(parsed.diff)}`)
      );
      row.appendChild(cmp);
    } else if (parsed && parsed.kind === "words_diff") {
      const cmp = document.createElement("div");
      cmp.className = "diag-compare-line num-font";
      cmp.append(
        makeChip("大写折算", formatMoneyDisplay(parsed.wordsVal)),
        makeChip("小写合计", formatMoneyDisplay(parsed.figuresVal)),
        makeDiffBadge(`差额 ${formatMoneyDisplay(parsed.diff)}`)
      );
      row.appendChild(cmp);
    } else {
      const desc = document.createElement("div");
      desc.className = "diag-plain-desc";
      desc.textContent = iss.message;
      row.appendChild(desc);
    }

    row.addEventListener("click", () => {
      const targets = resolveIssueTargetInputs(iss);
      scrollToAndPulseTargets(targets, level);
    });

    list.appendChild(row);
  }

  panel.appendChild(list);
  return panel;
}

function updateItemsSumInlineCompare(report) {
  const el = document.getElementById("itemsSumCompareLine");
  const computed = report.computed_items_total;
  if (computed === null || computed === undefined) {
    el.textContent = "";
    el.className = "items-sum-compare num-font";
    return;
  }

  const figInputVal = document.getElementById("fTotalFigures").value.trim();
  const compBig = parseScaledBigInt(computed);
  const figBig = parseScaledBigInt(figInputVal);

  if (compBig !== null && figBig !== null) {
    const diff = compBig >= figBig ? compBig - figBig : figBig - compBig;
    if (diff <= 100n) {
      el.className = "items-sum-compare is-ok num-font";
      el.textContent = `明细加总：${formatMoneyDisplay(computed)} ✓ 一致`;
      return;
    }
    el.className = "items-sum-compare is-bad num-font";
    el.textContent = `明细加总：${formatMoneyDisplay(computed)} ✗ 差额 ${formatScaledDiff(diff)}`;
    return;
  }

  el.className = "items-sum-compare num-font";
  el.textContent = `明细加总：${formatMoneyDisplay(computed)}`;
}

function applyFieldHighlightsAndInlineHints(report) {
  const wb = document.getElementById("workbenchView");

  // 清除旧高亮、彻底移除任何原生 title 属性、清空所有格下短提示
  wb.querySelectorAll(".input-base").forEach((el) => {
    el.classList.remove("issue-red", "issue-yellow");
    el.removeAttribute("title");
  });
  wb.querySelectorAll(".field-inline-msg, .cell-inline-msg").forEach((msgEl) => {
    msgEl.textContent = "";
    msgEl.classList.remove("msg-red", "msg-yellow");
  });
  wb.querySelectorAll("#editItemsTbody tr").forEach((tr) => {
    tr.classList.remove("row-issue-yellow");
  });

  const setInlineMsgForInput = (inputEl, level, hintText) => {
    if (!inputEl) return;
    if (level === "RED") {
      inputEl.classList.remove("issue-yellow");
      inputEl.classList.add("issue-red");
    } else if (!inputEl.classList.contains("issue-red")) {
      inputEl.classList.add("issue-yellow");
    }

    const parent = inputEl.parentElement;
    if (!parent) return;
    const msgEl = parent.querySelector(".field-inline-msg, .cell-inline-msg");
    if (!msgEl) return;

    // 红灯提示优先覆盖黄灯提示；同级提示若未包含则保留首条核心短语保持紧凑
    if (level === "RED") {
      if (!msgEl.classList.contains("msg-red")) {
        msgEl.textContent = hintText;
      } else if (!msgEl.textContent.includes(hintText)) {
        msgEl.textContent = `${msgEl.textContent}；${hintText}`;
      }
      msgEl.classList.remove("msg-yellow");
      msgEl.classList.add("msg-red");
    } else if (!msgEl.classList.contains("msg-red")) {
      if (!msgEl.textContent) {
        msgEl.textContent = hintText;
      }
      msgEl.classList.add("msg-yellow");
    }
  };

  const allIssues = [...(report.red_errors || []), ...(report.yellow_warnings || [])];
  for (const issue of allIssues) {
    const targets = resolveIssueTargetInputs(issue);
    const shortHint = buildCellShortHint(issue);
    if (targets.length > 0) {
      targets.forEach((inp) => setInlineMsgForInput(inp, issue.level, shortHint));
    } else if (issue.row_index !== null && issue.row_index !== undefined) {
      const tr = wb.querySelector(`#editItemsTbody tr[data-row-index="${issue.row_index}"]`);
      if (tr) tr.classList.add("row-issue-yellow");
    }
  }
}

function renderEditDiffPanel(diffs) {
  const panel = document.getElementById("editDiffPanel");
  const badge = document.getElementById("editDiffCountBadge");
  const tbody = document.getElementById("editDiffTbody");
  tbody.innerHTML = "";

  if (!diffs || diffs.length === 0) {
    panel.hidden = true;
    panel.open = false;
    return;
  }

  panel.hidden = false;
  badge.textContent = `${diffs.length} 处改动`;

  for (const d of diffs) {
    const tr = document.createElement("tr");
    const tdLoc = document.createElement("td");
    tdLoc.textContent = d.location_label;

    const tdOld = document.createElement("td");
    tdOld.className = "diff-old num-font";
    tdOld.textContent = d.before ?? "（空）";

    const tdNew = document.createElement("td");
    tdNew.className = "diff-new num-font";
    tdNew.textContent = d.after ?? "（空）";

    tr.append(tdLoc, tdOld, tdNew);
    tbody.appendChild(tr);
  }
}

function onFormFieldEdited() {
  if (!state.currentDoc) return;
  state.isDirty = true;
  updateFooterActionState();
  document.getElementById("revalStateText").textContent = "正在实时重算…";

  if (state.revalidateTimer) window.clearTimeout(state.revalidateTimer);
  state.revalidateTimer = window.setTimeout(() => {
    state.revalidateTimer = null;
    runRevalidateNow();
  }, 320);
}

async function runRevalidateNow() {
  if (!state.currentDoc) return null;
  if (state.revalidateTimer) {
    window.clearTimeout(state.revalidateTimer);
    state.revalidateTimer = null;
  }

  const seq = ++state.revalidateSeq;
  const hintEl = document.getElementById("revalStateText");
  hintEl.textContent = "正在核对账目…";

  try {
    const payload = collectFormPayload();
    const res = await apiRequest(`/api/documents/${state.currentDoc.id}/revalidate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (seq !== state.revalidateSeq) return null;

    state.liveReport = res.validation_report;
    state.liveIsDuplicate = res.is_duplicate;

    updateWorkbenchTopStamps(
      res.validation_report.status,
      state.currentDoc.confirm_status,
      state.currentDoc.is_manually_edited || state.isDirty
    );
    renderDiagnosticsAndHighlights(res.validation_report);
    updateFooterActionState();
    hintEl.textContent = "有未保存修改";
    return res.validation_report;
  } catch (err) {
    if (seq === state.revalidateSeq) {
      hintEl.textContent = "重算失败";
      showToast(err.message || "实时核账失败", "error");
    }
    return null;
  }
}

async function handleSaveOrConfirm(confirmLedger) {
  if (!state.currentDoc) return;

  if (state.revalidateTimer) {
    await runRevalidateNow();
  }

  const activeReport = state.liveReport || state.currentDoc.validation_report;
  if (confirmLedger && activeReport && activeReport.status === "RED") {
    const forceOk = await askConfirm({
      title: "红灯异常强制入账确认",
      message: "当前单据仍存在红灯核账异常，是否确认强制入账？",
      okText: "确认强制入账",
    });
    if (!forceOk) return;
  }

  const saveBtn = document.getElementById("saveDraftBtn");
  const confirmBtn = document.getElementById("confirmLedgerBtn");
  saveBtn.disabled = true;
  confirmBtn.disabled = true;

  try {
    const payload = {
      ...collectFormPayload(),
      confirm: Boolean(confirmLedger),
    };
    const updated = await apiRequest(`/api/documents/${state.currentDoc.id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    state.currentDoc = updated;
    state.liveReport = updated.validation_report;
    state.liveIsDuplicate = updated.is_duplicate;
    state.isDirty = false;

    await loadDocuments();
    populateWorkbenchFromDoc(updated);

    if (confirmLedger) {
      showToast("✅ 审核已通过，已正式入账", "success");
    } else {
      showToast("草稿修改已保存", "success");
    }
  } catch (err) {
    showToast(err.message || "保存失败", "error");
    updateFooterActionState();
  } finally {
    saveBtn.disabled = false;
  }
}

/* =========================================================================
   5. 事件绑定与启动初始化
   ========================================================================= */

function bindEvents() {
  const fileInput = document.getElementById("fileInput");
  const compactStrip = document.getElementById("compactDropStrip");
  const dropOverlay = document.getElementById("windowDropOverlay");

  document.getElementById("uploadTriggerBtn").addEventListener("click", () => {
    if (!state.isUploading) fileInput.click();
  });
  compactStrip.addEventListener("click", () => {
    if (!state.isUploading) fileInput.click();
  });
  compactStrip.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && !state.isUploading) {
      e.preventDefault();
      fileInput.click();
    }
  });
  document.getElementById("closeUploadBannerBtn").addEventListener("click", () => {
    document.getElementById("uploadResultBanner").hidden = true;
  });

  // 全窗口任意位置拖入文件自动浮现投放遮罩（复核页打开时不触发避免干扰审图）
  const hasFiles = (e) =>
    e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");

  window.addEventListener("dragenter", (e) => {
    if (!hasFiles(e) || state.isUploading || state.currentDoc) return;
    e.preventDefault();
    state.dragCounter += 1;
    dropOverlay.hidden = false;
  });
  window.addEventListener("dragover", (e) => {
    if (!hasFiles(e) || state.isUploading || state.currentDoc) return;
    e.preventDefault();
  });
  window.addEventListener("dragleave", (e) => {
    if (!hasFiles(e)) return;
    state.dragCounter = Math.max(0, state.dragCounter - 1);
    if (state.dragCounter === 0) dropOverlay.hidden = true;
  });
  window.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    state.dragCounter = 0;
    dropOverlay.hidden = true;
    if (state.isUploading || state.currentDoc) return;
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      handleUploadFiles(e.dataTransfer.files);
    }
  });

  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files.length > 0) {
      handleUploadFiles(fileInput.files);
    }
  });

  document.getElementById("exportExcelBtn").addEventListener("click", handleExportExcel);

  // 工作流状态分组 Tab
  document.querySelectorAll("[data-wf-tab]").forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      document.querySelectorAll("[data-wf-tab]").forEach((b) => b.classList.remove("active"));
      tabBtn.classList.add("active");
      state.workflowTab = tabBtn.dataset.wfTab;
      applyWorkflowTabAndRender();
    });
  });

  // 待审核 KPI 卡片点击快捷切到「待我审核」Tab
  document.getElementById("kpiPendingCard").style.cursor = "pointer";
  document.getElementById("kpiPendingCard").addEventListener("click", () => {
    const pendingTab = document.querySelector('[data-wf-tab="pending"]');
    if (pendingTab) pendingTab.click();
  });

  // 日期维度切换
  document.querySelectorAll("[data-date-field]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-date-field]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.filters.date_field = btn.dataset.dateField;
      loadDocuments();
    });
  });

  const setPresetActiveUI = (preset) => {
    state.filters.preset = preset;
    document.querySelectorAll("#datePresetGroup .pill-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.preset === preset);
    });
  };

  document.querySelectorAll("#datePresetGroup .pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = btn.dataset.preset;
      const range = computeDatePresetRange(preset);
      state.filters.start_date = range.start;
      state.filters.end_date = range.end;
      document.getElementById("startDateInput").value = range.start;
      document.getElementById("endDateInput").value = range.end;
      setPresetActiveUI(preset);
      loadDocuments();
    });
  });

  const startDateInput = document.getElementById("startDateInput");
  const endDateInput = document.getElementById("endDateInput");
  const onManualDateChange = () => {
    state.filters.start_date = startDateInput.value;
    state.filters.end_date = endDateInput.value;
    setPresetActiveUI("");
    loadDocuments();
  };
  startDateInput.addEventListener("change", onManualDateChange);
  endDateInput.addEventListener("change", onManualDateChange);

  document.getElementById("statusSelect").addEventListener("change", (e) => {
    state.filters.status = e.target.value;
    loadDocuments();
  });

  document.getElementById("keywordInput").addEventListener("input", (e) => {
    state.filters.keyword = e.target.value;
    if (state.keywordTimer) window.clearTimeout(state.keywordTimer);
    state.keywordTimer = window.setTimeout(() => loadDocuments(), 260);
  });

  document.getElementById("resetFilterBtn").addEventListener("click", () => {
    state.filters = {
      date_field: "uploaded_at",
      start_date: "",
      end_date: "",
      status: "",
      keyword: "",
      preset: "all",
    };
    state.workflowTab = "all";
    document.querySelectorAll("[data-date-field]").forEach((b) => {
      b.classList.toggle("active", b.dataset.dateField === "uploaded_at");
    });
    document.querySelectorAll("[data-wf-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.wfTab === "all");
    });
    setPresetActiveUI("all");
    startDateInput.value = "";
    endDateInput.value = "";
    document.getElementById("statusSelect").value = "";
    document.getElementById("keywordInput").value = "";
    loadDocuments();
  });

  // 复核页顶栏交互
  document.getElementById("backToListBtn").addEventListener("click", closeWorkbench);

  const telBtn = document.getElementById("wbTelemetryBtn");
  const telPop = document.getElementById("wbTelemetryPopover");
  telBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    telPop.hidden = !telPop.hidden;
  });
  document.addEventListener("click", () => {
    telPop.hidden = true;
  });
  telPop.addEventListener("click", (e) => e.stopPropagation());

  document.getElementById("prevDocBtn").addEventListener("click", async () => {
    if (!state.currentDoc) return;
    const list = getNavList();
    const idx = list.findIndex((d) => d.id === state.currentDoc.id);
    if (idx > 0 && (await confirmDiscardIfDirty())) {
      openWorkbench(list[idx - 1].id);
    }
  });
  document.getElementById("nextDocBtn").addEventListener("click", async () => {
    if (!state.currentDoc) return;
    const list = getNavList();
    const idx = list.findIndex((d) => d.id === state.currentDoc.id);
    if (idx !== -1 && idx < list.length - 1 && (await confirmDiscardIfDirty())) {
      openWorkbench(list[idx + 1].id);
    }
  });

  // 复核页表单输入防抖重算
  ["fSupplierName", "fCustomerName", "fDocumentDate", "fOrderNo", "fTotalWords", "fTotalFigures"].forEach(
    (id) => {
      document.getElementById(id).addEventListener("input", onFormFieldEdited);
    }
  );

  document.getElementById("addItemRowBtn").addEventListener("click", () => {
    appendEditableItemRow();
    onFormFieldEdited();
  });

  document.getElementById("resetFormBtn").addEventListener("click", async () => {
    if (!state.currentDoc || !state.isDirty) return;
    const ok = await askConfirm({
      title: "放弃未保存修改",
      message: "确定将表单恢复为当前单据上次保存的数据吗？",
      okText: "恢复",
    });
    if (!ok) return;
    state.isDirty = false;
    state.liveReport = state.currentDoc.validation_report;
    state.liveIsDuplicate = state.currentDoc.is_duplicate;
    populateWorkbenchFromDoc(state.currentDoc);
    showToast("已恢复为上次保存的数据");
  });

  document.getElementById("saveDraftBtn").addEventListener("click", () =>
    handleSaveOrConfirm(false)
  );
  document.getElementById("confirmLedgerBtn").addEventListener("click", () =>
    handleSaveOrConfirm(true)
  );
  document.getElementById("nextPendingBtn").addEventListener("click", () => {
    const nextDoc = findNextPendingDoc();
    if (nextDoc) openWorkbench(nextDoc.id);
  });

  setupImageViewerEvents();
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  loadDocuments();
});
