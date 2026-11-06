// Cori review UI - plain JS, no build step.
// Everything read from an invoice is untrusted: always render it through esc().
"use strict";

const $ = (sel) => document.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const FIELDS = [["vendor_name", "Vendor"], ["invoice_number", "Invoice number"], ["invoice_date", "Invoice date"],
  ["currency", "Currency"], ["your_ref", "Your Ref"], ["subtotal", "Subtotal"], ["tax", "Tax"], ["total", "Total"],
  ["iban", "IBAN"], ["swift", "SWIFT/BIC"]];
const MIN_CONFIDENCE = 0.85;
let current = null; // document shown in the detail panel

async function api(path, opts = {}) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let detail = r.statusText;
    try { const body = await r.json(); detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail); } catch (_) { /* keep statusText */ }
    throw new Error(detail);
  }
  return r.json();
}

function toast(msg) {
  const t = document.createElement("div");
  t.className = "toast"; t.textContent = msg;
  document.body.appendChild(t); setTimeout(() => t.remove(), 5000);
}

const pct = (v) => (v === null || v === undefined ? "-" : `${(v * 100).toFixed(1)}%`);

function decisionBadge(d) {
  if (!d) return '<span class="badge info">not reviewed</span>';
  return d === "AUTO_APPROVE" ? '<span class="badge ok">Auto-approve</span>' : '<span class="badge bad">AP review</span>';
}
function statusBadge(s) {
  const cls = { EXTRACTED: "info", REVIEWED: "ok", FAILED: "bad", UPLOADED: "warn", PARSED: "warn" }[s] || "info";
  return `<span class="badge ${cls}">${esc(s)}</span>`;
}
function sevBadge(s) {
  const cls = { high: "bad", medium: "warn", low: "info" }[s] || "info";
  return `<span class="badge ${cls}">${esc(s)}</span>`;
}
function confCell(v) {
  if (v === null || v === undefined) return '<td class="num muted">-</td>';
  return `<td class="num ${v < MIN_CONFIDENCE ? "conf-low" : ""}">${pct(v)}</td>`;
}

// --- header + tabs ---------------------------------------------------------------
async function health() {
  try {
    const h = await api("/health");
    $("#health").textContent = `DB ${h.database}${h.database_ok ? "" : " (down)"} · extraction ${h.extraction_model} · OCR ${h.ocr_language}`;
  } catch (e) { $("#health").textContent = "API unreachable"; }
}

function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  $("#upload-panel").hidden = name !== "upload";
  $("#queue-panel").hidden = name !== "queue";
  if (name === "queue") loadReviews();
  else loadDocuments();
}

// --- upload tab ---------------------------------------------------------------------
async function loadDocuments() {
  const firm = encodeURIComponent($("#firm").value.trim() || "1");
  const { documents } = await api(`/documents?firm_id=${firm}`);
  const body = $("#doc-table tbody");
  body.innerHTML = documents.map((d) => {
    const sendable = d.status === "EXTRACTED" || d.status === "REVIEWED";
    const read = d.status === "FAILED" ? `<span class="small">${esc(d.error)}</span>`
      : d.mean_confidence === null ? "" : `${d.ocr_used ? '<span class="badge warn">OCR</span> ' : ""}<span class="small muted">${pct(d.mean_confidence)}</span>`;
    const action = d.status === "FAILED" ? `<button class="btn link" data-retry="${d.id}">Retry</button>`
      : `<button class="btn link" data-open="${d.id}">Open</button>`;
    return `<tr><td><input type="checkbox" class="pick" value="${d.id}" ${sendable ? "" : "disabled"}></td>
      <td class="mono">${d.id}</td><td>${esc(d.filename)}</td><td>${statusBadge(d.status)}</td><td>${read}</td>
      <td>${decisionBadge(d.review && d.review.decision)}</td><td>${action}</td></tr>`;
  }).join("");
  $("#doc-empty").hidden = documents.length > 0;
  $("#select-all").checked = false;
  updateSend();
}

function picked() { return [...document.querySelectorAll(".pick:checked")].map((c) => Number(c.value)); }
function updateSend() { $("#send").disabled = picked().length === 0; }

async function upload(files) {
  if (!files.length) return;
  const form = new FormData();
  [...files].forEach((f) => form.append("files", f));
  form.append("firm_id", $("#firm").value.trim() || "1");
  $("#upload-status").textContent = `Reading ${files.length} file(s): parsing, OCR where needed, extracting fields…`;
  try {
    const { documents } = await api("/documents", { method: "POST", body: form });
    const problems = documents.filter((d) => d.status !== "EXTRACTED");
    $("#upload-status").textContent = `${documents.length - problems.length} of ${documents.length} read.`;
    problems.forEach((d) => toast(`${d.filename}: ${d.status}${d.error ? ` - ${d.error}` : ""}`));
  } catch (e) {
    $("#upload-status").textContent = "";
    toast(`Upload failed: ${e.message}`);
  }
  $("#upload").value = "";
  loadDocuments();
}

async function sendToCori() {
  const ids = picked();
  $("#send").disabled = true;
  try {
    const { results } = await api("/cori/run", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ document_ids: ids }) });
    const failed = results.filter((r) => r.error);
    failed.forEach((r) => toast(`Document ${r.document_id}: ${r.error}`));
    toast(`Cori reviewed ${results.length - failed.length} of ${ids.length} invoice(s).`);
    showTab("queue");
  } catch (e) { toast(`Send to Cori failed: ${e.message}`); updateSend(); }
}

async function retry(id) {
  try {
    const d = await api(`/documents/${id}/retry`, { method: "POST" });
    toast(`${d.filename}: ${d.status}${d.error ? ` - ${d.error}` : ""}`);
  } catch (e) { toast(`Retry failed: ${e.message}`); }
  loadDocuments();
}

// --- review queue -----------------------------------------------------------------
async function loadReviews() {
  const decision = $("#decision-filter").value;
  const { reviews } = await api(`/reviews${decision ? `?decision=${decision}` : ""}`);
  $("#review-table tbody").innerHTML = reviews.map((r) => {
    const top = r.reasons[0];
    return `<tr class="clickable" data-open="${r.document_id}">
      <td>${esc(r.filename)} ${r.ocr_used ? '<span class="badge warn">OCR</span>' : ""}</td>
      <td>${esc(r.vendor_name || "unknown vendor")}</td><td>${decisionBadge(r.decision)}</td>
      <td class="num">${r.risk_score}</td>${confCell(r.confidence)}
      <td class="small">${top ? `${sevBadge(top.severity)} ${esc(top.message.slice(0, 110))}${top.message.length > 110 ? "…" : ""}` : '<span class="muted">none</span>'}
        ${r.reasons.length > 1 ? `<span class="muted"> +${r.reasons.length - 1} more</span>` : ""}</td>
      <td class="small">${r.approvers.map((a) => esc(a.name)).join(", ")}</td></tr>`;
  }).join("");
  $("#review-empty").hidden = reviews.length > 0;
}

// --- document detail --------------------------------------------------------------
function lineText(doc, n) {
  const ln = doc.lines.find((l) => l.n === n);
  return ln ? `<span class="mono small">L${n}</span> <span class="small">${esc(ln.text)}</span>` : '<span class="muted">-</span>';
}

function renderReview(r) {
  if (!r) return '<p class="muted">Not sent to Cori yet.</p>';
  const reasons = r.reasons.length ? `<ul class="reasons">${r.reasons.map((x) =>
    `<li>${sevBadge(x.severity)}<span>${esc(x.message)} <span class="muted small">(${esc(x.agent)} · ${esc(x.code)})</span></span></li>`).join("")}</ul>`
    : '<p class="muted">No flags.</p>';
  const split = r.splits.length ? `<table class="grid"><thead><tr><th>Matter</th><th>Client</th><th class="num">Share</th>
      <th class="num">Amount</th><th>Matter currency</th><th>Responsible attorney</th></tr></thead><tbody>${r.splits.map((s) =>
      `<tr><td class="mono">${esc(s.matter_number)}</td><td>${esc(s.client_name)}</td><td class="num">${pct(Number(s.share))}</td>
       <td class="num">${esc(s.amount)} ${esc(s.currency)}</td>
       <td>${esc(s.matter_currency)}${s.fx_required ? ' <span class="badge warn">FX</span>' : ""}</td>
       <td>${esc(s.attorney_name)}</td></tr>`).join("")}</tbody></table>`
    : '<p class="muted">No split: AP codes this invoice.</p>';
  return `<div class="decision-head">${decisionBadge(r.decision)}<span>Risk <b>${r.risk_score}</b>/100</span>
      <span>Confidence <b>${pct(r.confidence)}</b></span>
      <span class="muted small">reviewed ${esc(r.run_at)} · vendor ${esc(r.vendor_name || "not on file")}</span></div>
    <h3>Reasons</h3>${reasons}
    <h3>Matter split</h3>${split}
    <h3>Approvers</h3><p>${r.approvers.length ? r.approvers.map((a) => `${esc(a.name)} <span class="muted small">${esc(a.email)}</span>`).join("<br>") : '<span class="muted">none (no split)</span>'}</p>`;
}

function renderFields(doc) {
  const x = doc.extracted;
  if (!x) return '<p class="muted">No fields were read.</p>';
  const rows = FIELDS.map(([k, label]) => {
    const f = x[k] || {};
    return `<tr><th>${label}</th><td class="mono">${esc(f.value ?? "-")}</td>${confCell(f.value === null ? null : f.confidence)}
      <td>${f.source_line ? lineText(doc, f.source_line) : '<span class="muted">-</span>'}</td></tr>`;
  }).join("");
  const items = (x.line_items || []).map((li) =>
    `<tr><td>${esc(li.description)}</td><td class="mono">${esc(li.matter_ref || "-")}</td><td class="num">${esc(li.amount ?? "-")}</td>
     ${confCell(li.confidence)}<td class="mono small">${li.source_line ? `L${li.source_line}` : "-"}</td></tr>`).join("");
  const checks = Object.entries(x.self_checks || {}).map(([k, c]) =>
    `<li class="${c.passed === false ? "check-bad" : c.passed ? "check-ok" : ""}">${esc(c.message)}</li>`).join("");
  const meta = x.extraction || {};
  return `<table class="grid fields"><thead><tr><th>Field</th><th>Value</th><th class="num">Confidence</th><th>Read from</th></tr></thead>
      <tbody>${rows}</tbody></table>
    <h3>Line items</h3>${items ? `<table class="grid"><thead><tr><th>Description</th><th>Matter</th><th class="num">Amount</th>
      <th class="num">Confidence</th><th>Line</th></tr></thead><tbody>${items}</tbody></table>` : '<p class="muted">None read.</p>'}
    <h3>Self-checks</h3><ul class="plain">${checks}</ul>
    <p class="muted small">Read by ${esc(meta.provider)}:${esc(meta.model)} · prompt ${esc(meta.prompt_version)} · ${esc(doc.parse_engine)}</p>`;
}

function renderFeedback(doc) {
  const r = doc.review;
  if (!r) return "";
  const options = FIELDS.map(([k, label]) => `<option value="${k}">${label}</option>`).join("")
    + '<option value="split">Matter split</option><option value="decision">Decision</option>';
  return `<h3>Correct Cori</h3>
    <form class="feedback" id="feedback-form">
      <div class="row"><select id="fb-field">${options}</select>
        <input type="text" id="fb-value" placeholder="Correct value" size="32" required>
        <button class="btn secondary" type="submit">Save correction</button></div>
      <div class="small muted" id="fb-list">${r.feedback.map((f) => `${esc(f.field)}: ${esc(f.cori_value)} → ${esc(f.ap_value)}`).join("<br>")}</div>
    </form>`;
}

function renderPages(doc) {
  const pages = doc.pages.length ? doc.pages : [{ page: 1, needs_ocr: false, reasons: [] }];
  const tabs = pages.map((p) => `<button class="btn link page-btn" data-page="${p.page}">Page ${p.page}${p.ocr_text ? " (OCR)" : ""}</button>`).join("");
  return `<div class="actions">${tabs}<a class="btn link" href="/documents/${doc.id}/file" target="_blank" rel="noopener">Open PDF</a></div>
    <p class="small muted" id="page-note"></p>
    <img class="page-img" id="page-img" alt="Invoice page image">`;
}

function showPage(doc, n) {
  const p = doc.pages.find((x) => x.page === n);
  $("#page-img").src = `/documents/${doc.id}/pages/${n}`;
  $("#page-note").textContent = p && p.needs_ocr ? `LiteParse flagged this page for OCR: ${p.reasons.join(", ")}.` : "";
}

async function openDocument(id) {
  const doc = await api(`/documents/${id}`);
  current = doc;
  const failed = doc.status === "FAILED"
    ? `<div class="summary bad-box">${esc(doc.error)} <button class="btn link" data-retry="${doc.id}">Retry</button></div>` : "";
  $("#detail").innerHTML = `<div class="panel-head"><h2>${esc(doc.filename)} <span class="mono small muted">document ${doc.id}</span></h2>
      <div class="actions">${statusBadge(doc.status)}${doc.ocr_used ? '<span class="badge warn">OCR</span>' : ""}
      <button class="btn secondary" id="close-detail">Close</button></div></div>
    ${failed}
    <div class="detail-cols">
      <div>${renderReview(doc.review)}<h3>Fields read</h3>${renderFields(doc)}${renderFeedback(doc)}</div>
      <div>${renderPages(doc)}</div>
    </div>`;
  $("#detail-panel").hidden = false;
  showPage(doc, (doc.pages[0] || { page: 1 }).page);
  $("#detail-panel").scrollIntoView({ behavior: "smooth", block: "start" });
}

async function saveFeedback(ev) {
  ev.preventDefault();
  const field = $("#fb-field").value;
  const f = (current.extracted || {})[field];
  const coriValue = f ? f.value : field === "decision" ? current.review.decision
    : field === "split" ? current.review.splits.map((s) => `${s.matter_number} ${pct(Number(s.share))}`).join(" / ") : null;
  try {
    await api(`/reviews/${current.review.id}/feedback`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ corrections: [{ field, cori_value: coriValue === null ? null : String(coriValue), ap_value: $("#fb-value").value }] }) });
    toast("Correction saved.");
    openDocument(current.id);
  } catch (e) { toast(`Could not save: ${e.message}`); }
}

// --- wiring -------------------------------------------------------------------------
document.addEventListener("click", (ev) => {
  const t = ev.target.closest("[data-open],[data-retry],[data-page],[data-tab],#close-detail");
  if (!t) return;
  if (t.dataset.tab) showTab(t.dataset.tab);
  else if (t.dataset.retry) retry(Number(t.dataset.retry));
  else if (t.dataset.page) showPage(current, Number(t.dataset.page));
  else if (t.dataset.open) openDocument(Number(t.dataset.open)).catch((e) => toast(e.message));
  else if (t.id === "close-detail") { $("#detail-panel").hidden = true; current = null; }
});
document.addEventListener("change", (ev) => {
  if (ev.target.classList.contains("pick")) updateSend();
  if (ev.target.id === "select-all") { document.querySelectorAll(".pick:not(:disabled)").forEach((c) => { c.checked = ev.target.checked; }); updateSend(); }
  if (ev.target.id === "upload") upload(ev.target.files);
  if (ev.target.id === "decision-filter") loadReviews();
  if (ev.target.id === "firm") loadDocuments();
});
document.addEventListener("submit", (ev) => { if (ev.target.id === "feedback-form") saveFeedback(ev); });
$("#send").addEventListener("click", sendToCori);

health();
loadDocuments().catch((e) => toast(e.message));
