"use strict";

const $ = (id) => document.getElementById(id);
const views = { workbench: "文档入库与管理", search: "知识检索", knowledge: "知识库管理", guide: "使用指南", api: "接口参考" };
const HISTORY_KEY = "rag-search-history-v1";
const HISTORY_MAX_CHARS = 1500000;
const UPLOAD_CONCURRENCY = 2;
const UPLOAD_POLL_CONCURRENCY = 4;
let historyStorageWarned = false;
const accountEvents = "BroadcastChannel" in window ? new BroadcastChannel("rag-account-session") : null;
const state = {
  knowledgeBase: new URLSearchParams(location.search).get("kb") || "default",
  health: null,
  user: null,
  registering: false,
  knowledgeBases: [],
  knowledgeVersion: 0,
  editingKnowledge: null,
  deletingKnowledge: null,
  knowledgeSaving: false,
  knowledgeDeleting: false,
  deletingDocument: null,
  documentDeleting: false,
  documentDeleteVersion: 0,
  selectedFiles: [],
  uploads: [],
  uploading: false,
  uploadPolling: false,
  imageRetries: new Set(),
  offset: 0,
  limit: 50,
  documentQuery: "",
  documentSearchTimer: null,
  listVersion: 0,
  searchVersion: 0,
  searchController: null,
  listTimer: null,
  uploadTimer: null,
  inspectorVersion: 0,
  inspectorContext: null,
  inspectorPreview: null,
  inspectorController: null,
  inspectorUrl: null,
  answerImageVersion: 0,
  answerImageController: null,
  answerImageLoads: new Map(),
  answerImageUrls: [],
  conversations: [],
  conversationVersion: 0,
  conversationTimer: null,
  activeConversation: null,
  conversationAction: null,
  selectedTurn: null,
  selectedHit: null,
  pendingTurn: null,
  detailsOpen: window.matchMedia("(min-width: 1280px)").matches,
};

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function action(label, handler, className = "text-button") {
  const button = node("button", className, label);
  button.type = "button";
  button.addEventListener("click", handler);
  return button;
}

function accessKey() {
  try {
    return sessionStorage.getItem("rag-access-key") || "";
  } catch {
    return "";
  }
}

let toastTimer;
function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
}

function showError(message) {
  $("page-alert").textContent = message;
  $("page-alert").hidden = !message;
}

function openAccess() {
  $("access-key").value = accessKey();
  $("access-error").textContent = "";
  if (!$("access-dialog").open) $("access-dialog").showModal();
}

function reloadAccountWorkspace() {
  $("workspace").hidden = true;
  $("sidebar").hidden = true;
  document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
  state.searchVersion += 1;
  state.searchController?.abort();
  location.reload();
}

async function request(path, options = {}) {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !/^\/(v1\/|health$)/.test(url.pathname)) {
    throw new Error("来源链接超出当前服务范围。");
  }
  const headers = new Headers(options.headers);
  if (url.pathname.startsWith("/v1/")) {
    if (state.user) headers.set("X-Workspace-User", state.user.id);
    const key = state.health?.accounts_enabled ? "" : accessKey();
    if (key) headers.set("X-API-Key", key);
  }
  const response = await fetch(url, { ...options, headers, signal: options.signal || AbortSignal.timeout(90000) });
  if (response.ok) return response;
  let message = `请求失败（${response.status}），请稍后重试。`;
  let code;
  try {
    const data = await response.json();
    const detail = data.detail;
    if (typeof detail === "string") message = detail;
    else if (Array.isArray(detail)) message = detail.map((item) => item.msg).join("，");
    else if (detail?.message) message = detail.message;
    if (typeof detail?.code === "string") code = detail.code;
  } catch { /* Keep the HTTP status when the server returns a non-JSON error. */ }
  if (response.status === 401 && !url.pathname.startsWith("/v1/auth/")) {
    if (state.health?.accounts_enabled) reloadAccountWorkspace();
    else {
      message = "请填写有效的服务访问凭证。";
      openAccess();
    }
  }
  const error = new Error(message);
  error.status = response.status;
  error.code = code;
  throw error;
}

async function jsonRequest(path, options) {
  return (await request(path, options)).json();
}

function navigate() {
  const requested = location.hash.slice(1);
  const legacyApiLink = requested.startsWith("/") && requested !== "/";
  const view = legacyApiLink ? "api" : Object.hasOwn(views, requested) ? requested : "workbench";
  const changed = $("view-" + view).hidden;
  document.body.classList.toggle("search-view-active", view === "search");
  document.body.classList.toggle("wide-view-active", view === "knowledge" || view === "guide");
  $("search-sidebar").hidden = view !== "search";
  for (const name of Object.keys(views)) $("view-" + name).hidden = name !== view;
  if (changed) $("main").scrollTo(0, 0);
  document.querySelectorAll(".nav-link").forEach((link) => {
    const active = link.dataset.view === view;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  $("breadcrumb").textContent = views[view];
  document.title = views[view] + " · RAG 知识库";
  if (legacyApiLink) $("api-frame").src = "/api-docs#" + requested;
  else if (view === "api" && !$("api-frame").getAttribute("src")) $("api-frame").src = "/api-docs";
  setContextOpen(state.detailsOpen);
  if (view === "knowledge" && state.knowledgeBases.length) {
    loadKnowledgeBases().then((changed) => { if (changed) return loadDocuments(false); }).catch((error) => showError(error.message));
  }
}

async function refreshHealth() {
  const contextHealth = $("context-health-label");
  try {
    const health = await jsonRequest("/health");
    const firstLoad = !state.health;
    state.health = health;
    const model = health.embedding_model || health.embedding;
    $("stat-model").textContent = model.replace(/^Qwen\//, "");
    $("stat-model").title = model;
    $("stat-dimensions").textContent = health.embedding_dimensions ? `${health.embedding_dimensions} 维向量 · 语义检索` : "使用模型服务默认维度";
    if (health.embedding_provider === "local") $("stat-dimensions").textContent = `${health.embedding_dimensions} 维 · 本地字词匹配`;
    for (const [id, enabled] of [["stat-generation", health.generation_enabled], ["stat-vision", health.vision_enabled]]) {
      const status = $(id);
      status.textContent = enabled ? "已启用" : "待配置";
      status.classList.toggle("enabled", Boolean(enabled));
    }
    $("answer-option").disabled = !health.generation_enabled;
    if (!health.generation_enabled) $("search-mode").value = "search";
    else if (firstLoad) $("search-mode").value = "answer";
    $("answer-hint").textContent = health.generation_enabled ? "每次提问独立检索 · 点击引用核对原文 · Enter 发送，Shift + Enter 换行" : "当前提供原文检索 · Enter 发送，Shift + Enter 换行";
    $("context-embedding").textContent = model + (health.embedding_dimensions ? ` · ${health.embedding_dimensions} 维` : "");
    $("context-generation").textContent = health.generation_enabled ? health.generation_model || "回答生成已启用" : "未配置";
    $("context-rerank").textContent = health.rerank_enabled ? health.rerank_model : "未配置";
    $("search-rerank").disabled = !health.rerank_enabled;
    if (!health.rerank_enabled) $("search-rerank").checked = false;
    else if (firstLoad) $("search-rerank").checked = true;
    $("rerank-note").textContent = health.rerank_enabled ? `${health.rerank_model} · 最多重排 ${health.rerank_candidate_k} 个候选，再取返回数量。` : "服务器尚未配置重排模型，当前使用召回排序。";
    $("context-vision").textContent = health.vision_enabled ? health.vision_model || "已启用" : "未启用";
    contextHealth.textContent = health.worker_alive ? "已连接" : "任务暂停";
    contextHealth.dataset.status = health.worker_alive ? "ready" : "offline";
    $("guide-model-state").textContent = `当前嵌入模型为 ${model}。候选重排${health.rerank_enabled ? "已启用" : "待配置"}，回答生成${health.generation_enabled ? "已启用" : "待配置"}，图片理解${health.vision_enabled ? "已启用" : "待配置"}。`;
    $("guide-account-history").hidden = !health.accounts_enabled;
    $("guide-local-history").hidden = Boolean(health.accounts_enabled);
    $("upload-limit").textContent = `DOCX · PDF · XLSX · PPTX，每份最多 ${health.limits?.upload_mb || 20} MiB`;
    $("header-access").hidden = health.accounts_enabled || !health.auth_required;
    updateRetrievalSettings();
    return health;
  } catch (error) {
    contextHealth.textContent = "连接失败";
    contextHealth.dataset.status = "offline";
    throw error;
  }
}

function showAccountForm(registering = false) {
  state.registering = registering;
  $("account-heading").textContent = registering ? "注册账号" : "登录知识库";
  $("account-status").textContent = registering ? "设置用户名和至少 8 个字符的密码。" : "";
  $("account-status").hidden = !registering;
  $("account-form").hidden = false;
  $("account-retry").hidden = true;
  $("account-error").hidden = true;
  $("account-password").value = "";
  $("account-password").autocomplete = registering ? "new-password" : "current-password";
  $("account-submit").textContent = registering ? "注册并登录" : "登录";
  $("account-switch").textContent = registering ? "已有账号，去登录" : "注册账号";
  $("account-username").focus();
}

async function initializeWorkspace() {
  $("account-retry").hidden = true;
  $("account-status").hidden = false;
  $("account-status").textContent = "正在连接服务…";
  try {
    const health = await refreshHealth();
    if (health.accounts_enabled) {
      try {
        state.user = await jsonRequest("/v1/auth/me");
      } catch (error) {
        if (error.status === 401) return showAccountForm();
        throw error;
      }
      $("account-name").textContent = state.user.username;
      $("account-name").title = state.user.username;
      $("account-menu").hidden = false;
    } else {
      restoreSearchHistory();
    }
    const needsKey = !health.accounts_enabled && health.auth_required && !accessKey();
    if (!needsKey) {
      await loadKnowledgeBases();
      await Promise.all([loadDocuments(false), loadAccountConversations(location.hash === "#search")]);
    }
    $("account-gate").hidden = true;
    $("workspace").hidden = false;
    $("sidebar").hidden = false;
    document.querySelector(".skip-link").hidden = false;
    renderHistory();
    renderConversation();
    renderContext();
    navigate();
    if (needsKey) openAccess();
  } catch (error) {
    if ($("account-gate").hidden) showError(error.message);
    else {
      $("account-status").textContent = error.message;
      $("account-retry").hidden = false;
    }
  }
}

function formatDate(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
}

const statusNames = { accepted: "排队中", processing: "处理中", indexed: "可检索", failed: "处理失败", partial: "部分完成" };
const stageNames = { registered: "接收文件", parsing: "解析文档", vision: "处理图片", chunking: "组织分块", embedding: "生成向量", publishing: "发布索引", complete: "处理完成" };

function renderDocuments(data) {
  $("context-knowledge").textContent = knowledgeName();
  $("context-documents").textContent = data.summary.indexed;
  $("context-chunks").textContent = data.summary.chunks;
  $("stat-documents").textContent = data.summary.indexed;
  $("stat-chunks").textContent = data.summary.chunks;
  $("stat-processing").textContent = data.summary.processing ? `${data.summary.processing} 份文档正在处理` : `当前知识库共 ${data.summary.documents} 份文档`;
  $("document-total").textContent = state.documentQuery ? `${data.total} 份匹配` : data.total ? `${data.total} 份` : "";
  $("document-rows").replaceChildren();
  for (const document of data.items) {
    const row = node("tr");
    const format = document.filename.split(".").pop().toLowerCase();
    const file = node("td");
    const fileCell = node("div", "file-cell");
    fileCell.append(node("span", "file-type " + format, format.toUpperCase()));
    const details = node("div");
    const name = node("span", "file-name", document.filename);
    name.title = document.filename;
    details.append(name, node("span", "file-id", `版本 ${document.document_version}`));
    fileCell.append(details);
    file.append(fileCell);
    const status = node("td");
    status.append(node("span", "status-pill " + (document.status === "accepted" ? "queued" : document.status), statusNames[document.status] || document.status));
    if (document.active_run_id && !document.is_active) status.append(node("span", "row-detail", `已发布版本 ${document.active_version} 可检索`));
    else if (document.status === "processing") status.append(node("span", "row-detail", stageNames[document.stage] || "正在处理"));
    const vision = document.active_image_vision || document.counts.image_vision;
    if (vision?.abnormal > 0) {
      const warning = node("div", "document-image-warning");
      warning.append(node("span", "status-pill image-warning", `图片异常 ${vision.abnormal}/${vision.total}`));
      status.append(warning);
    }
    const counts = document.counts.elements === undefined ? "—" : `${document.counts.elements} 个元素 · ${document.counts.chunks} 个分块`;
    const controls = node("td");
    const label = document.status === "failed" && !document.active_run_id ? "查看原因" : "查看解析 →";
    const actions = node("div", "document-actions");
    const remove = action("删除", () => openDocumentDeletion(document), "text-button danger-text");
    const waitingForIngestion = ["accepted", "processing"].includes(document.status);
    remove.disabled = waitingForIngestion;
    remove.title = remove.disabled ? "请等待文档处理完成后删除" : "删除文档及全部历史版本";
    remove.setAttribute("aria-label", `删除文档：${document.filename}`);
    actions.append(action(label, () => inspectDocument(document)));
    if (vision?.abnormal > vision?.unsupported_image && document.active_run_id) {
      actions.append(imageRetryAction("重试异常图片", document.document_id, [], waitingForIngestion));
    }
    actions.append(remove);
    controls.append(actions);
    row.append(file, status, node("td", "counts-cell", counts), node("td", "time-cell", formatDate(document.updated_at)), controls);
    $("document-rows").append(row);
  }
  $("library-empty").hidden = data.total > 0 || Boolean(state.documentQuery);
  $("library-no-matches").hidden = data.total > 0 || !state.documentQuery;
  $("document-rows").closest(".table-container").hidden = !data.items.length;
  $("pagination").hidden = data.total <= state.limit;
  $("pagination-label").textContent = `${data.offset + 1}–${Math.min(data.offset + data.limit, data.total)} / ${data.total}`;
  $("previous-page").disabled = state.offset === 0;
  $("next-page").disabled = state.offset + state.limit >= data.total;
}

function knowledgeName(id = state.knowledgeBase) {
  return state.knowledgeBases.find((item) => item.id === id)?.name || id;
}

function renderKnowledgeBases() {
  $("knowledge-base").replaceChildren();
  for (const item of state.knowledgeBases) {
    const option = node("option", "", `${item.name} · ${item.document_count} 份文档`);
    option.value = item.id;
    $("knowledge-base").append(option);
  }
  $("knowledge-base").disabled = !state.knowledgeBases.length;
  $("knowledge-base").value = state.knowledgeBase;
  $("context-knowledge").textContent = knowledgeName();
  $("upload-destination").textContent = `将添加到「${knowledgeName()}」`;
  $("knowledge-total").textContent = `共 ${state.knowledgeBases.length} 个知识库`;
  $("knowledge-list").replaceChildren();
  for (const item of state.knowledgeBases) {
    const card = node("article", "panel knowledge-card" + (item.id === state.knowledgeBase ? " current" : ""));
    const heading = node("div", "knowledge-card-heading");
    heading.append(node("h2", "", item.name));
    if (item.is_default) heading.append(node("span", "knowledge-card-badge", "默认库"));
    if (item.id === state.knowledgeBase) heading.append(node("span", "knowledge-card-badge", "当前使用"));
    const metrics = node("div", "knowledge-card-metrics");
    for (const [value, label] of [[item.document_count, "文档"], [item.chunk_count, "检索分块"], [item.processing_count, "处理中任务"]]) {
      const metric = node("div");
      metric.append(node("strong", "", String(value)), node("span", "", label));
      metrics.append(metric);
    }
    const controls = node("div", "knowledge-card-actions");
    controls.append(action("进入知识库 →", async () => {
      try { await switchKnowledgeBase(item.id); location.hash = "workbench"; }
      catch (error) { showError(error.message); }
    }, "small-button"));
    const remove = action("删除", () => openKnowledgeDeletion(item), "text-button danger-text");
    remove.disabled = item.is_default || item.processing_count > 0;
    remove.title = item.is_default ? "默认知识库不能删除" : item.processing_count ? "请等待所有任务完成后删除" : "删除知识库及全部文档";
    controls.append(action("编辑", () => openKnowledgeEditor(item)), remove);
    card.append(heading, node("p", "knowledge-card-description", item.description || "暂无说明"), node("p", "knowledge-card-id", `ID: ${item.id}`), metrics, controls);
    $("knowledge-list").append(card);
  }
}

async function loadKnowledgeBases() {
  const version = ++state.knowledgeVersion;
  const data = await jsonRequest("/v1/knowledge-bases");
  if (version !== state.knowledgeVersion) return false;
  state.knowledgeBases = data.items;
  const available = new Set(data.items.map((item) => item.id));
  const retained = state.conversations.filter((item) => available.has(item.knowledgeBase));
  if (retained.length !== state.conversations.length) {
    state.conversations = retained;
    saveSearchHistory();
    renderHistory();
  }
  let changed = false;
  if (!data.items.some((item) => item.id === state.knowledgeBase)) {
    const fallback = data.items.find((item) => item.is_default) || data.items[0];
    if (fallback) {
      await switchKnowledgeBase(fallback.id, false);
      if (state.user && !$("workspace").hidden) await loadAccountConversations();
      changed = true;
      toast("原知识库不存在或已删除，已切换到默认知识库。");
    }
  }
  renderKnowledgeBases();
  return changed;
}

async function switchKnowledgeBase(value, load = true) {
  if (!state.knowledgeBases.some((item) => item.id === value)) throw new Error("请从列表选择已有知识库。");
  if (value === state.knowledgeBase) return;
  stopSearch();
  state.conversationVersion += 1;
  if (state.user) state.conversations = [];
  state.knowledgeBase = value;
  state.offset = 0;
  state.activeConversation = null;
  state.selectedTurn = null;
  state.selectedHit = null;
  $("update-document-id").value = "";
  renderUploadSelection();
  renderUploadProgress();
  if ($("inspector").open) $("inspector").close();
  $("document-rows").replaceChildren();
  $("context-documents").textContent = "—";
  $("context-chunks").textContent = "—";
  for (const id of ["stat-documents", "stat-chunks"]) $(id).textContent = "—";
  $("stat-processing").textContent = "正在读取知识库";
  renderKnowledgeBases();
  renderConversation();
  renderHistory();
  renderContext();
  const url = new URL(location.href);
  url.searchParams.set("kb", value);
  history.replaceState(null, "", url);
  saveSearchHistory();
  showError("");
  if (load) await Promise.all([loadDocuments(), loadAccountConversations()]);
}

function openKnowledgeEditor(item = null) {
  state.editingKnowledge = item;
  $("knowledge-dialog-title").textContent = item ? "编辑知识库" : "创建知识库";
  $("knowledge-name").value = item?.name || "";
  $("knowledge-description").value = item?.description || "";
  $("knowledge-edit-id").textContent = item ? `知识库 ID：${item.id}` : "";
  $("knowledge-edit-id").hidden = !item;
  $("knowledge-edit-error").textContent = "";
  $("save-knowledge").textContent = item ? "保存修改" : "创建知识库";
  $("knowledge-dialog").showModal();
}

async function saveKnowledgeBase(event) {
  event.preventDefault();
  if (state.knowledgeSaving) return;
  const editing = state.editingKnowledge;
  const name = $("knowledge-name").value.trim();
  if (!name) { $("knowledge-edit-error").textContent = "请填写知识库名称。"; return; }
  state.knowledgeSaving = true;
  $("save-knowledge").disabled = true;
  $("knowledge-edit-error").textContent = "";
  let saved;
  try {
    saved = await jsonRequest("/v1/knowledge-bases" + (editing ? "/" + encodeURIComponent(editing.id) : ""), {
      method: editing ? "PATCH" : "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, description: $("knowledge-description").value.trim() }),
    });
  } catch (error) {
    $("knowledge-edit-error").textContent = error.message;
  } finally {
    state.knowledgeSaving = false;
    $("save-knowledge").disabled = false;
  }
  if (!saved) return;
  state.knowledgeVersion += 1;
  state.knowledgeBases = [...state.knowledgeBases.filter((item) => item.id !== saved.id), saved];
  renderKnowledgeBases();
  $("knowledge-dialog").close();
  try {
    if (!editing) { await switchKnowledgeBase(saved.id); location.hash = "workbench"; }
    else await loadKnowledgeBases();
    toast(editing ? "知识库信息已更新。" : "知识库已创建，可以上传文档了。");
  } catch (error) { showError("知识库已保存，刷新时遇到问题：" + error.message); }
}

async function openKnowledgeDeletion(item) {
  try {
    const current = await jsonRequest("/v1/knowledge-bases/" + encodeURIComponent(item.id));
    if (current.is_default || current.processing_count) return toast("默认知识库或有未完成任务的知识库不能删除。");
    state.deletingKnowledge = current;
    $("delete-knowledge-description").textContent = `即将删除「${current.name}」，包含 ${current.document_count} 份文档、${current.chunk_count} 个当前检索分块。`;
    $("delete-knowledge-confirm").value = "";
    $("delete-knowledge-confirm").placeholder = current.name;
    $("delete-knowledge-submit").disabled = true;
    $("delete-knowledge-error").textContent = "";
    $("delete-knowledge-dialog").showModal();
  } catch (error) { showError(error.message); }
}

async function deleteKnowledgeBase(event) {
  event.preventDefault();
  const target = state.deletingKnowledge;
  if (!target || state.knowledgeDeleting || $("delete-knowledge-confirm").value !== target.name) return;
  state.knowledgeDeleting = true;
  $("delete-knowledge-submit").disabled = true;
  $("delete-knowledge-error").textContent = "";
  let result;
  try {
    result = await jsonRequest(`/v1/knowledge-bases/${encodeURIComponent(target.id)}?` + new URLSearchParams({ confirm: target.id }), { method: "DELETE" });
  } catch (error) {
    $("delete-knowledge-error").textContent = error.message;
  } finally {
    state.knowledgeDeleting = false;
    $("delete-knowledge-submit").disabled = $("delete-knowledge-confirm").value !== target.name;
  }
  if (!result) return;
  state.knowledgeVersion += 1;
  $("delete-knowledge-dialog").close();
  state.deletingKnowledge = null;
  state.conversations = state.conversations.filter((item) => item.knowledgeBase !== target.id);
  state.uploads = state.uploads.filter((item) => item.knowledgeBase !== target.id);
  saveSearchHistory();
  state.knowledgeBases = state.knowledgeBases.filter((item) => item.id !== target.id);
  try {
    if (state.knowledgeBase === target.id) await switchKnowledgeBase("default");
    else renderKnowledgeBases();
    await loadKnowledgeBases();
    toast(result.cleanup_pending ? "知识库已删除，部分占用文件将在服务重启后继续清理。" : "知识库及其文档已删除。");
  } catch (error) { showError("知识库已删除，刷新时遇到问题：" + error.message); }
}

async function openDocumentDeletion(item) {
  const knowledgeBase = item.knowledge_base_id || state.knowledgeBase;
  const version = ++state.documentDeleteVersion;
  try {
    const status = await jsonRequest(`/v1/documents/${encodeURIComponent(item.document_id)}`);
    if (version !== state.documentDeleteVersion || knowledgeBase !== state.knowledgeBase) return;
    if (status.knowledge_base_id !== knowledgeBase) return toast("文档不属于当前知识库，请刷新列表。");
    if (["accepted", "processing"].includes(status.status)) return toast("请等待文档处理完成后再删除。");
    state.deletingDocument = { ...item, ...status, filename: item.filename };
    $("delete-document-description").textContent = `即将删除「${item.filename}」（当前显示版本 v${status.document_version}）及其全部历史版本。`;
    $("delete-document-identity").textContent = `${knowledgeName(knowledgeBase)} · 文档 ID：${item.document_id}`;
    $("delete-document-error").textContent = "";
    $("delete-document-dialog").showModal();
  } catch (error) {
    if (version === state.documentDeleteVersion) showError(error.message);
  }
}

function invalidateDocumentResults(documentId, knowledgeBase) {
  if (activeConversation()?.knowledgeBase === knowledgeBase && state.pendingTurn) stopSearch();
  for (const conversation of state.conversations) {
    if (conversation.knowledgeBase !== knowledgeBase) continue;
    for (const turn of conversation.turns) {
      if (turn.result?.results.some((hit) => hit.document_id === documentId)) {
        turn.result = null;
        turn.status = "stale";
        turn.error = "引用的文档已删除，请重新检索以获取当前资料。";
      }
    }
  }
  if (state.inspectorContext?.document_id === documentId) {
    if ($("inspector").open) $("inspector").close();
    state.inspectorContext = null;
  }
  state.uploads = state.uploads.filter((item) => item.task?.document_id !== documentId);
  renderUploadProgress();
  if ($("update-document-id").value.trim() === documentId) {
    $("update-document-id").value = "";
    renderUploadSelection();
  }
  saveSearchHistory();
  renderConversation();
  renderHistory();
  renderContext();
}

async function deleteDocument(event) {
  event.preventDefault();
  const target = state.deletingDocument;
  if (!target || state.documentDeleting) return;
  state.documentDeleting = true;
  $("delete-document-submit").disabled = true;
  $("delete-document-submit").textContent = "正在删除…";
  for (const id of ["close-delete-document", "cancel-delete-document"]) $(id).disabled = true;
  $("delete-document-error").textContent = "";
  let result;
  try {
    result = await jsonRequest(`/v1/documents/${encodeURIComponent(target.document_id)}?` + new URLSearchParams({
      knowledge_base_id: target.knowledge_base_id, confirm: target.document_id,
    }), { method: "DELETE" });
  } catch (error) {
    $("delete-document-error").textContent = error.message;
  } finally {
    state.documentDeleting = false;
    $("delete-document-submit").disabled = false;
    $("delete-document-submit").textContent = "确认删除";
    for (const id of ["close-delete-document", "cancel-delete-document"]) $(id).disabled = false;
  }
  if (!result) return;
  $("delete-document-dialog").close();
  state.listVersion += 1;
  state.knowledgeVersion += 1;
  invalidateDocumentResults(target.document_id, target.knowledge_base_id);
  try {
    if (state.knowledgeBase === target.knowledge_base_id) await loadDocuments();
    else await loadKnowledgeBases();
    toast(result.cleanup_pending ? "文档已删除，部分占用文件将在服务重启后继续清理。" : "文档及全部历史版本已删除。");
  } catch (error) { showError("文档已删除，刷新时遇到问题：" + error.message); }
}

async function loadDocuments(syncKnowledge = true) {
  clearTimeout(state.listTimer);
  clearTimeout(state.documentSearchTimer);
  const version = ++state.listVersion;
  const parameters = new URLSearchParams({ knowledge_base_id: state.knowledgeBase, limit: state.limit, offset: state.offset });
  if (state.documentQuery) parameters.set("q", state.documentQuery);
  try {
    const data = await jsonRequest("/v1/documents?" + parameters);
    if (version !== state.listVersion) return;
    if (state.offset > 0 && state.offset >= data.total) {
      state.offset = data.total ? Math.floor((data.total - 1) / state.limit) * state.limit : 0;
      return loadDocuments();
    }
    renderDocuments(data);
    if (syncKnowledge) await loadKnowledgeBases();
    if (data.summary.processing && version === state.listVersion) state.listTimer = setTimeout(loadDocuments, 2500);
  } catch (error) {
    if (version === state.listVersion) {
      if (error.status === 404) {
        try { if (await loadKnowledgeBases()) return loadDocuments(false); }
        catch (refreshError) { return showError(refreshError.message); }
      }
      showError(error.message);
    }
  }
}

function updateDocumentSearch(delay = 0) {
  clearTimeout(state.documentSearchTimer);
  const value = $("document-name-query").value;
  const query = value.trim();
  $("clear-document-search").hidden = !value;
  if (query !== state.documentQuery) {
    state.documentQuery = query;
    state.offset = 0;
    state.listVersion += 1;
    $("pagination").hidden = true;
  }
  if (delay) state.documentSearchTimer = setTimeout(() => loadDocuments(false), delay);
  else loadDocuments(false);
}

async function refresh() {
  $("refresh-button").disabled = true;
  showError("");
  try {
    const health = await refreshHealth();
    if (health.accounts_enabled && !state.user) return reloadAccountWorkspace();
    if (!health.accounts_enabled && health.auth_required && !accessKey()) openAccess();
    else { await loadKnowledgeBases(); await loadDocuments(false); }
  } catch (error) {
    showError(error.message);
  } finally {
    $("refresh-button").disabled = false;
  }
}

function uploadNote(id, message) {
  const note = $(id);
  note.textContent = message;
  note.hidden = !message;
}

function renderUploadSelection() {
  const list = $("upload-selection");
  const count = state.selectedFiles.length;
  const updateId = $("update-document-id").value.trim();
  const invalidUpdate = Boolean(updateId && count > 1);
  list.replaceChildren();
  state.selectedFiles.forEach((file, index) => {
    const row = node("li", "upload-file-row");
    const remove = action("移除", () => {
      state.selectedFiles.splice(index, 1);
      renderUploadSelection();
      (list.querySelectorAll("button")[Math.min(index, list.children.length - 1)] || $("dropzone")).focus();
    });
    remove.setAttribute("aria-label", `移除 ${file.name}`);
    row.append(node("span", "upload-file-info upload-file-name", file.name), remove);
    list.append(row);
  });
  list.hidden = !count;
  $("dropzone").classList.toggle("has-file", Boolean(count));
  $("dropzone").setAttribute("aria-disabled", String(state.uploading));
  $("document-file").disabled = state.uploading;
  $("update-document-id").disabled = state.uploading;
  $("upload-button").disabled = state.uploading || !count || invalidUpdate;
  $("upload-button").textContent = state.uploading ? "正在上传…" : count > 1 ? `上传 ${count} 份文件` : "上传并入库";
  uploadNote("upload-update-message", invalidUpdate ? "更新已有文档时请选择一份文件。批量新增时请清空原文档 ID。" : "");
}

function chooseFiles(incoming) {
  const files = Array.from(incoming);
  $("document-file").value = "";
  if (state.uploading || !files.length) return;
  const limit = state.health?.limits?.upload_mb || 20;
  const rejected = [];
  for (const file of files) {
    if (!/\.(docx|pdf|xlsx|pptx)$/i.test(file.name)) rejected.push(`${file.name} · 格式不支持`);
    else if (!file.size) rejected.push(`${file.name} · 文件为空`);
    else if (file.size > limit * 1024 * 1024) rejected.push(`${file.name} · 超过每份 ${limit} MiB 的限制`);
    else state.selectedFiles.push(file);
  }
  uploadNote("upload-selection-message", rejected.join("\n"));
  renderUploadSelection();
}

const transferNames = { waiting: "待上传", uploading: "上传中", upload_failed: "上传失败", missing: "任务已不存在" };
const transferStyles = { waiting: "queued", accepted: "queued", uploading: "processing", upload_failed: "failed", missing: "failed" };

function renderUploadProgress() {
  const entries = state.uploads.filter((entry) => entry.knowledgeBase === state.knowledgeBase);
  const list = $("upload-results");
  const scrollTop = list.scrollTop;
  const rows = document.createDocumentFragment();
  let indexed = 0;
  let failed = 0;
  for (const entry of entries) {
    const task = entry.task;
    const status = task?.status || entry.transfer;
    const style = transferStyles[status] || status;
    if (status === "indexed") indexed += 1;
    if (style === "failed") failed += 1;
    const row = node("li", "upload-file-row");
    const info = node("div", "upload-file-info");
    info.append(node("div", "upload-file-name", entry.filename));
    const details = [];
    if (entry.deduplicated) details.push("复用已有任务");
    if (status === "processing" && stageNames[task.stage]) details.push(stageNames[task.stage]);
    if (status === "indexed" && task.counts) details.push(`版本 ${task.document_version} · ${task.counts.chunks} 个检索分块`);
    if (details.length) info.append(node("p", "upload-file-detail", details.join(" · ")));
    if (entry.error || task?.error) info.append(node("p", "upload-file-error", entry.error || task.error));
    const controls = node("div", "upload-file-actions");
    controls.append(node("span", "status-pill " + style, transferNames[status] || statusNames[status] || status));
    if (status === "upload_failed" && entry.file) {
      const retry = action("重试上传", () => sendUploads([entry]));
      retry.disabled = state.uploading;
      controls.append(retry);
    } else if (status === "indexed" || status === "failed") {
      controls.append(action(status === "indexed" ? "查看解析" : "查看原因", () => inspectDocument({ ...task, filename: entry.filename })));
    }
    row.append(info, controls);
    rows.append(row);
  }
  list.replaceChildren(rows);
  $("upload-progress").hidden = !entries.length;
  list.scrollTop = scrollTop;
  const pending = entries.length - indexed - failed;
  const summary = [`${entries.length} 份文件`];
  if (pending) summary.push(`${pending} 份进行中`);
  if (indexed) summary.push(`${indexed} 份可检索`);
  if (failed) summary.push(`${failed} 份失败`);
  $("upload-summary").textContent = entries.length ? summary.join(" · ") : "";
}

async function runUploadRequests(entries, concurrency, send) {
  let next = 0;
  const pending = Array.from({ length: Math.min(concurrency, entries.length) }, async () => {
    while (next < entries.length) await send(entries[next++]);
  });
  await Promise.all(pending);
}

function setUploadTask(entry, task) {
  const { document_id, task_id, status_url, status, stage, document_version, counts, error } = task;
  entry.task = { document_id, task_id, status_url, status, stage, document_version, counts, error };
  entry.error = "";
  if (task.deduplicated) entry.deduplicated = true;
}

function uploadNeedsPolling(entry) {
  return entry.task?.status === "accepted" || entry.task?.status === "processing";
}

function scheduleUploadPoll(delay = 1500) {
  if (state.uploadTimer || state.uploadPolling || !state.uploads.some(uploadNeedsPolling)) return;
  state.uploadTimer = setTimeout(pollUploads, delay);
}

async function pollUploads() {
  state.uploadTimer = null;
  state.uploadPolling = true;
  let changed = false;
  let refreshLibrary = false;
  let retrying = false;
  try {
    await runUploadRequests(state.uploads.filter(uploadNeedsPolling), UPLOAD_POLL_CONCURRENCY, async (entry) => {
      const previous = entry.task;
      try {
        const next = await jsonRequest(previous.status_url, { signal: AbortSignal.timeout(12000) });
        changed = changed || Boolean(entry.error) || previous.status !== next.status || previous.stage !== next.stage;
        setUploadTask(entry, next);
        if (!uploadNeedsPolling(entry) && entry.knowledgeBase === state.knowledgeBase) refreshLibrary = true;
      } catch (error) {
        if (error.status === 404) {
          entry.task = null;
          entry.transfer = "missing";
          entry.error = error.message;
          changed = true;
          if (entry.knowledgeBase === state.knowledgeBase) refreshLibrary = true;
        } else {
          const message = "暂时无法读取处理状态，正在重试。";
          changed = changed || entry.error !== message;
          entry.error = message;
          retrying = true;
        }
      }
    });
  } finally {
    state.uploadPolling = false;
    if (changed) renderUploadProgress();
    if (refreshLibrary) loadDocuments();
    scheduleUploadPoll(retrying ? 4000 : 1500);
  }
}

async function sendUploads(entries) {
  if (state.uploading) return;
  state.uploading = true;
  renderUploadSelection();
  try {
    await runUploadRequests(entries, UPLOAD_CONCURRENCY, async (entry) => {
      entry.transfer = "uploading";
      entry.error = "";
      renderUploadProgress();
      try {
        const form = new FormData();
        form.append("file", entry.file);
        form.append("knowledge_base_id", entry.knowledgeBase);
        if (entry.documentId) form.append("document_id", entry.documentId);
        const task = await jsonRequest("/v1/documents", {
          method: "POST", body: form, signal: AbortSignal.timeout(10 * 60 * 1000),
        });
        setUploadTask(entry, task);
        entry.file = null;
        scheduleUploadPoll();
      } catch (error) {
        entry.transfer = "upload_failed";
        entry.error = error.name === "TimeoutError" ? "上传超时，请重试此文件。" : error.message;
        if (error.status >= 400 && error.status < 500 && ![401, 408, 429].includes(error.status)) entry.file = null;
      }
      renderUploadProgress();
    });
  } finally {
    state.uploading = false;
    renderUploadSelection();
    renderUploadProgress();
    loadDocuments();
  }
}

function upload(event) {
  event.preventDefault();
  if (state.uploading || !state.selectedFiles.length) return;
  const documentId = $("update-document-id").value.trim();
  if (documentId && state.selectedFiles.length > 1) return renderUploadSelection();
  const entries = state.selectedFiles.map((file) => ({
    file, filename: file.name, knowledgeBase: state.knowledgeBase, documentId, transfer: "waiting", task: null, error: "",
  }));
  state.uploads = entries.concat(state.uploads);
  state.selectedFiles = [];
  uploadNote("upload-selection-message", "");
  showError("");
  sendUploads(entries);
}

function locationLabel(location) {
  if (location.kind === "page") return `PDF 第 ${location.page} 页`;
  if (location.kind === "slide") return `PPT 第 ${location.slide} 张`;
  if (location.kind === "sheet_region") return `${location.sheet_name} · ${location.cell_range}`;
  if (location.body_index != null) return `Word 正文块 ${location.body_index + 1}`;
  return "原文结构定位";
}

function setContextOpen(open) {
  state.detailsOpen = open;
  const visible = document.body.classList.contains("search-view-active") && open;
  if (!visible && $("search-context").contains(document.activeElement)) $("context-toggle").focus();
  document.body.classList.toggle("details-open", open);
  $("search-context").hidden = !visible;
  $("context-backdrop").hidden = !visible || window.matchMedia("(min-width: 1280px)").matches;
  $("context-toggle").setAttribute("aria-expanded", String(visible));
}

function activeConversation() {
  return state.conversations.find((item) => item.id === state.activeConversation);
}

function selectedTurn() {
  return activeConversation()?.turns.find((item) => item.id === state.selectedTurn);
}

function selectedHit() {
  return selectedTurn()?.result?.results[state.selectedHit];
}

function validHistoryResult(result) {
  return result && typeof result === "object" && Array.isArray(result.results) &&
    (result.answer == null || typeof result.answer === "string") &&
    (result.model == null || typeof result.model === "string") &&
    (result.generation?.status !== "failed" || typeof result.generation.error?.message === "string") &&
    (result.warnings == null || (Array.isArray(result.warnings) && result.warnings.every((item) => typeof item === "string"))) &&
    (result.citations == null || (Array.isArray(result.citations) && result.citations.every((item) => item && Number.isInteger(item.number) && typeof item.chunk_id === "string"))) &&
    result.results.every((hit) => hit && Number.isFinite(hit.score) &&
      ["chunk_id", "document_id", "filename", "search_text", "source_uri", "preview_uri"].every((key) => typeof hit[key] === "string") &&
      Array.isArray(hit.section_path) && hit.section_path.every((item) => typeof item === "string") &&
      Array.isArray(hit.locations) && hit.locations.every((item) => item && typeof item === "object" && (item.bbox == null || (Array.isArray(item.bbox) && item.bbox.every(Number.isFinite)))) &&
      Array.isArray(hit.element_ids) && Array.isArray(hit.source_spans) && Array.isArray(hit.elements) &&
      (hit.retrieval_sources == null || (Array.isArray(hit.retrieval_sources) && hit.retrieval_sources.every((item) => ["vector", "bm25"].includes(item)))) &&
      hit.elements.every((item) => item && ["paragraph", "table", "image"].includes(item.type)));
}

function historyTurn(item) {
  if (!item || typeof item.id !== "string" || typeof item.query !== "string" || !item.query.trim()) return null;
  const result = validHistoryResult(item.result) ? item.result : null;
  const turn = {
    id: item.id, query: item.query, mode: item.mode === "answer" ? "answer" : "search",
    count: Number.isInteger(item.count) && item.count >= 1 && item.count <= 50 ? item.count : 5,
    type: ["paragraph", "table", "image"].includes(item.type) ? item.type : "",
    retrievalMethod: ["hybrid", "vector", "bm25"].includes(item.retrievalMethod) ? item.retrievalMethod : "hybrid",
    candidateCount: Number.isInteger(item.candidateCount) && item.candidateCount >= 1 && item.candidateCount <= 200 ? item.candidateCount : 50,
    rerank: typeof item.rerank === "boolean" ? item.rerank : Boolean(item.result?.rerank?.requested),
    status: result ? (item.status === "partial" ? "partial" : "complete") : "failed",
    elapsed: Number.isFinite(item.elapsed) && item.elapsed >= 0 ? item.elapsed : 0,
    result,
  };
  if (typeof item.error === "string" && item.error) turn.error = item.error;
  if (item.status === "pending") {
    turn.result = null;
    turn.status = "cancelled";
    turn.error = "刷新或关闭页面中断了等待，可点击重试本次提问。";
  } else if (!result && !turn.error) {
    turn.status = "stale";
    turn.error = "本次检索详情未能保存，可点击重试本次提问。";
  }
  return turn;
}

function restoreSearchHistory() {
  try {
    const raw = localStorage.getItem(HISTORY_KEY);
    if (!raw) return;
    if (raw.length > HISTORY_MAX_CHARS) throw new Error("History too large");
    const saved = JSON.parse(raw);
    if (saved?.version !== 1 || !Array.isArray(saved.conversations)) throw new Error("Invalid history version");
    const seen = new Set();
    state.conversations = saved.conversations.filter((item) => {
      if (!item || typeof item.id !== "string" || seen.has(item.id) || typeof item.title !== "string" || typeof item.knowledgeBase !== "string" || !Array.isArray(item.turns)) return false;
      seen.add(item.id);
      return true;
    }).slice(0, 20).map((item) => ({
      id: item.id, title: item.title.slice(0, 120), knowledgeBase: item.knowledgeBase,
      updatedAt: typeof item.updatedAt === "string" ? item.updatedAt : new Date().toISOString(),
      turns: item.turns.slice(-20).map(historyTurn).filter(Boolean),
    })).filter((item) => item.turns.length);
    const explicitBase = new URLSearchParams(location.search).get("kb");
    if (!explicitBase && typeof saved.knowledgeBase === "string") state.knowledgeBase = saved.knowledgeBase;
    const conversation = state.conversations.find((item) => item.id === saved.activeConversation && item.knowledgeBase === state.knowledgeBase);
    state.activeConversation = conversation?.id || null;
    const turn = conversation?.turns.find((item) => item.id === saved.selectedTurn) || conversation?.turns.at(-1);
    state.selectedTurn = turn?.id || null;
    const hitCount = turn?.result?.results.length || 0;
    state.selectedHit = hitCount ? (Number.isInteger(saved.selectedHit) && saved.selectedHit >= 0 && saved.selectedHit < hitCount ? saved.selectedHit : 0) : null;
  } catch {
    historyStorageWarning("本地检索记录暂时无法读取，新提问仍可正常使用。");
  }
}

function historyStorageWarning(message) {
  if (historyStorageWarned) return;
  historyStorageWarned = true;
  toast(message);
}

function trimHistorySnapshot(saved) {
  for (let index = saved.conversations.length - 1; index >= 0; index--) {
    const conversation = saved.conversations[index];
    if (conversation.turns.length > 1) { conversation.turns.shift(); return true; }
    if (saved.conversations.length > 1) { saved.conversations.splice(index, 1); return true; }
    const turn = conversation.turns[0];
    if (turn?.result) {
      turn.result = null;
      turn.status = "stale";
      turn.error = "本次结果超过本地保存容量，原问题已保留，可点击重试。";
      return true;
    }
  }
  return false;
}

function saveSearchHistory() {
  if (!state.health || state.health.accounts_enabled) return;
  const saved = {
    version: 1, knowledgeBase: state.knowledgeBase, activeConversation: state.activeConversation,
    selectedTurn: state.selectedTurn, selectedHit: state.selectedHit,
    conversations: state.conversations.slice(0, 20).map((item) => ({
      id: item.id, title: item.title, knowledgeBase: item.knowledgeBase, updatedAt: item.updatedAt,
      turns: item.turns.slice(-20).map(historyTurn).filter(Boolean),
    })),
  };
  while (true) {
    try {
      const text = JSON.stringify(saved);
      if (text.length > HISTORY_MAX_CHARS) {
        if (trimHistorySnapshot(saved)) continue;
        throw new Error("History exceeds local capacity");
      }
      localStorage.setItem(HISTORY_KEY, text);
      historyStorageWarned = false;
      return;
    } catch (error) {
      if ((error.name === "QuotaExceededError" || error.name === "NS_ERROR_DOM_QUOTA_REACHED") && trimHistorySnapshot(saved)) continue;
      historyStorageWarning("浏览器未能保存检索记录，刷新后可能无法保留，请检查本地存储空间和权限。");
      return;
    }
  }
}

function storedHistoryTurn(item) {
  const request = item.request;
  const turn = historyTurn({
    id: item.id, query: request.query, mode: request.mode, count: request.top_k,
    type: request.filters?.types?.[0], retrievalMethod: request.retrieval_method,
    candidateCount: request.candidate_k, rerank: request.rerank, elapsed: item.elapsed_seconds,
    status: isPartialSearch(item.result) ? "partial" : item.status, result: item.result, error: item.error,
  });
  if (item.status === "pending" || item.status === "cancelled") {
    turn.status = item.status;
    if (item.status === "pending") delete turn.error;
  }
  return turn;
}

async function loadAccountConversations(restore = false) {
  if (!state.user) return;
  const kb = state.knowledgeBase;
  const version = ++state.conversationVersion;
  const { items } = await jsonRequest("/v1/conversations?" + new URLSearchParams({ knowledge_base_id: kb }));
  if (version !== state.conversationVersion || kb !== state.knowledgeBase) return;
  state.conversations = items.map((item) => ({
    id: item.id, title: item.title, knowledgeBase: item.knowledge_base_id, updatedAt: item.updated_at,
    turnCount: item.turn_count, turns: [], saved: true,
  }));
  renderHistory();
  if (restore && state.conversations.length) await selectConversation(state.conversations[0]);
}

function conversationPath(id) {
  return "/v1/conversations/" + encodeURIComponent(id);
}

async function loadConversationTurns(item, version) {
  const saved = await jsonRequest(conversationPath(item.id));
  if (version !== state.conversationVersion || saved.knowledge_base_id !== state.knowledgeBase) return false;
  item.title = saved.title;
  item.updatedAt = saved.updated_at;
  item.turns = saved.turns.map(storedHistoryTurn).filter(Boolean);
  if (item.turns.some((turn) => turn.status === "pending")) {
    clearTimeout(state.conversationTimer);
    state.conversationTimer = setTimeout(async () => {
      if (version !== state.conversationVersion || state.activeConversation !== item.id) return;
      try {
        if (!(await loadConversationTurns(item, version))) return;
        if (state.selectedTurn === item.turns.at(-1)?.id) state.selectedHit ??= item.turns.at(-1).result?.results.length ? 0 : null;
        renderConversation();
        renderContext();
      } catch (error) { toast(error.message); }
    }, 2000);
  }
  return true;
}

async function selectConversation(item) {
  if (item.id === state.activeConversation) return;
  stopSearch();
  const version = ++state.conversationVersion;
  if (state.user && item.saved && !(await loadConversationTurns(item, version))) return;
  state.activeConversation = item.id;
  state.selectedTurn = item.turns.at(-1)?.id || null;
  state.selectedHit = item.turns.at(-1)?.result?.results.length ? 0 : null;
  saveSearchHistory();
  renderConversation();
  renderHistory();
  renderContext();
  scrollConversation();
}

function renderHistory() {
  const items = state.conversations.filter((item) => item.knowledgeBase === state.knowledgeBase);
  $("search-history").replaceChildren();
  $("history-count").textContent = items.length || "";
  for (const item of items) {
    const active = item.id === state.activeConversation;
    const row = node("div", "history-entry" + (active ? " active" : ""));
    const button = action("", () => selectConversation(item).catch((error) => toast(error.message)), "history-item");
    if (active) button.setAttribute("aria-current", "true");
    button.title = item.title;
    const metadata = node("small", "history-meta");
    const date = node("time", "", formatDate(item.updatedAt));
    date.dateTime = item.updatedAt;
    metadata.append(node("span", "", `${item.turnCount ?? item.turns.length} 次提问`), date);
    button.append(node("strong", "", item.title), metadata);
    const controls = node("div", "history-controls");
    for (const [mode, label, path] of [
      ["rename", "重命名", "M10.5 2.5l3 3L5 14H2v-3zM9 4l3 3"],
      ["delete", "删除对话", "M3 4.5h10M6 4.5V2.5h4v2M4 4.5l.5 9h7l.5-9M6.5 7v4M9.5 7v4"],
    ]) {
      const control = action("", () => openConversationAction(item.id, mode), "history-control" + (mode === "delete" ? " danger-text" : ""));
      control.title = label;
      control.setAttribute("aria-label", `${label}：${item.title}`);
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 16 16");
      svg.setAttribute("fill", "none");
      svg.setAttribute("stroke", "currentColor");
      svg.setAttribute("stroke-width", "1.3");
      svg.setAttribute("stroke-linecap", "round");
      svg.setAttribute("stroke-linejoin", "round");
      svg.setAttribute("aria-hidden", "true");
      const drawing = document.createElementNS("http://www.w3.org/2000/svg", "path");
      drawing.setAttribute("d", path);
      svg.append(drawing);
      control.append(svg);
      controls.append(control);
    }
    row.append(button, controls);
    $("search-history").append(row);
  }
  if (!items.length) $("search-history").append(node("p", "sidebar-placeholder", "发起提问后，在这里回看检索。"));
}

function renderConversationHeader() {
  const conversation = activeConversation();
  $("conversation-title").textContent = conversation?.title || "新的检索";
  $("conversation-title").title = conversation?.title || "新的检索";
  $("conversation-menu").hidden = !conversation;
  if (!conversation) $("conversation-menu").open = false;
}

function openConversationAction(id, mode) {
  const conversation = state.conversations.find((item) => item.id === id && item.knowledgeBase === state.knowledgeBase);
  if (!conversation || !["rename", "delete"].includes(mode)) return;
  state.conversationAction = { id, mode, knowledgeBase: conversation.knowledgeBase };
  $("conversation-menu").open = false;
  const rename = mode === "rename";
  $("conversation-dialog-title").textContent = rename ? "重命名对话" : "删除对话";
  $("conversation-dialog-description").textContent = rename ? "名称用于最近检索列表和当前对话标题。" :
    `删除「${conversation.title}」及其中 ${conversation.turnCount ?? conversation.turns.length} 次提问的问答记录。` +
    (id === state.activeConversation && state.pendingTurn ? "正在生成的回答将停止等待。" : "");
  $("conversation-name-field").hidden = !rename;
  $("conversation-name").required = rename;
  $("conversation-name").value = rename ? conversation.title.slice(0, 120) : "";
  $("conversation-edit-error").textContent = "";
  $("save-conversation").textContent = rename ? "保存名称" : "确认删除";
  $("save-conversation").className = rename ? "primary-button" : "danger-button";
  $("conversation-dialog").showModal();
  if (rename) $("conversation-name").focus();
}

async function applyConversationAction(event) {
  event.preventDefault();
  const operation = state.conversationAction;
  if (!operation) return;
  const conversation = state.conversations.find((item) => item.id === operation.id && item.knowledgeBase === operation.knowledgeBase);
  if (!conversation || operation.knowledgeBase !== state.knowledgeBase) {
    $("conversation-dialog").close();
    return toast("该对话已不存在或不属于当前知识库。");
  }
  const submit = $("save-conversation");
  if (submit.disabled) return;
  const renaming = operation.mode === "rename";
  const title = $("conversation-name").value.trim();
  if (renaming && (!title || title.length > 120)) {
    $("conversation-edit-error").textContent = "请填写 1 至 120 个字符的对话名称。";
    return;
  }
  let saved;
  if (state.user && conversation.saved) {
    submit.disabled = true;
    try {
      if (renaming) {
        saved = await jsonRequest(conversationPath(conversation.id), {
          method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title }),
        });
      } else {
        await request(conversationPath(conversation.id), { method: "DELETE" });
      }
    } catch (error) {
      $("conversation-edit-error").textContent = error.message;
      return;
    } finally {
      submit.disabled = false;
    }
  }
  const current = conversation.id === state.activeConversation;
  if (renaming) {
    conversation.title = title;
    conversation.updatedAt = saved?.updated_at || new Date().toISOString();
    renderConversationHeader();
  } else {
    if (current) stopSearch();
    state.conversations = state.conversations.filter((item) => item.id !== conversation.id);
    if (current) {
      state.conversationVersion += 1;
      state.activeConversation = null;
      state.selectedTurn = null;
      state.selectedHit = null;
      $("search-query").value = "";
      resizeComposer();
      renderConversation();
      renderContext();
    }
  }
  saveSearchHistory();
  renderHistory();
  $("conversation-dialog").close();
  toast(operation.mode === "rename" ? "对话名称已更新。" : "对话已删除。");
  if (operation.mode === "delete" && current) $("search-query").focus();
  else $("new-search-top").focus();
}

function setSearchBusy(busy) {
  $("search-button").disabled = busy;
  $("search-button").dataset.loading = String(busy);
  $("search-button").setAttribute("aria-label", busy ? "正在检索" : "发送问题");
  $("search-form").setAttribute("aria-busy", String(busy));
  $("stop-search").hidden = !busy;
}

function stopSearch() {
  if (!state.pendingTurn) return;
  const pending = state.pendingTurn;
  state.searchVersion += 1;
  state.searchController?.abort();
  if (pending.requestPath) request(pending.requestPath + "/pending", { method: "DELETE" }).catch(() => {});
  pending.status = "cancelled";
  pending.error = "已停止本次检索，可以重新提问。";
  state.pendingTurn = null;
  saveSearchHistory();
  setSearchBusy(false);
  renderConversation();
  renderContext();
}

function newSearch() {
  stopSearch();
  state.conversationVersion += 1;
  state.activeConversation = null;
  state.selectedTurn = null;
  state.selectedHit = null;
  saveSearchHistory();
  $("search-query").value = "";
  resizeComposer();
  renderConversation();
  renderHistory();
  renderContext();
  if (location.hash !== "#search") location.hash = "search";
  $("search-query").focus();
}

function scrollConversation() {
  requestAnimationFrame(() => { $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight; });
}

function resizeComposer() {
  const input = $("search-query");
  input.style.height = "auto";
  input.style.height = Math.min(Math.max(input.scrollHeight, 44), 160) + "px";
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast("已复制。"); }
  catch { toast("复制未完成，请选中文字后复制。"); }
}

function selectSource(turn, index, open = true) {
  if (!turn.result?.results[index]) return;
  state.selectedTurn = turn.id;
  state.selectedHit = index;
  saveSearchHistory();
  renderContext();
  document.querySelectorAll("[data-hit-key]").forEach((button) => {
    const selected = button.dataset.hitKey === `${turn.id}:${index}`;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  });
  if (open) {
    setContextOpen(true);
    requestAnimationFrame(() => $("selected-source").scrollIntoView({ block: "nearest" }));
  }
}

function appendInline(parent, text, turn) {
  // Build nodes rather than inserting model output as HTML.
  const pattern = /`([^`]+)`|!\[[^\]\n]*\]\([^\)\n]*\)|\*\*([^*]+)\*\*|\[(\d+)\]/g;
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(document.createTextNode(text.slice(offset, match.index)));
    if (match[1] !== undefined) parent.append(node("code", "", match[1]));
    else if (match[0].startsWith("![")) parent.append(document.createTextNode("（文档原图见下方图片区域。）"));
    else if (match[2] !== undefined) {
      const strong = node("strong");
      appendInline(strong, match[2], turn);
      parent.append(strong);
    } else {
      const citation = turn.result?.citations?.find((item) => item.number === Number(match[3]));
      const index = citation ? turn.result.results.findIndex((item) => item.chunk_id === citation.chunk_id) : -1;
      if (index < 0) parent.append(document.createTextNode(match[0]));
      else {
        const button = action(match[3], () => selectSource(turn, index), "inline-citation");
        button.setAttribute("aria-label", `查看引用 ${match[3]} 的来源`);
        parent.append(button);
      }
    }
    offset = match.index + match[0].length;
  }
  parent.append(document.createTextNode(text.slice(offset)));
}

const ANSWER_LIST_ITEM = /^(?<indent>[ \t]*)(?<marker>[-*+]|\d{1,9}[.)])[ \t]+/;

function appendMarkdownList(parent, lines, index, turn, first) {
  const marker = first.groups.marker.at(-1);
  const ordered = marker === "." || marker === ")";
  const list = node(ordered ? "ol" : "ul");
  if (ordered) list.start = Number(first.groups.marker.slice(0, -1));

  let match = first;
  while (match?.groups.indent === first.groups.indent && match.groups.marker.endsWith(marker)) {
    const width = match[0].length;
    const body = [lines[index++].slice(width)];
    // Indented blocks belong inside this item. Blank lines can separate items of the same list.
    while (index < lines.length) {
      const line = lines[index];
      if (line.trim() && line.search(/\S/) < width) break;
      body.push(lines[index++].slice(width));
    }
    const item = node("li");
    appendMarkdownBlocks(item, body, turn);
    list.append(item);
    match = lines[index]?.match(ANSWER_LIST_ITEM);
  }
  parent.append(list);
  return index;
}

function appendMarkdownBlocks(parent, lines, turn) {
  const tableCells = (line) => line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
  const tableRule = (line) => line.includes("|") && tableCells(line).every((cell) => /^:?-{3,}:?$/.test(cell));
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    if (!line.trim()) { i += 1; continue; }
    const listItem = line.match(ANSWER_LIST_ITEM);
    if (line.trim().startsWith("```")) {
      const language = line.trim().slice(3);
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) codeLines.push(lines[i++]);
      i += 1;
      const block = node("div", "answer-code");
      const header = node("div");
      header.append(node("span", "", language || "代码"), action("复制", () => copyText(codeLines.join("\n"))));
      const pre = node("pre");
      pre.append(node("code", "", codeLines.join("\n")));
      block.append(header, pre);
      parent.append(block);
    } else if (i + 1 < lines.length && tableRule(lines[i + 1])) {
      const wrapper = node("div", "markdown-table");
      const table = node("table");
      const header = node("thead");
      const row = node("tr");
      for (const text of tableCells(line)) { const cell = node("th"); cell.scope = "col"; appendInline(cell, text, turn); row.append(cell); }
      header.append(row);
      const body = node("tbody");
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        const row = node("tr");
        for (const text of tableCells(lines[i++])) { const cell = node("td"); appendInline(cell, text, turn); row.append(cell); }
        body.append(row);
      }
      table.append(header, body);
      wrapper.append(table);
      parent.append(wrapper);
    } else if (/^#{1,4}\s+/.test(line)) {
      const heading = node("h" + Math.min(line.match(/^#+/)[0].length + 1, 4));
      appendInline(heading, line.replace(/^#+\s+/, ""), turn);
      parent.append(heading);
      i += 1;
    } else if (listItem) {
      i = appendMarkdownList(parent, lines, i, turn, listItem);
    } else {
      const paragraph = node("p");
      const body = [line];
      i += 1;
      while (i < lines.length && lines[i].trim() && !/^(?:#{1,4}\s|\s*```)/.test(lines[i])
        && !ANSWER_LIST_ITEM.test(lines[i]) && !(i + 1 < lines.length && tableRule(lines[i + 1]))) {
        body.push(lines[i++]);
      }
      appendInline(paragraph, body.join("\n"), turn);
      parent.append(paragraph);
    }
  }
}

function markdownContent(text, turn) {
  const root = node("div", "assistant-answer");
  appendMarkdownBlocks(root, text.replace(/\r\n/g, "\n").split("\n"), turn);
  return root;
}

function retrievalLabel(method) {
  return { hybrid: "混合检索", vector: "向量检索", bm25: "BM25 关键词" }[method] || "知识库检索";
}

function hitScore(hit) {
  const score = Number(hit.score);
  if (hit.score_method === "rerank") return ["重排分", score.toPrecision(4)];
  if (hit.score_method === "bm25") return ["BM25 分", score.toPrecision(4)];
  if (hit.score_method === "rrf_k60") return ["融合分", score.toFixed(4)];
  if (hit.score_method === "cosine") return ["向量分", score.toFixed(3)];
  return ["相关度", score.toFixed(3)];
}

function clearAnswerImages() {
  state.answerImageVersion += 1;
  state.answerImageController?.abort();
  state.answerImageController = new AbortController();
  for (const url of state.answerImageUrls) URL.revokeObjectURL(url);
  state.answerImageUrls = [];
  state.answerImageLoads = new Map();
}

function originalImages(turn) {
  const manifest = Array.isArray(turn.result?.images) ? turn.result.images : null;
  const found = [];
  const seen = new Set();
  for (const [hitIndex, hit] of (turn.result?.results || []).entries()) {
    for (const element of hit.elements || []) {
      const payload = element.payload;
      if (element.type !== "image" || !payload || !/^[a-zA-Z0-9_-]+$/.test(payload.asset_id || "")) continue;
      const uri = `/v1/assets/${payload.asset_id}`;
      if (payload.image_uri !== uri || seen.has(payload.asset_id)) continue;
      const metadata = manifest?.find((item) => item && item.asset_id === payload.asset_id && item.element_id === element.id && item.chunk_id === hit.chunk_id && item.image_uri === uri);
      if (manifest && !metadata) continue;
      seen.add(payload.asset_id);
      found.push({ uri, assetId: payload.asset_id, hitIndex, number: hitIndex + 1,
        filename: metadata?.filename || "", sourceFilename: hit.filename, section: hit.section_path.join(" / "),
        caption: metadata?.caption || payload.alt_text || payload.vlm_caption || "文档原图" });
    }
  }
  return found;
}

function answerImageResource(uri) {
  if (!state.answerImageLoads.has(uri)) {
    const version = state.answerImageVersion;
    const signal = AbortSignal.any([state.answerImageController.signal, AbortSignal.timeout(15000)]);
    state.answerImageLoads.set(uri, request(uri, { signal }).then((response) => response.blob()).then((blob) => {
      if (version !== state.answerImageVersion) return null;
      const type = blob.type.split(";")[0];
      if (!["image/png", "image/jpeg", "image/webp", "image/gif"].includes(type)) throw new Error("当前图片格式不支持浏览器预览，可下载后查看。");
      const url = URL.createObjectURL(blob);
      state.answerImageUrls.push(url);
      return { url, type };
    }));
  }
  return state.answerImageLoads.get(uri);
}

function originalImageCard(image, turn) {
  const version = state.answerImageVersion;
  const card = node("figure", "original-image-card");
  const link = node("a", "original-image-link");
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.setAttribute("aria-label", `查看资料 ${image.number} 的原图`);
  const picture = node("img");
  picture.alt = image.caption;
  picture.hidden = true;
  const status = node("p", "original-image-status", "正在加载文档原图…");
  link.append(picture, status);
  const caption = node("figcaption");
  caption.append(node("strong", "", `[${image.number}] ${image.sourceFilename}`), node("span", "original-image-section", image.section), node("p", "original-image-description", image.caption));
  const controls = node("div", "original-image-actions");
  controls.append(action("来源详情", () => selectSource(turn, image.hitIndex)), action("下载图片", () => download(image.uri, image.downloadName || image.filename || image.assetId)));
  const retry = action("重新加载", () => { state.answerImageLoads.delete(image.uri); load(); });
  retry.hidden = true;
  controls.append(retry);
  caption.append(controls);
  card.append(link, caption);
  picture.addEventListener("error", () => {
    if (version !== state.answerImageVersion) return;
    picture.hidden = true;
    picture.removeAttribute("src");
    link.removeAttribute("href");
    status.textContent = "图片解码失败，可下载图片或查看来源。";
    status.hidden = false;
    retry.hidden = false;
  });
  async function load() {
    retry.hidden = true;
    status.hidden = false;
    status.textContent = "正在加载文档原图…";
    try {
      const resource = await answerImageResource(image.uri);
      if (version !== state.answerImageVersion || !resource) return;
      image.downloadName = image.filename || `${image.assetId}.${({ "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" })[resource.type]}`;
      picture.src = resource.url;
      picture.hidden = false;
      link.href = resource.url;
      status.hidden = true;
    } catch (error) {
      if (version !== state.answerImageVersion) return;
      status.textContent = error.status === 404 ? "图片不存在或已删除，请重新检索。" : error.status === 401 ? "请填写服务访问凭证后重新加载图片。" : error.message || "图片读取失败，可重新加载或查看来源。";
      retry.hidden = false;
    }
  }
  load();
  return card;
}

function originalImageGallery(turn) {
  const version = state.answerImageVersion;
  const images = originalImages(turn);
  if (!images.length) return null;
  const gallery = node("section", "original-image-gallery");
  const imagesNeedVerification = turn.mode === "answer" && turn.result?.generation?.status === "failed";
  const label = imagesNeedVerification ? "候选原图（待核验）" : "文档原图";
  gallery.setAttribute("aria-label", label);
  const heading = node("div", "original-images-heading");
  heading.append(node("h3", "", `${label} · ${images.length} 张`), node("span", "", "点击图片查看原图"));
  const grid = node("div", "original-images-grid");
  for (const image of images.slice(0, 3)) grid.append(originalImageCard(image, turn));
  gallery.append(heading, grid);
  if (images.length > 3) {
    const more = node("details", "original-images-more");
    more.append(node("summary", "", `展开其余 ${images.length - 3} 张原图`));
    more.addEventListener("toggle", () => {
      if (version !== state.answerImageVersion || !more.open || more.dataset.loaded) return;
      more.dataset.loaded = "true";
      const rest = node("div", "original-images-grid");
      for (const image of images.slice(3)) rest.append(originalImageCard(image, turn));
      more.append(rest);
    });
    gallery.append(more);
  }
  return gallery;
}

function renderConversation() {
  clearAnswerImages();
  const conversation = activeConversation();
  renderConversationHeader();
  $("search-empty").hidden = Boolean(conversation?.turns.length);
  $("conversation-messages").replaceChildren();
  for (const turn of conversation?.turns || []) {
    const article = node("article", "conversation-turn");
    const question = node("div", "user-message");
    question.append(node("p", "", turn.query));
    const assistant = node("div", "assistant-message");
    const heading = node("div", "assistant-heading");
    heading.append(node("span", "assistant-avatar", "K"), node("strong", "", turn.mode === "answer" ? "资料回答" : "检索结果"));
    if (turn.result) heading.append(node("small", "", `${turn.result.model?.replace(/^Qwen\//, "") || "知识库检索"} · ${turn.elapsed.toFixed(1)}s`));
    assistant.append(heading);
    if (turn.status === "pending") {
      const pending = node("div", "pending-message");
      pending.append(node("span", "pending-dot"), node("span", "", turn.mode === "answer" ? "正在检索资料、生成并核验回答…" : "正在检索相关资料…"));
      assistant.append(pending);
    } else if (turn.error) {
      assistant.append(node("p", "turn-error", turn.error));
      assistant.append(action("重试本次提问", () => search({ preventDefault() {} }, turn), "text-button retry-search"));
      assistant.append(action("重新填写问题", () => { $("search-query").value = turn.query; resizeComposer(); $("search-query").focus(); }, "text-button retry-question"));
    } else if (turn.result) {
      const result = turn.result;
      for (const warning of result.warnings || []) {
        if (warning !== "已根据引用资料修正回答。") assistant.append(node("p", "turn-warning", warning));
      }
      if (result.rerank?.status === "failed") assistant.append(action("重试重排", () => search({ preventDefault() {} }, turn), "text-button retry-search"));
      if (result.generation?.status === "failed") {
        const notice = node("div", "turn-warning");
        notice.setAttribute("role", "status");
        notice.append(node("p", "", `${result.generation.error.message} 已保留检索片段，可查看原文或重试回答。`));
        notice.append(action("重试回答", () => search({ preventDefault() {} }, turn), "text-button retry-search"));
        assistant.append(notice);
      }
      if (result.answer) assistant.append(markdownContent(result.answer, turn));
      const gallery = originalImageGallery(turn);
      if (gallery) assistant.append(gallery);
      if (!result.results.length) assistant.append(node("p", "turn-empty", "没有找到相关片段。请确认文档已入库，或换一种描述。"));
      const sources = node("div", "answer-sources");
      for (const citation of result.citations || []) {
        const index = result.results.findIndex((hit) => hit.chunk_id === citation.chunk_id);
        if (index < 0) continue;
        const button = action("", () => selectSource(turn, index), "answer-source");
        button.append(node("b", "", `[${citation.number}]`), node("span", "", result.results[index].filename));
        sources.append(button);
      }
      if (sources.children.length) assistant.append(sources);
      if (result.results.length) {
        const details = node("details", "turn-snippets");
        details.open = !result.answer;
        details.append(node("summary", "", `相关片段 · ${result.results.length} 条`));
        const list = node("div", "turn-snippets-list");
        result.results.forEach((hit, index) => {
          const button = action("", () => selectSource(turn, index), "snippet-button");
          button.dataset.hitKey = `${turn.id}:${index}`;
          const selected = state.selectedTurn === turn.id && state.selectedHit === index;
          button.classList.toggle("selected", selected);
          button.setAttribute("aria-pressed", String(selected));
          const title = node("div", "snippet-heading");
          title.append(node("b", "", String(index + 1).padStart(2, "0")), node("strong", "", hit.filename), node("small", "", hitScore(hit).join(" ")));
          const excerpt = hit.search_text.includes("\n") ? hit.search_text.slice(hit.search_text.indexOf("\n") + 1) : hit.search_text;
          button.append(title, node("p", "snippet-path", hit.section_path.join(" / ")), node("p", "snippet-excerpt", excerpt), node("p", "snippet-note", "查看来源详情 →"));
          list.append(button);
        });
        details.append(list);
        assistant.append(details);
      }
      const footer = node("div", "turn-footer");
      if (result.answer) footer.append(action("复制回答", () => copyText(result.answer)));
      footer.append(action("查看检索详情", () => {
        state.selectedTurn = turn.id;
        state.selectedHit = result.results.length ? 0 : null;
        saveSearchHistory();
        renderContext();
        setContextOpen(true);
      }), node("span", "", `${new Set(result.results.map((hit) => hit.document_id)).size} 份来源文档`));
      assistant.append(footer);
    }
    article.append(question, assistant);
    $("conversation-messages").append(article);
  }
}

function renderSearchImageDiagnostics(turn) {
  const diagnostics = turn?.result?.image_diagnostics;
  const panel = $("context-image-diagnostics");
  const body = $("context-image-diagnostic-body");
  body.replaceChildren();
  if (panel.dataset.turn !== turn?.id) panel.open = false;
  panel.dataset.turn = turn?.id || "";
  if (diagnostics?.triggered === true && typeof diagnostics.primary_code === "string") {
    body.append(node("code", "", diagnostics.primary_code));
    const documents = diagnostics.matched_documents?.documents_with_abnormal_images;
    if (Array.isArray(documents) && documents.length) {
      const list = node("ul");
      for (const item of documents) {
        if (typeof item?.filename === "string" && Number.isInteger(item.abnormal_total)) {
          list.append(node("li", "", `${item.filename} · ${item.abnormal_total} 张图片异常`));
        }
      }
      if (list.children.length) body.append(list);
    }
    if (diagnostics.primary_code === "IMAGES_FILTERED_BY_RERANK" && turn.type !== "image") {
      const retry = action("仅筛图片重试", () => search({ preventDefault() {} }, { ...turn, type: "image" }));
      retry.disabled = Boolean(state.pendingTurn);
      body.append(retry);
    }
  } else if (Array.isArray(diagnostics?.skipped)) {
    const messages = new Set(diagnostics.skipped.map((item) => item?.error_message).filter((message) => typeof message === "string" && message));
    if (messages.size) body.append(node("p", "", [...messages].join(" ")));
  }
  panel.hidden = !body.children.length;
}

function renderContext() {
  const turn = selectedTurn();
  const hits = turn?.result?.results || [];
  $("context-result-count").textContent = turn?.status === "pending" ? "处理中" : turn?.error ? "未完成" : turn?.result ? `${hits.length} 个片段` + (turn.result.generation?.status === "failed" ? " · 回答待重试" : turn.result.rerank?.status === "failed" ? " · 重排待重试" : turn.result.retrieval?.degraded ? " · 关键词检索" : "") : "尚未提问";
  $("context-query").textContent = turn?.query || "发起提问后，查看命中片段和原文位置。";
  const labels = { paragraph: "文字段落", table: "表格", image: "图片" };
  const retrieval = turn?.result?.retrieval;
  $("context-result-meta").textContent = turn ? `${turn.mode === "answer" ? "带引用的回答" : "原文检索"} · ${retrievalLabel(turn.result?.retrieval_method || turn.retrievalMethod)} · 请求 ${turn.count} 条 · ${labels[turn.type] || "全部类型"}` + (retrieval ? ` · 向量候选 ${retrieval.vector_candidates} / BM25 候选 ${retrieval.bm25_candidates}` : "") + (turn.elapsed != null ? ` · ${turn.elapsed.toFixed(1)}s` : "") : "";
  const rerank = turn?.result?.rerank;
  if (rerank?.applied) $("context-result-meta").textContent += ` · 重排 ${rerank.input_candidates} 个候选 / ${(rerank.elapsed_ms / 1000).toFixed(2)}s`;
  else if (rerank?.status === "failed") $("context-result-meta").textContent += " · 重排失败，保留召回排序";
  else if (rerank?.status === "disabled") $("context-result-meta").textContent += " · 重排已关闭";
  const verificationLabels = { supported: "原文核验完成", revised: "已按原文修正", insufficient: "原文证据不足", failed: "原文核验失败" };
  const verificationLabel = verificationLabels[turn?.result?.verification?.status];
  if (verificationLabel) $("context-result-meta").textContent += ` · ${verificationLabel}`;
  renderSearchImageDiagnostics(turn);
  $("context-sources").replaceChildren();
  hits.forEach((hit, index) => {
    const button = action("", () => selectSource(turn, index), "context-source" + (index === state.selectedHit ? " selected" : ""));
    button.setAttribute("aria-pressed", String(index === state.selectedHit));
    const text = node("span");
    text.append(node("strong", "", hit.filename), node("small", "", `${[...new Set(hit.locations.map(locationLabel))].join(" · ")} · ${hitScore(hit).join(" ")}`));
    button.append(node("b", "", String(index + 1)), text);
    $("context-sources").append(button);
  });
  const hit = selectedHit();
  $("selected-source").hidden = !hit;
  if (!hit) return;
  $("source-number").textContent = `片段 ${state.selectedHit + 1}`;
  $("source-filename").textContent = hit.filename;
  $("source-section").textContent = hit.section_path.join(" / ") || "文档正文";
  $("source-metadata").replaceChildren();
  const metadata = [["文档版本", `v${hit.document_version}`], ["内容类型", [...new Set(hit.elements.map((item) => labels[item.type]))].join("、")], hitScore(hit)];
  if (hit.rerank_rank != null) metadata.push(["重排位次", `第 ${hit.rerank_rank} 位`], ["重排前位次", `第 ${hit.retrieval_rank} 位`]);
  if (hit.rerank_score != null && hit.retrieval_score != null) metadata.push(["召回原始分", hitScore({ score: hit.retrieval_score, score_method: hit.retrieval_score_method }).join(" ")]);
  if (hit.retrieval_sources?.length) metadata.push(["召回来源", hit.retrieval_sources.map((source) => `${source === "vector" ? "向量" : "BM25"} 第 ${hit.retrieval_ranks?.[source] ?? "—"} 位`).join("、")]);
  if (hit.vector_score != null) metadata.push(["向量原始分", Number(hit.vector_score).toFixed(4)]);
  if (hit.bm25_score != null) metadata.push(["BM25 原始分", Number(hit.bm25_score).toPrecision(4)]);
  metadata.push(["文档 ID", hit.document_id], ["分块 ID", hit.chunk_id]);
  for (const [label, value] of metadata) {
    $("source-metadata").append(node("dt", "", label), node("dd", "", value));
  }
  $("source-locations").replaceChildren();
  const locations = [...new Map(hit.locations.map((item) => [JSON.stringify(item), item])).values()];
  for (const location of locations.slice(0, 8)) {
    const block = node("div", "source-location");
    block.append(node("strong", "", locationLabel(location)));
    if (location.bbox) {
      block.append(node("span", "", `BBox [${location.bbox.map((value) => Math.round(value * 100) / 100).join(", ")}]`));
      if (location.coordinate_system) block.append(node("span", "", location.coordinate_system));
      if (location.canvas_width != null && location.canvas_height != null) block.append(node("span", "", `画布 ${location.canvas_width} × ${location.canvas_height}`));
    } else if (location.xml_path) block.append(node("span", "", location.xml_path));
    else block.append(node("span", "", "使用文档原生结构定位"));
    $("source-locations").append(block);
  }
  if (locations.length > 8) $("source-locations").append(node("p", "context-note", `另有 ${locations.length - 8} 个位置，可在原文预览中查看。`));
  $("source-text").textContent = hit.search_text;
  $("source-spans").textContent = JSON.stringify({ element_ids: hit.element_ids, source_spans: hit.source_spans, locations: hit.locations }, null, 2);
}

function isPartialSearch(result) {
  return result?.generation?.status === "failed" || result?.retrieval?.degraded || result?.rerank?.status === "failed";
}

async function search(event, previousTurn = null) {
  event.preventDefault();
  const query = previousTurn?.query || $("search-query").value.trim();
  if (!query || state.pendingTurn) return $("search-query").focus();
  const countInput = $("search-count");
  const count = previousTurn ? Math.min(previousTurn.count, Number(countInput.max)) : countInput.valueAsNumber;
  state.conversationVersion += 1;
  let conversation = activeConversation();
  if (!conversation) {
    conversation = { id: crypto.randomUUID(), title: query.slice(0, 120), knowledgeBase: state.knowledgeBase, turns: [], updatedAt: new Date().toISOString() };
    state.conversations.unshift(conversation);
    // Bound both in-memory and persisted history.
    state.conversations = state.conversations.slice(0, 20);
    state.activeConversation = conversation.id;
  }
  const turn = {
    id: crypto.randomUUID(), query, mode: previousTurn?.mode ?? $("search-mode").value, count,
    type: previousTurn?.type ?? $("search-type").value,
    retrievalMethod: previousTurn?.retrievalMethod ?? $("retrieval-method").value,
    candidateCount: previousTurn?.candidateCount ?? Number($("candidate-count").value),
    rerank: previousTurn?.rerank ?? Boolean($("search-rerank").checked),
    status: "pending", result: null,
  };
  conversation.turns.push(turn);
  conversation.turns = conversation.turns.slice(-20);
  if (conversation.turnCount !== undefined) conversation.turnCount += 1;
  conversation.updatedAt = new Date().toISOString();
  state.conversations = [conversation, ...state.conversations.filter((item) => item.id !== conversation.id)];
  state.pendingTurn = turn;
  state.selectedTurn = turn.id;
  state.selectedHit = null;
  saveSearchHistory();
  const version = ++state.searchVersion;
  state.searchController = new AbortController();
  const knowledgeBase = state.knowledgeBase;
  const started = performance.now();
  setSearchBusy(true);
  if (!previousTurn) $("search-query").value = "";
  resizeComposer();
  showError("");
  renderConversation();
  renderHistory();
  renderContext();
  scrollConversation();
  try {
    const signal = AbortSignal.any([state.searchController.signal, AbortSignal.timeout(90000)]);
    let path = "/v1/search";
    if (state.user) {
      if (!conversation.saved) {
        await jsonRequest("/v1/conversations", {
          method: "POST", headers: { "Content-Type": "application/json" }, signal,
          body: JSON.stringify({ id: conversation.id, knowledge_base_id: knowledgeBase, title: conversation.title }),
        });
        conversation.saved = true;
      }
      if (version !== state.searchVersion) return;
      path = conversationPath(conversation.id) + "/turns/" + turn.id;
      turn.requestPath = path;
    }
    const result = await jsonRequest(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      signal,
      body: JSON.stringify({ knowledge_base_id: knowledgeBase, query, top_k: turn.count,
        mode: turn.mode, retrieval_method: turn.retrievalMethod, candidate_k: turn.candidateCount,
        rerank: turn.rerank,
        filters: { types: turn.type ? [turn.type] : [] } }),
    });
    if (version !== state.searchVersion || knowledgeBase !== state.knowledgeBase) return;
    turn.result = result;
    turn.status = isPartialSearch(result) ? "partial" : "complete";
    state.selectedTurn = turn.id;
    state.selectedHit = result.results.length ? 0 : null;
    if (result.model) $("context-generation").textContent = result.model;
  } catch (error) {
    if (version !== state.searchVersion) return;
    turn.status = "failed";
    turn.error = error.name === "TimeoutError" ? "本次检索等待超时，请稍后重试。" : error.message || "检索失败，请稍后重试。";
  } finally {
    if (version === state.searchVersion) {
      turn.elapsed = (performance.now() - started) / 1000;
      state.pendingTurn = null;
      saveSearchHistory();
      setSearchBusy(false);
      renderConversation();
      renderHistory();
      renderContext();
      scrollConversation();
    }
  }
}

async function download(path, filename) {
  try {
    const response = await request(path);
    const url = URL.createObjectURL(await response.blob());
    const link = node("a");
    link.href = url;
    link.download = filename || "document";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  } catch (error) {
    toast(error.message);
  }
}

function clearInspector(unloadFrame = true) {
  state.inspectorController?.abort();
  state.inspectorController = null;
  if (unloadFrame && state.inspectorUrl) {
    $("preview-frame").src = "about:blank";
    URL.revokeObjectURL(state.inspectorUrl);
    state.inspectorUrl = null;
  }
  $("preview-frame").hidden = true;
  $("inspector-images").hidden = true;
  $("inspector-code").hidden = true;
}

function imageRetryAction(label, documentId, assetIds = [], blocked = false) {
  const button = action(label, () => retryDocumentImages(documentId, assetIds, button));
  button.dataset.imageRetryDocument = documentId;
  button.dataset.imageRetryBlocked = String(blocked);
  button.disabled = blocked || state.imageRetries.has(documentId);
  return button;
}

function setImageRetryBusy(documentId, busy) {
  if (busy) state.imageRetries.add(documentId);
  else state.imageRetries.delete(documentId);
  for (const button of document.querySelectorAll("button[data-image-retry-document]")) {
    if (button.dataset.imageRetryDocument === documentId) button.disabled = busy || button.dataset.imageRetryBlocked === "true";
  }
}

function imageRetryInspectorTab(documentId) {
  const context = state.inspectorContext;
  if (!$("inspector").open || !context?.is_active || context.document_id !== documentId) return null;
  return $("inspector-tabs").querySelector('[aria-selected="true"]')?.dataset.tab;
}

function showImageRetryNotice(documentId, message, failed = false) {
  if (!imageRetryInspectorTab(documentId)) return false;
  const notice = $("inspector-image-retry-note");
  notice.textContent = message;
  notice.classList.toggle("error", failed);
  notice.hidden = false;
  return true;
}

async function retryDocumentImages(documentId, assetIds = null, button = null) {
  if (state.imageRetries.has(documentId)) return;
  const path = `/v1/documents/${encodeURIComponent(documentId)}/images/retry`;
  const label = button?.textContent;
  setImageRetryBusy(documentId, true);
  if (button) button.textContent = "正在重试…";
  showImageRetryNotice(documentId, "图片处理中，完成后会自动刷新。");
  let result;
  try {
    if (assetIds !== null) {
      try {
        result = await jsonRequest(path, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ asset_ids: assetIds }), signal: new AbortController().signal,
        });
      } catch (error) {
        if (error.code !== "IMAGE_RETRY_IN_PROGRESS") throw error;
      }
    }
    if (!result) {
      while ((await jsonRequest(path, { signal: AbortSignal.timeout(10000) })).in_progress) {
        await new Promise((resolve) => setTimeout(resolve, 3000));
      }
    }
  } catch (error) {
    if (!showImageRetryNotice(documentId, error.message, true)) toast(error.message);
    return;
  } finally {
    setImageRetryBusy(documentId, false);
    if (button) button.textContent = label;
  }
  let message = "本次图片处理已结束。";
  if (result) {
    message = result.retried ? `重试 ${result.retried} 张，成功 ${result.succeeded} 张，仍异常 ${result.still_failed} 张。` : "当前批次没有可重试的图片。";
  }
  if (!showImageRetryNotice(documentId, message)) toast(message);
  loadDocuments(false);
  const tab = imageRetryInspectorTab(documentId);
  if (tab) {
    state.inspectorPreview = null;
    if (["images", "preview", "json", "markdown"].includes(tab)) await showInspectorTab(tab, { keepImageList: true });
  }
}

function renderImageDiagnostics(data) {
  const section = $("inspector-images");
  const heading = node("div", "image-diagnostics-heading");
  const summary = data.image_vision;
  heading.append(node("strong", "", summary.total ? `${summary.total} 张图片` : "本批次没有图片元素"));
  if (summary.abnormal) heading.append(node("span", "status-pill image-warning", `图片异常 ${summary.abnormal}/${summary.total}`));
  if (data.is_active && data.items.some((item) => item.retryable)) {
    heading.append(imageRetryAction("重试全部可重试图片", data.document_id));
  }
  const labels = { completed: "处理完成", failed: "识别失败", low_quality: "模型空输出", limit_reached: "超出识别上限",
    unsupported_image: "无法展示", not_configured: "视觉模型未配置" };
  const facts = { blank_or_solid: "纯色或空白图", blurry_or_unreadable: "原图模糊" };
  const list = node("ul", "image-diagnostics-list");
  data.items.forEach((item, index) => {
    const row = node("li");
    const badges = node("div", "image-diagnostics-row");
    const locations = item.locations.map(locationLabel).join(" · ");
    badges.append(node("strong", "", locations ? `图片 ${index + 1} · ${locations}` : `图片 ${index + 1}`));
    const style = item.status !== "completed" ? " image-warning" : facts[item.source_fact] ? "" : " indexed";
    badges.append(node("span", "status-pill" + style, labels[item.status] || item.status));
    if (facts[item.source_fact]) badges.append(node("span", "status-pill", facts[item.source_fact]));
    if (item.retryable && data.is_active) badges.append(imageRetryAction("重试此图", data.document_id, [item.asset_id]));
    row.append(badges);
    if (item.error_code) row.append(node("p", "image-diagnostic-error", `${item.error_code} · ${item.error_message}`));
    if (item.vlm_caption) {
      const caption = node("p", "image-caption-text", item.vlm_caption);
      const characters = Array.from(item.vlm_caption);
      if (characters.length > 240) {
        const preview = node("p", "image-caption-preview", characters.slice(0, 240).join("") + "…");
        const details = node("details", "image-caption-details");
        details.append(node("summary", "", "完整描述"), caption);
        row.append(preview, details);
      } else row.append(caption);
    }
    list.append(row);
  });
  section.replaceChildren(heading, list);
  section.hidden = false;
}

function imageDataURL(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error("图片内容读取失败。"));
    reader.readAsDataURL(blob);
  });
}

async function loadInspectorPreview(context, signal) {
  const [path, anchor] = (context.preview_uri || context.outputs.preview).split("#");
  const response = await request(path, { signal });
  const source = new DOMParser().parseFromString(await response.text(), "text/html");
  source.querySelectorAll("script,iframe,object,embed,base,link,meta[http-equiv]").forEach((item) => item.remove());
  const pages = [...source.querySelectorAll("article.preview-page")];
  if (!pages.length) {
    // A saved preview without a parse snapshot can still be read as continuous text.
    source.body.querySelector("h1")?.remove();
    const reading = source.createElement("div");
    reading.className = "page-content";
    reading.append(...source.body.children);
    source.body.append(reading);
    pages.push(source.body);
  }
  const target = anchor && source.getElementById(anchor);
  const hitPage = target ? pages.indexOf(target.closest(".preview-page") || source.body) : -1;
  const hits = new Set(context.element_ids || []);
  if (anchor) hits.add(anchor);
  return { source, pages, anchor, hits, hitPage, index: Math.max(0, hitPage),
    mode: target && !target.closest(".page-canvas") ? "reading" : "original" };
}

function updatePreviewToolbar(preview, hasCanvas) {
  $("preview-toolbar").hidden = !hasCanvas && preview.pages.length < 2 && preview.hitPage < 0;
  $("preview-modes").hidden = !hasCanvas;
  $("preview-original").setAttribute("aria-pressed", String(preview.mode === "original"));
  $("preview-reading").setAttribute("aria-pressed", String(preview.mode === "reading"));
  $("preview-pager").hidden = preview.pages.length < 2;
  $("preview-page").value = String(preview.index);
  $("preview-total").textContent = "/ " + preview.pages.length;
  $("preview-prev").disabled = preview.index === 0;
  $("preview-next").disabled = preview.index === preview.pages.length - 1;
  $("preview-locate").hidden = preview.hitPage < 0;
}

async function loadPreviewImages(content, signal) {
  const images = new Map();
  await Promise.all([...content.querySelectorAll("img")].map(async (image) => {
    try {
      const source = new URL(image.getAttribute("src"), location.origin);
      if (source.origin !== location.origin || !source.pathname.startsWith("/v1/assets/")) {
        image.remove();
        return;
      }
      if (!images.has(source.pathname)) {
        images.set(source.pathname, request(source.pathname, { signal }).then((response) => response.blob()).then(imageDataURL));
      }
      image.src = await images.get(source.pathname);
    } catch (error) {
      if (signal.aborted) throw error;
      image.replaceWith(node("p", "image-error", image.closest(".page-canvas")
        ? "原页图片未能载入，可切换到提取内容或下载原文件。" : "图片未能载入，可下载原文件查看。"));
    }
  }));
}

async function renderInspectorPage(preview, signal) {
  const page = preview.pages[preview.index];
  const canvas = page.querySelector(".page-canvas");
  updatePreviewToolbar(preview, Boolean(canvas));
  const content = (canvas && preview.mode === "original" ? canvas : page.querySelector(".page-content")).cloneNode(true);
  let target = "";
  for (const item of content.querySelectorAll("[id]")) {
    const id = item.dataset.element || item.id;
    if (preview.hits.has(id)) item.classList.add("is-hit");
    if (!target && id === preview.anchor) target = item.id;
  }
  await loadPreviewImages(content, signal);
  signal.throwIfAborted();
  const frame = document.implementation.createHTMLDocument(preview.source.title);
  frame.documentElement.lang = "zh-CN";
  const policy = frame.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = "default-src 'none'; img-src data:; style-src 'unsafe-inline'";
  frame.head.prepend(policy);
  for (const style of preview.source.head.querySelectorAll("style")) frame.head.append(style.cloneNode(true));
  const main = frame.createElement("main");
  main.append(content);
  frame.body.append(main);
  const html = "<!doctype html>" + frame.documentElement.outerHTML;
  const previousUrl = state.inspectorUrl;
  state.inspectorUrl = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
  $("inspector-message").hidden = true;
  $("preview-frame").title = "原文预览 · " + (page.dataset.label || "正文");
  $("preview-frame").hidden = false;
  $("preview-frame").src = state.inspectorUrl + (target ? "#" + encodeURIComponent(target) : "");
  if (previousUrl) URL.revokeObjectURL(previousUrl);
}

async function showInspectorTab(tab, { keepImageList = false } = {}) {
  const version = ++state.inspectorVersion;
  const context = state.inspectorContext;
  const imageSection = $("inspector-images");
  const preserveImages = keepImageList && tab === "images" && !imageSection.hidden;
  const scrollTop = preserveImages ? imageSection.scrollTop : 0;
  if (preserveImages) state.inspectorController?.abort();
  else clearInspector(tab !== "preview");
  state.inspectorController = new AbortController();
  const signal = AbortSignal.any([state.inspectorController.signal, AbortSignal.timeout(90000)]);
  if (tab !== "preview" || !state.inspectorPreview) $("preview-toolbar").hidden = true;
  $("inspector-message").hidden = preserveImages;
  $("inspector-message").textContent = "正在读取…";
  $("inspector-tabs").querySelectorAll("button").forEach((button) => {
    const selected = button.dataset.tab === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
  });
  try {
    if (tab === "preview") {
      if (!state.inspectorPreview) {
        const preview = await loadInspectorPreview(context, signal);
        if (version !== state.inspectorVersion) return;
        state.inspectorPreview = preview;
        $("preview-page").replaceChildren(...preview.pages.map((page, index) =>
          new Option(page.dataset.label || "正文", String(index))));
      }
      await renderInspectorPage(state.inspectorPreview, signal);
    } else if (tab === "images") {
      const parameters = new URLSearchParams({ task_id: context.task_id, full_caption: "true" });
      const images = await jsonRequest(`/v1/documents/${encodeURIComponent(context.document_id)}/images?${parameters}`, { signal });
      if (version === state.inspectorVersion) {
        renderImageDiagnostics(images);
        imageSection.scrollTop = scrollTop;
        if (images.retry_in_progress) void retryDocumentImages(images.document_id);
      }
    } else {
      let text;
      if (tab === "status") text = JSON.stringify(context, null, 2);
      else if (tab === "hit") text = JSON.stringify(context.elements, null, 2);
      else if (tab === "directory") {
        const parameters = new URLSearchParams({ task_id: context.task_id });
        text = JSON.stringify(await jsonRequest(`/v1/documents/${context.document_id}/directory?${parameters}`, { signal }), null, 2);
      } else {
        const response = await request(context.outputs[tab], { signal });
        text = tab === "json" ? JSON.stringify(await response.json(), null, 2) : await response.text();
      }
      if (version !== state.inspectorVersion) return;
      $("inspector-code").textContent = text;
      $("inspector-code").hidden = false;
    }
    if (version === state.inspectorVersion) $("inspector-message").hidden = true;
  } catch (error) {
    if (version === state.inspectorVersion) {
      if (preserveImages) showImageRetryNotice(context.document_id, error.message, true);
      else $("inspector-message").textContent = error.message;
    }
  }
}

function openInspector(context, tabs) {
  state.inspectorContext = context;
  state.inspectorPreview = null;
  $("inspector-image-retry-note").hidden = true;
  $("inspector-title").textContent = context.filename || "文档解析结果";
  $("inspector-title").title = context.filename || "";
  const format = (context.filename || "").split(".").pop().toLowerCase();
  const badge = $("inspector-format");
  badge.hidden = !["pdf", "docx", "xlsx", "pptx"].includes(format);
  if (!badge.hidden) {
    badge.className = "file-type " + format;
    badge.textContent = format.toUpperCase();
  }
  const path = context.section_path?.slice(1).join(" / ") || (context.locations?.[0] && locationLabel(context.locations[0]));
  const detail = context.counts ? `${context.counts.elements || 0} 个元素 · ${context.counts.chunks || 0} 个检索分块` :
    path ? "命中位置 · " + path : statusNames[context.status] || "文档来源";
  $("inspector-subtitle").textContent = `版本 ${context.document_version} · ${detail}`;
  $("inspector-subtitle").title = $("inspector-subtitle").textContent;
  $("inspector-tabs").replaceChildren();
  for (const [tab, label] of tabs) {
    const button = action(label, () => showInspectorTab(tab));
    button.dataset.tab = tab;
    button.setAttribute("role", "tab");
    button.setAttribute("aria-selected", "false");
    $("inspector-tabs").append(button);
  }
  if (!$("inspector").open) $("inspector").showModal();
  showInspectorTab(tabs[0][0]);
  if (state.imageRetries.has(context.document_id)) showImageRetryNotice(context.document_id, "图片处理中，完成后会自动刷新。");
}

async function inspectDocument(document) {
  try {
    const taskId = document.active_task_id || document.task_id;
    const parameters = new URLSearchParams({ task_id: taskId });
    const status = await jsonRequest(`/v1/documents/${document.document_id}?${parameters}`);
    const context = { ...status, filename: document.filename };
    const tabs = status.outputs ? [["preview", "原文预览"], ["directory", "结构目录"], ["images", "图片明细"], ["json", "元素 JSON"], ["markdown", "Markdown"]] : [["status", "处理状态"]];
    openInspector(context, tabs);
  } catch (error) {
    toast(error.message);
  }
}

function inspectHit(hit) {
  openInspector(hit, [["preview", "原文预览"], ["hit", "命中元素"]]);
}

$("knowledge-form").addEventListener("submit", (event) => {
  event.preventDefault();
  switchKnowledgeBase($("knowledge-base").value).catch((error) => showError(error.message));
});
$("knowledge-base").addEventListener("change", () => switchKnowledgeBase($("knowledge-base").value).catch((error) => showError(error.message)));
$("manage-knowledge").addEventListener("click", () => { location.hash = "knowledge"; });
$("create-knowledge").addEventListener("click", () => openKnowledgeEditor());
$("refresh-knowledge").addEventListener("click", () => loadKnowledgeBases().then((changed) => { if (changed) return loadDocuments(false); }).catch((error) => showError(error.message)));
$("knowledge-edit-form").addEventListener("submit", saveKnowledgeBase);
for (const id of ["close-knowledge-dialog", "cancel-knowledge-edit"]) $(id).addEventListener("click", () => { if (!state.knowledgeSaving) $("knowledge-dialog").close(); });
$("knowledge-dialog").addEventListener("cancel", (event) => { if (state.knowledgeSaving) event.preventDefault(); });
$("delete-knowledge-form").addEventListener("submit", deleteKnowledgeBase);
$("delete-knowledge-confirm").addEventListener("input", () => {
  $("delete-knowledge-submit").disabled = state.knowledgeDeleting || $("delete-knowledge-confirm").value !== state.deletingKnowledge?.name;
});
for (const id of ["close-delete-knowledge", "cancel-delete-knowledge"]) $(id).addEventListener("click", () => { if (!state.knowledgeDeleting) $("delete-knowledge-dialog").close(); });
$("delete-knowledge-dialog").addEventListener("cancel", (event) => { if (state.knowledgeDeleting) event.preventDefault(); });
$("delete-document-form").addEventListener("submit", deleteDocument);
for (const id of ["close-delete-document", "cancel-delete-document"]) $(id).addEventListener("click", () => { if (!state.documentDeleting) $("delete-document-dialog").close(); });
$("delete-document-dialog").addEventListener("cancel", (event) => { if (state.documentDeleting) event.preventDefault(); });
$("delete-document-dialog").addEventListener("close", () => { state.deletingDocument = null; state.documentDeleteVersion += 1; });
$("refresh-button").addEventListener("click", refresh);
$("document-search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  updateDocumentSearch();
});
$("document-name-query").addEventListener("input", (event) => {
  if (!event.isComposing) updateDocumentSearch(250);
});
$("document-name-query").addEventListener("compositionend", () => updateDocumentSearch(250));
$("clear-document-search").addEventListener("click", () => {
  const input = $("document-name-query");
  input.value = "";
  input.focus();
  updateDocumentSearch();
});
$("previous-page").addEventListener("click", () => { state.offset = Math.max(0, state.offset - state.limit); loadDocuments(); });
$("next-page").addEventListener("click", () => { state.offset += state.limit; loadDocuments(); });
$("document-file").addEventListener("change", (event) => chooseFiles(event.target.files));
$("update-document-id").addEventListener("input", renderUploadSelection);
$("dropzone").addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") { event.preventDefault(); $("document-file").click(); }
});
for (const name of ["dragenter", "dragover"]) $("dropzone").addEventListener(name, (event) => {
  event.preventDefault();
  $("dropzone").classList.add("dragging");
});
for (const name of ["dragleave", "drop"]) $("dropzone").addEventListener(name, (event) => {
  event.preventDefault();
  $("dropzone").classList.remove("dragging");
});
$("dropzone").addEventListener("drop", (event) => chooseFiles(event.dataTransfer.files));
$("upload-form").addEventListener("submit", upload);
$("search-form").addEventListener("submit", search);
$("new-search").addEventListener("click", newSearch);
$("new-search-top").addEventListener("click", newSearch);
$("rename-conversation").addEventListener("click", () => openConversationAction(state.activeConversation, "rename"));
$("delete-conversation").addEventListener("click", () => openConversationAction(state.activeConversation, "delete"));
$("conversation-edit-form").addEventListener("submit", applyConversationAction);
for (const id of ["close-conversation-dialog", "cancel-conversation-edit"]) $(id).addEventListener("click", () => $("conversation-dialog").close());
$("conversation-dialog").addEventListener("close", () => { state.conversationAction = null; });
document.addEventListener("click", (event) => {
  if ($("conversation-menu").open && !$("conversation-menu").contains(event.target)) $("conversation-menu").open = false;
  if ($("account-menu").open && !$("account-menu").contains(event.target)) $("account-menu").open = false;
});
$("stop-search").addEventListener("click", stopSearch);
$("context-toggle").addEventListener("click", () => setContextOpen(!state.detailsOpen));
$("close-context").addEventListener("click", () => setContextOpen(false));
$("context-backdrop").addEventListener("click", () => setContextOpen(false));
$("search-settings").addEventListener("click", () => {
  setContextOpen(true);
  $("retrieval-method").focus();
  $("retrieval-settings").scrollIntoView({ block: "nearest" });
});
$("source-preview").addEventListener("click", () => { const hit = selectedHit(); if (hit) inspectHit(hit); });
$("source-download").addEventListener("click", () => { const hit = selectedHit(); if (hit) download(hit.source_uri, hit.filename); });
function updateRetrievalSettings() {
  const type = $("search-type").selectedOptions[0].textContent;
  const method = $("retrieval-method").value;
  const rerank = $("search-rerank").checked;
  const countInput = $("search-count");
  const countLabel = countInput.validity.valid ? `${countInput.valueAsNumber} 条` : "返回数量待修正";
  $("composer-settings-label").textContent = `${retrievalLabel(method)} · ${countLabel} · ${type}${rerank ? " · 重排" : ""}`;
  $("retrieval-method-note").textContent = {
    hybrid: "结合语义与关键词匹配，合并两路排名。",
    bm25: "按词项匹配，适合查型号、编号和参数。",
    vector: "使用嵌入模型匹配含义，适合模糊描述和近义表达。",
  }[method];
}
for (const id of ["search-type", "retrieval-method", "candidate-count", "search-rerank"]) $(id).addEventListener("change", updateRetrievalSettings);
$("search-count").addEventListener("input", (event) => {
  event.target.setCustomValidity("");
  updateRetrievalSettings();
});
$("search-count").addEventListener("invalid", (event) => {
  const input = event.target;
  input.setCustomValidity(`请输入 ${input.min} 到 ${input.max} 之间的整数。`);
  setContextOpen(true);
});
$("search-query").addEventListener("input", resizeComposer);
$("search-query").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (!state.pendingTurn) $("search-form").requestSubmit();
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && $("delete-document-dialog").open) return;
  if (event.key === "Escape" && $("conversation-dialog").open) return;
  if (event.key === "Escape" && $("conversation-menu").open) { $("conversation-menu").open = false; return; }
  if (event.key === "Escape" && state.detailsOpen && !$("inspector").open && !$("access-dialog").open) setContextOpen(false);
});
window.matchMedia("(min-width: 1280px)").addEventListener("change", (event) => setContextOpen(event.matches));
document.querySelectorAll("[data-query]").forEach((button) => button.addEventListener("click", () => {
  $("search-query").value = button.dataset.query;
  resizeComposer();
  $("search-query").focus();
}));
$("header-access").addEventListener("click", openAccess);
$("account-switch").addEventListener("click", () => showAccountForm(!state.registering));
$("account-retry").addEventListener("click", initializeWorkspace);
$("account-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("account-submit");
  submit.disabled = true;
  $("account-switch").disabled = true;
  $("account-error").hidden = true;
  try {
    await jsonRequest(state.registering ? "/v1/auth/register" : "/v1/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("account-username").value, password: $("account-password").value }),
    });
    $("account-password").value = "";
    accountEvents?.postMessage("changed");
    reloadAccountWorkspace();
  } catch (error) {
    $("account-error").textContent = error.message;
    $("account-error").hidden = false;
  } finally {
    submit.disabled = false;
    $("account-switch").disabled = false;
  }
});
$("account-logout").addEventListener("click", async () => {
  const button = $("account-logout");
  button.disabled = true;
  try {
    await request("/v1/auth/logout", { method: "POST" });
  } catch (error) {
    if (error.status !== 401) { button.disabled = false; return toast(error.message); }
  }
  if (state.user) {
    try { sessionStorage.removeItem("rag-access-key:" + state.user.id); } catch { /* Restricted browser storage. */ }
  }
  accountEvents?.postMessage("changed");
  reloadAccountWorkspace();
});
accountEvents?.addEventListener("message", () => {
  if (state.health?.accounts_enabled) reloadAccountWorkspace();
});
$("close-access").addEventListener("click", () => $("access-dialog").close());
$("access-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const previous = accessKey();
  try {
    sessionStorage.setItem("rag-access-key", $("access-key").value.trim());
    await jsonRequest("/v1/documents?" + new URLSearchParams({ knowledge_base_id: state.knowledgeBase, limit: 1 }));
    $("access-dialog").close();
    await refresh();
  } catch (error) {
    try { sessionStorage.setItem("rag-access-key", previous); } catch { /* Restricted browser storage. */ }
    $("access-error").textContent = error.message;
  }
});
$("clear-access").addEventListener("click", () => {
  try { sessionStorage.removeItem("rag-access-key"); } catch { /* Restricted browser storage. */ }
  $("access-key").value = "";
  $("access-error").textContent = "已清除当前标签页的凭证。";
});
$("close-inspector").addEventListener("click", () => $("inspector").close());
$("inspector-tabs").addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  const tabs = [...$("inspector-tabs").querySelectorAll("button")];
  const current = tabs.indexOf(document.activeElement);
  if (current < 0) return;
  event.preventDefault();
  let next = (current + (event.key === "ArrowLeft" ? -1 : 1) + tabs.length) % tabs.length;
  if (event.key === "Home") next = 0;
  if (event.key === "End") next = tabs.length - 1;
  tabs[next].focus();
  tabs[next].click();
});
function changePreview(index, mode) {
  const preview = state.inspectorPreview;
  if (!preview || index < 0 || index >= preview.pages.length) return;
  preview.index = index;
  if (mode) preview.mode = mode;
  showInspectorTab("preview");
}
$("preview-page").addEventListener("change", (event) => changePreview(Number(event.target.value)));
$("preview-prev").addEventListener("click", () => changePreview(state.inspectorPreview.index - 1));
$("preview-next").addEventListener("click", () => changePreview(state.inspectorPreview.index + 1));
$("preview-locate").addEventListener("click", () => changePreview(state.inspectorPreview.hitPage));
for (const mode of ["original", "reading"]) {
  $("preview-" + mode).addEventListener("click", () => changePreview(state.inspectorPreview.index, mode));
}
$("inspector").addEventListener("close", () => { state.inspectorVersion += 1; clearInspector(); state.inspectorPreview = null; });
$("inspector-download").addEventListener("click", () => download(state.inspectorContext.source_uri, state.inspectorContext.filename));
$("copy-document-id").addEventListener("click", async () => {
  const id = state.inspectorContext?.document_id;
  try { await navigator.clipboard.writeText(id); toast("文档 ID 已复制，可用于更新文档。"); }
  catch { toast("文档 ID 为 " + id); }
});
document.querySelector(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  $("main").focus();
});
window.addEventListener("hashchange", () => { if (!$("workspace").hidden) navigate(); });
window.addEventListener("pagehide", saveSearchHistory);
window.addEventListener("pagehide", clearAnswerImages);
window.addEventListener("pageshow", (event) => {
  if (event.persisted && state.health?.accounts_enabled) reloadAccountWorkspace();
});
initializeWorkspace();
