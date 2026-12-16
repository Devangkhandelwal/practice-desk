"use strict";
/*
 * Practice Desk UI: plain JavaScript over the JSON API, no build step.
 *
 * Safety rule: uploaded documents are untrusted. Every piece of document
 * text is inserted with textContent (via el()), never innerHTML, so text in
 * a PDF can never become markup or script in this page.
 */

const state = {
  me: null,
  firm: null,          // { firm_id, firm_name, role, clients }
  client: null,        // { client_id, name }
  sessionId: null,     // chat session for THIS client only
  documents: [],
  pollTimer: null,
};

// ------------------------------------------------------------------ helpers

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value !== undefined && value !== null && value !== false) node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(method, url, body, isForm = false) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    if (isForm) options.body = body;
    else { options.body = JSON.stringify(body); options.headers["content-type"] = "application/json"; }
  }
  const response = await fetch(url, options);
  if (response.status === 401) { window.location.href = "/login"; throw new Error("Not logged in"); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : `Request failed (${response.status})`;
    throw new Error(detail);
  }
  return data;
}

function base() {
  return `/api/firms/${state.firm.firm_id}/clients/${state.client.client_id}`;
}

function money(value) {
  if (value === null || value === undefined) return "—";
  return Number(value).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function show(value) {
  return value === null || value === undefined ? "— (not found)" : String(value);
}

// ----------------------------------------------------------------- viewer

function openPage(url, title, caption) {
  document.getElementById("viewer-title").textContent = title;
  document.getElementById("viewer-caption").textContent = caption || "";
  const image = document.getElementById("viewer-image");
  image.removeAttribute("src");
  image.src = url;
  document.getElementById("viewer").showModal();
}

function pageUrl(documentId, page, bbox) {
  let url = `${base()}/documents/${documentId}/pages/${page}`;
  if (bbox) url += `?bbox=${bbox.map((v) => Number(v).toFixed(1)).join(",")}`;
  return url;
}

function viewButton(documentId, item, label = "View on page") {
  if (!item || !item.page) return null;
  return el("button", {
    class: "link", text: label,
    onclick: () => openPage(pageUrl(documentId, item.page, item.bbox),
      `Page ${item.page}`, item.anchor ? `Source text: "${item.anchor}"` : ""),
  });
}

// ------------------------------------------------------------- firm/client

async function init() {
  state.me = await api("GET", "/api/auth/me");
  document.getElementById("user-email").textContent = state.me.email;
  const firmSelect = document.getElementById("firm-select");
  firmSelect.replaceChildren(...state.me.firms.map((f) => el("option", { value: f.firm_id, text: f.firm_name })));
  const savedFirm = localStorage.getItem("firm");
  if (state.me.firms.some((f) => f.firm_id === savedFirm)) firmSelect.value = savedFirm;
  firmSelect.onchange = () => selectFirm(firmSelect.value);
  await selectFirm(firmSelect.value);
}

async function selectFirm(firmId) {
  state.me = await api("GET", "/api/auth/me");       // refresh client lists
  state.firm = state.me.firms.find((f) => f.firm_id === firmId);
  localStorage.setItem("firm", firmId);
  document.getElementById("role-badge").textContent = state.firm.role.replace("_", " ");
  document.getElementById("open-admin").hidden = !["owner", "admin"].includes(state.firm.role);
  const clientSelect = document.getElementById("client-select");
  clientSelect.replaceChildren(...state.firm.clients.map((c) => el("option", { value: c.client_id, text: c.name })));
  const hasClients = state.firm.clients.length > 0;
  document.getElementById("workspace").hidden = !hasClients;
  document.getElementById("no-workspace").hidden = hasClients;
  if (!hasClients) {
    state.client = null;
    document.getElementById("active-banner").textContent = `Firm: ${state.firm.firm_name} · no client workspace`;
    return;
  }
  const savedClient = localStorage.getItem("client");
  if (state.firm.clients.some((c) => c.client_id === savedClient)) clientSelect.value = savedClient;
  clientSelect.onchange = () => selectClient(clientSelect.value);
  await selectClient(clientSelect.value);
}

async function selectClient(clientId) {
  state.client = state.firm.clients.find((c) => c.client_id === clientId);
  localStorage.setItem("client", clientId);
  document.getElementById("active-banner").textContent =
    `Firm: ${state.firm.firm_name}  ·  Client workspace: ${state.client.name}`;
  // Switching client starts a NEW chat: nothing from the previous client's
  // conversation is shown or sent.
  resetChat();
  document.getElementById("inspector").hidden = true;
  document.getElementById("inspector-empty").hidden = false;
  document.getElementById("upload-results").replaceChildren();
  await loadDocuments();
  clearInterval(state.pollTimer);
  state.pollTimer = setInterval(loadDocuments, 4000);
}

// --------------------------------------------------------------- documents

async function loadDocuments() {
  if (!state.client) return;
  const clientAtRequest = state.client.client_id;
  let documents;
  try { documents = await api("GET", `${base()}/documents`); } catch { return; }
  if (!state.client || clientAtRequest !== state.client.client_id) return;   // switched meanwhile
  state.documents = documents;
  const body = document.getElementById("documents-body");
  body.replaceChildren(...documents.map((d) => {
    const status = el("span", { class: `status ${d.status}`, text: d.status });
    const detail = [];
    if (d.status === "failed") detail.push(el("div", { class: "small", text: `Failed at ${d.failed_stage}: ${d.error || ""}` }));
    if (d.status === "processing" && d.job.attempts > 1) detail.push(el("div", { class: "small", text: `${d.job.stage}, attempt ${d.job.attempts}/${d.job.max_attempts}` }));
    else if (d.status === "processing") detail.push(el("div", { class: "small muted", text: d.job.stage }));
    if (d.job.last_error && d.status !== "failed") detail.push(el("div", { class: "small muted", text: `Last error (will retry): ${d.job.last_error}` }));
    const actions = [];
    if (d.status === "ready" || d.status === "failed") actions.push(el("button", { class: "link", text: "Inspect", onclick: () => inspect(d.document_id) }));
    if (d.status === "failed") actions.push(el("button", { class: "link", text: "Retry", onclick: () => retry(d.document_id) }));
    return el("tr", {},
      el("td", {}, el("div", { text: d.filename }), el("div", { class: "small muted", text: `${d.page_count ?? "?"} page(s) · ${d.document_id.slice(0, 8)}` })),
      el("td", {}, status, ...detail),
      el("td", {}, ...actions));
  }));

  const scope = document.getElementById("scope-select");
  const current = scope.value;
  const ready = documents.filter((d) => d.status === "ready");
  scope.replaceChildren(el("option", { value: "", text: `All Ready documents (${ready.length})` }),
    ...ready.map((d) => el("option", { value: d.document_id, text: d.filename })));
  if (ready.some((d) => d.document_id === current)) scope.value = current;
}

async function retry(documentId) {
  try { await api("POST", `${base()}/documents/${documentId}/retry`); } catch (error) { alertBox(error.message); }
  loadDocuments();
}

function alertBox(message) {
  document.getElementById("upload-results").replaceChildren(el("p", { class: "error", text: message }));
}

document.getElementById("upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = document.getElementById("file-input");
  if (!input.files.length) return;
  const form = new FormData();
  for (const file of input.files) form.append("files", file);
  form.append("simulate_transient_failure", document.getElementById("simulate-failure").checked ? "true" : "false");
  const button = event.target.querySelector("button");
  button.disabled = true;
  try {
    const result = await api("POST", `${base()}/documents`, form, true);
    document.getElementById("upload-results").replaceChildren(el("ul", { class: "small" },
      ...result.results.map((r) => el("li", {
        text: r.accepted
          ? `${r.filename}: ${r.duplicate ? "already uploaded (same bytes) — no new document" : "accepted"} · id ${r.document_id.slice(0, 8)}`
          : `${r.filename}: rejected — ${r.error}`,
      }))));
    input.value = "";
  } catch (error) {
    alertBox(error.message);
  } finally {
    button.disabled = false;
    loadDocuments();
  }
});

// -------------------------------------------------------------------- chat

function resetChat() {
  state.sessionId = null;
  document.getElementById("chat-log").replaceChildren(
    el("p", { class: "muted small", text: "New chat. Answers use only this client's Ready documents." }));
}

document.getElementById("new-chat").addEventListener("click", resetChat);

document.getElementById("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const textarea = document.getElementById("question");
  const question = textarea.value.trim();
  if (!question) return;
  const log = document.getElementById("chat-log");
  const clientAtRequest = state.client.client_id;
  log.append(el("div", { class: "msg user", text: question }));
  const pending = el("div", { class: "msg assistant muted", text: "Searching the evidence…" });
  log.append(pending);
  log.scrollTop = log.scrollHeight;
  textarea.value = "";
  const scope = document.getElementById("scope-select").value || null;
  try {
    const answer = await api("POST", `${base()}/chat`, { question, session_id: state.sessionId, document_id: scope });
    if (clientAtRequest !== state.client.client_id) return;      // client switched while waiting
    state.sessionId = answer.session_id;
    pending.replaceWith(renderAnswer(answer));
  } catch (error) {
    pending.replaceWith(el("div", { class: "msg assistant error", text: error.message }));
  }
  log.scrollTop = log.scrollHeight;
});

function renderAnswer(answer) {
  const box = el("div", { class: "msg assistant" });
  box.append(el("div", { class: answer.found ? "answer" : "answer notfound", text: answer.answer }));
  for (const conflict of answer.conflicts || []) {
    box.append(el("div", { class: "conflict", text: `Conflict / amendment (${conflict.passages.join(" vs ")}): ${conflict.explanation}` }));
  }
  for (const citation of answer.citations || []) {
    box.append(el("div", { class: "citation" },
      el("div", { class: "where" },
        el("strong", { text: `[${citation.id}] ` }),
        `${citation.filename} · page ${citation.page}`,
        citation.section ? ` · ${citation.section}` : "",
        citation.relation ? el("span", { class: "relation", text: ` · ${citation.relation.replaceAll("_", " ")}` }) : null),
      el("div", { class: "passage", text: citation.passage }),
      el("button", { class: "link", text: "Open original page",
        onclick: () => openPage(citation.citation_url, `${citation.filename} — page ${citation.page}`, citation.section || "") })));
  }
  const cache = answer.cache || {};
  box.append(el("div", { class: "meta",
    text: `Answer: ${answer.mode}${answer.llm_error ? ` (model unavailable: ${answer.llm_error})` : ""} · cache: ${cache.status || "?"}`
      + `${cache.answer_reused ? " (answer reused)" : ""} · index version ${cache.index_version ?? "?"} · `
      + `${answer.evidence_considered} passages considered` }));
  return box;
}

// --------------------------------------------------------------- inspector

async function inspect(documentId) {
  const inspector = document.getElementById("inspector");
  document.getElementById("inspector-empty").hidden = true;
  inspector.hidden = false;
  inspector.replaceChildren(el("p", { class: "muted", text: "Loading…" }));
  let data;
  try { data = await api("GET", `${base()}/documents/${documentId}/export`); } catch (error) {
    inspector.replaceChildren(el("p", { class: "error", text: error.message })); return;
  }
  const doc = data.document;
  const extraction = data.extraction || {};
  const header = el("div", {},
    el("strong", { text: doc.filename }),
    el("div", { class: "small muted", text: `${doc.status} · ${doc.page_count ?? "?"} page(s) · type: ${extraction.document_type || "?"}` }),
    el("a", { href: `${base()}/documents/${documentId}/export`, target: "_blank", text: "Download JSON export" }));
  if (doc.status === "failed") {
    inspector.replaceChildren(header, el("p", { class: "error", text: `Failed at ${doc.failed_stage}: ${doc.error}` }));
    return;
  }
  const tabs = {
    "Fields": () => renderFields(documentId, extraction),
    "Line items": () => renderRows(documentId, extraction),
    [`Warnings & flags (${(extraction.warnings || []).length + (extraction.review_flags || []).length})`]: () => renderFlags(documentId, extraction),
    "Pages": () => renderPages(documentId, data.pages),
    "Tables": () => renderTables(documentId, extraction),
  };
  const content = el("div");
  const tabBar = el("div", { class: "tabs" });
  for (const [name, render] of Object.entries(tabs)) {
    const button = el("button", { text: name, onclick: () => {
      tabBar.querySelectorAll("button").forEach((b) => b.classList.remove("active"));
      button.classList.add("active");
      content.replaceChildren(render());
    } });
    tabBar.append(button);
  }
  inspector.replaceChildren(header, tabBar, content);
  tabBar.querySelector("button").click();
}

function renderFields(documentId, extraction) {
  const invoice = extraction.invoice || {};
  const rows = ["invoice_number", "date", "currency", "vendor", "total"].map((name) => {
    const field = invoice[name];
    return el("tr", {},
      el("td", { text: name.replace("_", " ") }),
      el("td", { text: field ? show(field.value) : "— (not found)" }),
      el("td", { class: "small", text: field ? `p${field.page} · ${field.source}` : "" }),
      el("td", {}, field ? viewButton(documentId, field) : null));
  });
  const parties = (extraction.parties || []).map((party) => el("tr", {},
    el("td", { text: party.role.replace("_", " ") }),
    el("td", {}, el("div", { text: party.name ? party.name.value : "—" }),
      el("div", { class: "small", text: party.gstin
        ? `GSTIN as printed: ${party.gstin.value} (${party.gstin.format_valid ? "valid format" : "does NOT match GSTIN format"}; ${party.gstin.source})`
        : "GSTIN: not printed for this party" })),
    el("td", { class: "small", text: party.name ? `p${party.name.page}` : "" }),
    el("td", {}, party.name ? viewButton(documentId, party.name) : null)));
  const references = (extraction.references || []).map((r) => el("li", {}, `${r.label}: ${r.value} `, viewButton(documentId, r, "view")));
  return el("div", {},
    el("table", {}, el("thead", {}, el("tr", {}, el("th", { text: "Field" }), el("th", { text: "Value" }), el("th", { text: "Source" }), el("th"))), el("tbody", {}, ...rows)),
    el("h3", { text: "Parties (as printed, kept separate)" }),
    parties.length ? el("table", {}, el("tbody", {}, ...parties)) : el("p", { class: "muted", text: "No parties found." }),
    references.length ? el("div", {}, el("h3", { text: "References to other documents" }), el("ul", {}, ...references)) : null);
}

function renderRows(documentId, extraction) {
  const items = (extraction.invoice || {}).line_items || [];
  if (!items.length) return el("p", { class: "muted", text: "No invoice line items (missing values are shown as —, not 0)." });
  const sum = items.reduce((total, item) => total + (item.amount || 0), 0);
  return el("div", {},
    el("table", {},
      el("thead", {}, el("tr", {}, ...["Description", "Qty", "Unit price", "Amount", "Page", ""].map((h) => el("th", { text: h })))),
      el("tbody", {}, ...items.map((item) => el("tr", {},
        el("td", { text: item.description }),
        el("td", { class: "num", text: item.quantity === null ? "—" : `${item.quantity}${item.unit ? " " + item.unit : ""}` }),
        el("td", { class: "num", text: money(item.unit_price) }),
        el("td", { class: "num", text: money(item.amount) }),
        el("td", { class: "small", text: `p${item.page} · ${item.source}` }),
        el("td", {}, viewButton(documentId, item, "view")))))),
    el("p", { class: "small", text: `${items.length} rows · sum of row amounts ${money(sum)} · printed total ${money(((extraction.invoice || {}).total || {}).value)}` }));
}

function renderFlags(documentId, extraction) {
  const warnings = (extraction.warnings || []).map((w) => el("div", { class: "warning" },
    el("strong", { text: w.type.replaceAll("_", " ") }), el("div", { text: w.message }), viewButton(documentId, w)));
  const flags = (extraction.review_flags || []).map((f) => el("div", { class: f.needs_review ? "flag" : "flag resolved" },
    el("strong", { text: `${f.type.replaceAll("_", " ")} · page ${f.page} · ${f.needs_review ? "NEEDS REVIEW" : "read by vision model"}` }),
    el("div", { class: "small", text: `OCR read: "${f.ocr_text ?? ""}" (confidence ${f.ocr_confidence ?? "?"})` }),
    f.vision_text ? el("div", { class: "small", text: `Vision model read: "${f.vision_text}"` }) : null,
    f.vision_error ? el("div", { class: "small muted", text: f.vision_error }) : null,
    viewButton(documentId, f)));
  if (!warnings.length && !flags.length) return el("p", { class: "muted", text: "No warnings and no flagged regions." });
  return el("div", {}, ...warnings, ...flags);
}

function renderPages(documentId, pages) {
  return el("div", {}, ...pages.map((page) => el("div", {},
    el("h3", {}, `Page ${page.page_no} · ${page.source}${page.rotation ? ` · rotated ${page.rotation}°` : ""} `,
      el("button", { class: "link", text: "view page", onclick: () => openPage(pageUrl(documentId, page.page_no), `Page ${page.page_no}`, "") })),
    el("pre", { class: "transcription", text: page.transcription }))));
}

function renderTables(documentId, extraction) {
  const tables = extraction.tables || [];
  if (!tables.length) return el("p", { class: "muted", text: "No tables found." });
  return el("div", {}, ...tables.slice(0, 20).map((table, index) => el("div", {},
    el("h3", { text: `Table ${index + 1} · page ${table.page} · ${table.rows.length} rows` }),
    el("table", {},
      el("thead", {}, el("tr", {}, ...table.columns.map((c) => el("th", { text: c })))),
      el("tbody", {}, ...table.rows.slice(0, 60).map((row) => el("tr", {},
        ...table.columns.map((c) => el("td", { text: row.cells[c] ?? "—" })))))))));
}

// ------------------------------------------------------------- admin/other

async function openAdmin() {
  const body = document.getElementById("admin-body");
  body.replaceChildren(el("p", { class: "muted", text: "Loading…" }));
  document.getElementById("admin").showModal();
  const firmBase = `/api/firms/${state.firm.firm_id}`;
  const [clients, members] = await Promise.all([api("GET", `${firmBase}/clients`), api("GET", `${firmBase}/members`)]);
  const output = el("p", { class: "small" });

  const clientName = el("input", { placeholder: "New client name" });
  const addClient = el("form", { class: "inline", onsubmit: async (e) => {
    e.preventDefault();
    try { await api("POST", `${firmBase}/clients`, { name: clientName.value }); await selectFirm(state.firm.firm_id); openAdmin(); }
    catch (error) { output.textContent = error.message; }
  } }, clientName, el("button", { text: "Create client workspace" }));

  const email = el("input", { type: "email", placeholder: "person@example.com", required: true });
  const role = el("select", {}, ...["accountant", "client_user", "admin"].map((r) => el("option", { value: r, text: r.replace("_", " ") })));
  const memberClient = el("select", {}, ...clients.map((c) => el("option", { value: c.client_id, text: c.name })));
  const addMember = el("form", { class: "inline", onsubmit: async (e) => {
    e.preventDefault();
    try {
      const result = await api("POST", `${firmBase}/members`, {
        email: email.value, role: role.value, client_id: role.value === "client_user" ? memberClient.value : null });
      output.replaceChildren(`Added ${result.email} as ${result.role}. `,
        result.temporary_password ? el("span", {}, "One-time password (shown once): ", el("span", { class: "secret", text: result.temporary_password })) : "Existing account added.");
    } catch (error) { output.textContent = error.message; }
  } }, email, role, el("span", { class: "small", text: "workspace (client users only):" }), memberClient, el("button", { text: "Add member" }));

  const accountants = members.filter((m) => m.role === "accountant");
  const who = el("select", {}, ...accountants.map((m) => el("option", { value: m.user_id, text: m.email })));
  const where = el("select", {}, ...clients.map((c) => el("option", { value: c.client_id, text: c.name })));
  const assign = el("form", { class: "inline", onsubmit: async (e) => {
    e.preventDefault();
    try { await api("POST", `${firmBase}/clients/${where.value}/assignments`, { user_id: who.value }); output.textContent = "Assigned."; }
    catch (error) { output.textContent = error.message; }
  } }, who, el("span", { text: "→" }), where, el("button", { text: "Assign" }));

  body.replaceChildren(
    el("div", { class: "admin-section" }, el("h3", { text: "Client workspaces" }),
      el("ul", {}, ...clients.map((c) => el("li", { text: c.name }))), addClient),
    el("div", { class: "admin-section" }, el("h3", { text: "Members" }),
      el("ul", {}, ...members.map((m) => el("li", { text: `${m.email} — ${m.role}` }))), addMember),
    el("div", { class: "admin-section" }, el("h3", { text: "Assign an accountant to a client" }), assign),
    output);
}

document.getElementById("open-admin").addEventListener("click", openAdmin);
document.getElementById("admin-close").addEventListener("click", () => document.getElementById("admin").close());
document.getElementById("viewer-close").addEventListener("click", () => document.getElementById("viewer").close());
document.getElementById("metrics-close").addEventListener("click", () => document.getElementById("metrics").close());
document.getElementById("open-metrics").addEventListener("click", async () => {
  const box = document.getElementById("metrics-body");
  box.textContent = "Loading…";
  document.getElementById("metrics").showModal();
  try { box.textContent = JSON.stringify(await api("GET", "/api/metrics"), null, 2); } catch (error) { box.textContent = error.message; }
});
document.getElementById("logout").addEventListener("click", async () => {
  await api("POST", "/api/auth/logout");
  localStorage.removeItem("client");
  window.location.href = "/login";
});

init().catch((error) => {
  document.getElementById("active-banner").textContent = `Could not load: ${error.message}`;
});
