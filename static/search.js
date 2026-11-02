// Patient-centric search UI — CDA-style nested AND/OR builder.

const OP_LABELS = {
  contains: "Contains",
  equals: "Equals",
  not_equals: "Not equals",
  starts_with: "Starts with",
  in: "In list",
  not_in: "Not in list",
  is_null: "Is empty",
  is_not_null: "Is not empty",
  "=": "=", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">=",
  between: "Between",
};

// Set this once the LLM service is available. When null, "Search with AI"
// falls back to the temporary manual paste box below.
const LLM_ENDPOINT = null;

let FIELDS = [];
let FIELD_MAP = {};
let valueCache = {};

// Root query tree. Group = {op, rules: []}, Rule = {field, op, value}.
let rootGroup = { op: "and", rules: [{ field: "diagnosis", op: "contains", value: "" }] };

let currentPage = 0;
let pageSize = 25;
let lastTotal = 0;

// Query that produced the current results — used to color/cascade dataset cards.
let lastQuery = { op: "and", rules: [] };
let lastIncludeNonTcia = false;
let lastAgeSources = [];
let lastActiveQuery = false;

// Advanced options: age-source priority list, top = highest priority.
// Each entry: {key, label, included}. Sent with every search/detail request.
let ageSourceOrder = [];

// ---------- init ----------

async function init() {
  const fieldsRes = await fetch("/api/fields").then(r => r.json());
  FIELDS = fieldsRes.fields;
  FIELDS.forEach(f => FIELD_MAP[f.key] = f);

  const ageSourcesRes = await fetch("/api/age_sources").then(r => r.json());
  ageSourceOrder = ageSourcesRes.sources.map(s => ({ key: s.key, label: s.label, included: true }));
  renderAgeSources();

  document.getElementById("clear-all").onclick = () => {
    rootGroup = { op: "and", rules: [] };
    render();
  };
  document.getElementById("nl-send").onclick = handleNlSend;
  document.getElementById("nl-apply").onclick = handleNlApply;
  document.getElementById("nl-query").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) handleNlSend();
  });

  document.getElementById("run").onclick = () => { currentPage = 0; runSearch(); };
  document.getElementById("include-non-tcia").onchange = () => { currentPage = 0; runSearch(); };
  document.getElementById("page-size").onchange = (e) => { pageSize = +e.target.value; currentPage = 0; runSearch(); };
  document.getElementById("prev").onclick = () => { if (currentPage > 0) { currentPage--; runSearch(); } };
  document.getElementById("next").onclick = () => {
    if ((currentPage + 1) * pageSize < lastTotal) { currentPage++; runSearch(); }
  };

  render();
  runSearch();

  // Stats aggregate over the whole bundle and can be slow; fetch them
  // independently so a slow or failing /api/stats never blocks the builder
  // or the first search from rendering.
  fetch("/api/stats").then(r => r.json()).then(stats => {
    const fmt = n => (n ?? "?").toLocaleString?.() ?? "?";
    document.getElementById("stats").innerHTML =
      `<strong>TCIA:</strong> ${fmt(stats.tcia_patients)} patients across ${fmt(stats.tcia_collections)} of ${fmt(stats.tcia_datasets)} published datasets ` +
      `<span style="color:#9ca3af">· clinical-only also indexed: ${fmt(stats.clinical_only_patients)} · public DICOM ${fmt(stats.has_public_dicom)} · clinical ${fmt(stats.has_clinical)}</span>`;
    const nonTciaEl = document.getElementById("non-tcia-count");
    if (nonTciaEl) nonTciaEl.textContent = `(${fmt(stats.clinical_only_patients)})`;
  }).catch(() => {
    document.getElementById("stats").textContent = "stats unavailable";
  });
}

// ---------- advanced options: age source priority ----------

function ageSourcesPayload() {
  return ageSourceOrder.map(({ key, included }) => ({ key, included }));
}

function renderAgeSources() {
  const list = document.getElementById("age-source-list");
  if (!list) return;
  list.innerHTML = "";

  const move = (i, delta) => {
    const j = i + delta;
    if (j < 0 || j >= ageSourceOrder.length) return;
    [ageSourceOrder[i], ageSourceOrder[j]] = [ageSourceOrder[j], ageSourceOrder[i]];
    renderAgeSources();
    currentPage = 0;
    runSearch();
  };

  ageSourceOrder.forEach((item, i) => {
    const li = document.createElement("li");
    li.className = "age-source-row" + (item.included ? "" : " excluded");

    const rank = document.createElement("span");
    rank.className = "age-source-rank";
    rank.textContent = `${i + 1}.`;
    li.appendChild(rank);

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = item.included;
    cb.title = "Include this source when computing age";
    cb.onchange = () => {
      item.included = cb.checked;
      renderAgeSources();
      currentPage = 0;
      runSearch();
    };
    li.appendChild(cb);

    const label = document.createElement("span");
    label.className = "age-source-label";
    label.textContent = item.label;
    li.appendChild(label);

    const up = document.createElement("button");
    up.type = "button";
    up.className = "btn ghost small";
    up.textContent = "▲";
    up.title = "Raise priority";
    up.disabled = i === 0;
    up.onclick = () => move(i, -1);
    li.appendChild(up);

    const down = document.createElement("button");
    down.type = "button";
    down.className = "btn ghost small";
    down.textContent = "▼";
    down.title = "Lower priority";
    down.disabled = i === ageSourceOrder.length - 1;
    down.onclick = () => move(i, 1);
    li.appendChild(down);

    list.appendChild(li);
  });
}

// ---------- natural language search ----------

async function handleNlSend() {
  const status = document.getElementById("nl-status");
  const text = document.getElementById("nl-query").value.trim();
  if (!text) { status.textContent = "Type a description first."; return; }

  if (!LLM_ENDPOINT) {
    // Dummy interaction until the LLM URL is wired up. Reveal the temporary
    // paste box so results can be supplied by hand.
    status.textContent = "No LLM endpoint configured yet — paste the JSON response below.";
    const manual = document.getElementById("nl-manual");
    manual.open = true;
    document.getElementById("nl-json").focus();
    return;
  }

  status.textContent = "Asking the assistant…";
  try {
    const res = await fetch(LLM_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: text }),
    }).then(r => r.json());
    // The LLM is expected to return a query tree (or {query: {...}}).
    applyLlmQuery(res, status);
  } catch (e) {
    status.textContent = `error: ${e.message}`;
  }
}

function handleNlApply() {
  const status = document.getElementById("nl-json-status");
  const raw = document.getElementById("nl-json").value.trim();
  if (!raw) { status.textContent = "Paste a JSON response first."; return; }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (e) {
    status.textContent = `invalid JSON: ${e.message}`;
    return;
  }
  applyLlmQuery(parsed, status);
}

// Accept a few reasonable shapes and load them into the builder:
//   {op, rules:[...]}            — a full query tree
//   {query: {op, rules:[...]}}   — wrapped tree
//   [ {field,op,value}, ... ]    — a flat list of conditions (AND-joined)
function applyLlmQuery(data, status) {
  let tree = data && data.query ? data.query : data;
  if (Array.isArray(tree)) tree = { op: "and", rules: tree };
  if (!tree || typeof tree !== "object" || !Array.isArray(tree.rules)) {
    status.textContent = "Unrecognized format — expected {op, rules:[…]}.";
    return;
  }

  const warnings = [];
  const normalized = normalizeGroup(tree, warnings);

  rootGroup = normalized;
  render();
  currentPage = 0;
  runSearch();

  const summary = `Loaded ${countRules(normalized)} condition(s).`;
  status.textContent = warnings.length ? `${summary} Skipped: ${warnings.join("; ")}` : summary;
}

function normalizeGroup(node, warnings) {
  const op = String(node.op || "and").toLowerCase() === "or" ? "or" : "and";
  const rules = [];
  for (const child of node.rules || []) {
    if (child && Array.isArray(child.rules)) {
      rules.push(normalizeGroup(child, warnings));
    } else {
      const r = normalizeRule(child, warnings);
      if (r) rules.push(r);
    }
  }
  return { op, rules };
}

function normalizeRule(rule, warnings) {
  if (!rule || !rule.field) { warnings.push("rule with no field"); return null; }
  const spec = FIELD_MAP[rule.field];
  if (!spec) { warnings.push(`unknown field "${rule.field}"`); return null; }
  let op = rule.op || spec.ops[0];
  if (!spec.ops.includes(op)) {
    warnings.push(`op "${op}" invalid for ${rule.field}`);
    op = spec.ops[0];
  }
  let value = rule.value;
  if (spec.type === "number" && value != null && op !== "between" && !Array.isArray(value)) {
    const n = Number(value);
    if (!Number.isNaN(n)) value = n;
  }
  if (spec.type === "bool") value = value === true || value === "true" || value === 1;
  return { field: rule.field, op, value: value ?? "" };
}

// ---------- builder rendering ----------

function render() {
  const root = document.getElementById("builder");
  root.innerHTML = "";
  root.appendChild(renderGroup(rootGroup, null));
  document.getElementById("rule-count").textContent = `(${countRules(rootGroup)})`;
}

function countRules(node) {
  if (node.rules) return node.rules.reduce((a, r) => a + countRules(r), 0);
  return 1;
}

function renderGroup(group, parent) {
  const el = document.createElement("div");
  el.className = "group";

  const label = document.createElement("div");
  label.className = "group-label";
  label.textContent = group.op.toUpperCase();
  label.title = "Click to toggle AND/OR";
  label.onclick = () => { group.op = group.op === "and" ? "or" : "and"; render(); };
  el.appendChild(label);

  if (parent) {
    const rm = document.createElement("button");
    rm.className = "group-remove";
    rm.textContent = "×";
    rm.title = "Remove group";
    rm.onclick = () => { parent.rules = parent.rules.filter(r => r !== group); render(); };
    el.appendChild(rm);
  }

  for (const child of group.rules) {
    if (child.rules) {
      el.appendChild(renderGroup(child, group));
    } else {
      el.appendChild(renderRule(child, group));
    }
  }

  const actions = document.createElement("div");
  actions.className = "add-row";
  const addCond = document.createElement("button");
  addCond.className = "btn";
  addCond.textContent = "Add Condition";
  addCond.onclick = () => {
    group.rules.push({ field: FIELDS[0].key, op: FIELDS[0].ops[0], value: "" });
    render();
  };
  actions.appendChild(addCond);

  const addGroup = document.createElement("button");
  addGroup.className = "btn";
  addGroup.textContent = "Add Group";
  addGroup.onclick = () => {
    group.rules.push({ op: "and", rules: [{ field: FIELDS[0].key, op: FIELDS[0].ops[0], value: "" }] });
    render();
  };
  actions.appendChild(addGroup);

  el.appendChild(actions);
  return el;
}

function renderRule(rule, parent) {
  const el = document.createElement("div");
  el.className = "rule";

  const fieldSel = document.createElement("select");
  fieldSel.className = "field";
  for (const f of FIELDS) {
    const o = document.createElement("option");
    o.value = f.key; o.textContent = f.label;
    if (f.key === rule.field) o.selected = true;
    fieldSel.appendChild(o);
  }
  fieldSel.onchange = (e) => {
    rule.field = e.target.value;
    const spec = FIELD_MAP[rule.field];
    rule.op = spec.ops[0];
    rule.value = spec.type === "number" ? "" : "";
    render();
  };
  el.appendChild(fieldSel);

  const opSel = document.createElement("select");
  opSel.className = "op";
  const spec = FIELD_MAP[rule.field];
  for (const op of spec.ops) {
    const o = document.createElement("option");
    o.value = op; o.textContent = OP_LABELS[op] || op;
    if (op === rule.op) o.selected = true;
    opSel.appendChild(o);
  }
  opSel.onchange = (e) => { rule.op = e.target.value; render(); };
  el.appendChild(opSel);

  // Value input depends on field type and op
  const valEl = makeValueInput(rule, spec);
  el.appendChild(valEl);

  const nest = document.createElement("button");
  nest.className = "nest";
  nest.textContent = ">";
  nest.title = "Wrap in nested group";
  nest.onclick = () => {
    const idx = parent.rules.indexOf(rule);
    parent.rules[idx] = { op: "and", rules: [rule] };
    render();
  };
  el.appendChild(nest);

  const rm = document.createElement("button");
  rm.className = "remove";
  rm.textContent = "×";
  rm.title = "Remove condition";
  rm.onclick = () => { parent.rules = parent.rules.filter(r => r !== rule); render(); };
  el.appendChild(rm);

  return el;
}

function makeValueInput(rule, spec) {
  if (rule.op === "is_null" || rule.op === "is_not_null") {
    const span = document.createElement("span");
    span.className = "value";
    span.style.border = "none";
    span.textContent = "—";
    return span;
  }

  if (spec.type === "bool") {
    const sel = document.createElement("select");
    sel.className = "value";
    for (const v of [{ v: true, l: "Yes" }, { v: false, l: "No" }]) {
      const o = document.createElement("option");
      o.value = String(v.v); o.textContent = v.l;
      if (Boolean(rule.value) === v.v) o.selected = true;
      sel.appendChild(o);
    }
    sel.onchange = (e) => { rule.value = e.target.value === "true"; };
    if (rule.value === "" || rule.value === undefined) rule.value = true;
    return sel;
  }

  if (spec.type === "enum") {
    const sel = document.createElement("select");
    sel.className = "value";
    sel.innerHTML = `<option value="">— loading —</option>`;
    loadValues(rule.field).then(values => {
      sel.innerHTML = "";
      const placeholder = document.createElement("option");
      placeholder.value = ""; placeholder.textContent = "— select —";
      sel.appendChild(placeholder);
      for (const v of values) {
        const o = document.createElement("option");
        o.value = v.value; o.textContent = `${v.value} (${v.count.toLocaleString()})`;
        if (rule.value === v.value) o.selected = true;
        sel.appendChild(o);
      }
    });
    sel.onchange = (e) => { rule.value = e.target.value; };
    return sel;
  }

  if (spec.type === "number" && rule.op === "between") {
    const wrap = document.createElement("span");
    wrap.className = "value";
    wrap.style.border = "none";
    wrap.style.display = "flex"; wrap.style.gap = "0.5rem";
    const v = Array.isArray(rule.value) ? rule.value : ["", ""];
    rule.value = v;
    const a = document.createElement("input");
    a.type = "number"; a.placeholder = "min"; a.value = v[0]; a.className = "value"; a.style.flex = "1";
    a.oninput = (e) => { rule.value[0] = e.target.value === "" ? "" : +e.target.value; };
    const b = document.createElement("input");
    b.type = "number"; b.placeholder = "max"; b.value = v[1]; b.className = "value"; b.style.flex = "1";
    b.oninput = (e) => { rule.value[1] = e.target.value === "" ? "" : +e.target.value; };
    wrap.appendChild(a); wrap.appendChild(b);
    return wrap;
  }

  const inp = document.createElement("input");
  inp.className = "value";
  inp.type = spec.type === "number" ? "number" : "text";
  inp.value = rule.value ?? "";
  inp.placeholder = spec.type === "number" ? "value" : "search…";
  inp.oninput = (e) => {
    rule.value = spec.type === "number" ? (e.target.value === "" ? "" : +e.target.value) : e.target.value;
  };

  if (spec.type === "text") {
    const listId = `datalist-${spec.column || rule.field}`;
    inp.setAttribute("list", listId);
    let datalist = document.getElementById(listId);
    if (!datalist) {
      datalist = document.createElement("datalist");
      datalist.id = listId;
      document.body.appendChild(datalist);
    }
    loadValues(rule.field).then(values => {
      datalist.innerHTML = "";
      for (const v of values) {
        const o = document.createElement("option");
        o.value = v.value;
        o.label = `${v.value} (${v.count.toLocaleString()})`;
        datalist.appendChild(o);
      }
    });
  }

  return inp;
}

async function loadValues(field) {
  if (valueCache[field]) return valueCache[field];
  const res = await fetch(`/api/values?field=${encodeURIComponent(field)}`).then(r => r.json());
  valueCache[field] = res.values || [];
  return valueCache[field];
}

// ---------- search ----------

function cleanQuery(node) {
  if (node.rules) {
    const rules = node.rules.map(cleanQuery).filter(Boolean);
    if (!rules.length) return null;
    return { op: node.op, rules };
  }
  if (node.value === "" || node.value === undefined || node.value === null) {
    if (node.op === "is_null" || node.op === "is_not_null") {
      return { field: node.field, op: node.op };
    }
    return null;
  }
  if (Array.isArray(node.value) && node.value.some(v => v === "" || v === null || v === undefined)) {
    return null;
  }
  return { field: node.field, op: node.op, value: node.value };
}

async function runSearch() {
  const status = document.getElementById("status");
  status.textContent = "searching…";
  const cleaned = cleanQuery(rootGroup) || { op: "and", rules: [] };
  const includeNonTcia = document.getElementById("include-non-tcia").checked;
  const body = {
    query: cleaned, limit: pageSize, offset: currentPage * pageSize,
    include_non_tcia: includeNonTcia, age_sources: ageSourcesPayload(),
  };

  // Remember what produced these results; match status is query-dependent, so
  // drop the per-patient dataset cache (selections themselves persist).
  lastQuery = cleaned;
  lastIncludeNonTcia = includeNonTcia;
  lastAgeSources = body.age_sources;
  lastActiveQuery = Array.isArray(cleaned.rules) && cleaned.rules.length > 0;
  patientDatasetsCache = {};
  try {
    const res = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(r => r.json());
    if (res.error) { status.textContent = `error: ${res.error}`; return; }
    lastTotal = res.total;
    renderResults(res);
    status.textContent = `${res.total.toLocaleString()} matches (${res.distinct_patients.toLocaleString()} distinct patients)`;
  } catch (e) {
    status.textContent = `error: ${e.message}`;
  }
}

function renderResults(res) {
  document.getElementById("total").textContent = res.total.toLocaleString();
  // `total` counts (patient, collection) membership rows, which over-counts
  // anyone matched in multiple collections — show the deduplicated figure
  // alongside it rather than implying they're the same number.
  const distinctEl = document.getElementById("distinct-total");
  if (distinctEl) {
    distinctEl.textContent = res.total === res.distinct_patients
      ? ""
      : ` (${res.distinct_patients.toLocaleString()} distinct patients)`;
  }
  const thead = document.querySelector("#results thead");
  const tbody = document.querySelector("#results tbody");
  thead.innerHTML = "";
  tbody.innerHTML = "";

  const tr = document.createElement("tr");
  const thSelect = document.createElement("th");
  thSelect.className = "select-col";
  tr.appendChild(thSelect);
  const thExpand = document.createElement("th");
  thExpand.className = "expand-col";
  tr.appendChild(thExpand);
  for (const c of res.columns) {
    const th = document.createElement("th");
    th.textContent = c;
    tr.appendChild(th);
  }
  thead.appendChild(tr);

  const colspan = res.columns.length + 2;
  for (const row of res.rows) {
    const r = document.createElement("tr");

    const tdSel = document.createElement("td");
    tdSel.className = "select-cell";
    const pcb = document.createElement("input");
    pcb.type = "checkbox";
    pcb.className = "patient-check";
    pcb.dataset.key = rowKey(row);
    pcb.title = "Select this patient (and all its collections)";
    pcb.onchange = () => onPatientToggle(row, pcb);
    tdSel.appendChild(pcb);
    r.appendChild(tdSel);

    const tdEx = document.createElement("td");
    tdEx.className = "expand-cell";
    const btn = document.createElement("button");
    btn.className = "expander";
    btn.textContent = "▶";
    btn.title = "Show the datasets this patient comes from";
    btn.onclick = () => toggleDetail(r, btn, row, colspan);
    tdEx.appendChild(btn);
    r.appendChild(tdEx);

    for (const c of res.columns) {
      const td = document.createElement("td");
      const v = row[c];
      if (c === "has_public_dicom" || c === "has_clinical" || c === "has_controlled_data" || c === "has_public_non_dicom" || c === "has_imaging") {
        td.className = "checkmark " + (v ? "yes" : "no");
        td.textContent = v ? "✓" : "—";
      } else if (v === null || v === undefined || v === "") {
        td.textContent = "";
        td.style.color = "#ccc";
      } else {
        const s = String(v);
        td.textContent = s.length > 80 ? s.slice(0, 80) + "…" : s;
        td.title = s;
      }
      r.appendChild(td);
    }
    tbody.appendChild(r);
  }

  const start = res.offset + 1;
  const end = Math.min(res.offset + res.rows.length, res.total);
  document.getElementById("page-info").textContent = res.total ? `${start}–${end} of ${res.total.toLocaleString()}` : "no results";
  document.getElementById("prev").disabled = res.offset === 0;
  document.getElementById("next").disabled = end >= res.total;

  refreshSelection();
}

// ---------- selection state ----------
// A selection is a set of (person, collection) pairs. The patient checkbox is
// the parent: checking it selects every collection for that person (fetched
// lazily); the collection checkboxes in the expand panel are the children.
//
// Rows are keyed by `participant_key` — the bundle's curated, evidence-backed
// person identity — not by the raw displayed patient_id, since the same-looking
// bare ID in two different collections is not assumed to be the same person
// (see /api/patient_datasets). Clinical-only rows (no participant_key) fall
// back to a (collection, patient_id) composite key.

function rowKey(row) {
  return row.participant_key || `clinical:${row.collection ?? ""}|${row.patient_id ?? ""}`;
}

let patientDatasetsCache = {};     // row key -> datasets[] (from the endpoint)
const selected = new Map();        // row key -> Set(collection)

async function loadPatientDatasets(row) {
  const key = rowKey(row);
  if (patientDatasetsCache[key]) return patientDatasetsCache[key];
  const res = await fetch("/api/patient_datasets", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      participant_key: row.participant_key ?? "",
      patient_id: row.patient_id ?? "", collection: row.collection ?? "",
      query: lastQuery, include_non_tcia: lastIncludeNonTcia, age_sources: lastAgeSources,
    }),
  }).then(r => r.json());
  patientDatasetsCache[key] = res.datasets || [];
  return patientDatasetsCache[key];
}

async function onPatientToggle(row, checkbox) {
  const key = rowKey(row);
  if (checkbox.checked) {
    const ds = await loadPatientDatasets(row);
    // Only the collections that match the active search (all, if no filter).
    const chosen = ds.filter(d => d.matches_search).map(d => d.collection);
    if (chosen.length) selected.set(key, new Set(chosen));
    else selected.delete(key);
  } else {
    selected.delete(key);
  }
  refreshSelection();
}

function onCollectionToggle(key, coll, checkbox) {
  let set = selected.get(key);
  if (!set) { set = new Set(); selected.set(key, set); }
  if (checkbox.checked) set.add(coll); else set.delete(coll);
  if (set.size === 0) selected.delete(key);
  refreshSelection();
}

function refreshSelection() {
  document.querySelectorAll(".patient-check").forEach(cb => {
    const set = selected.get(cb.dataset.key);
    const total = patientDatasetsCache[cb.dataset.key]?.length;
    if (!set || set.size === 0) {
      cb.checked = false; cb.indeterminate = false;
    } else if (total != null && set.size >= total) {
      cb.checked = true; cb.indeterminate = false;
    } else {
      cb.checked = false; cb.indeterminate = true;
    }
  });
  document.querySelectorAll(".collection-check").forEach(cb => {
    cb.checked = !!selected.get(cb.dataset.key)?.has(cb.dataset.coll);
  });
  let patients = 0, colls = 0;
  selected.forEach(set => { if (set.size) { patients++; colls += set.size; } });
  const el = document.getElementById("selection-info");
  if (el) el.textContent = patients
    ? `${patients} patient${patients > 1 ? "s" : ""}, ${colls} collection${colls > 1 ? "s" : ""} selected · `
    : "";
}

// ---------- expandable per-patient dataset detail ----------

async function toggleDetail(rowEl, btn, row, colspan) {
  const next = rowEl.nextElementSibling;
  if (next && next.classList.contains("detail-row")) {
    next.remove();
    btn.textContent = "▶";
    btn.classList.remove("open");
    return;
  }
  btn.textContent = "▼";
  btn.classList.add("open");

  const detail = document.createElement("tr");
  detail.className = "detail-row";
  const td = document.createElement("td");
  td.colSpan = colspan;
  td.innerHTML = `<div class="detail-loading">loading dataset info…</div>`;
  detail.appendChild(td);
  rowEl.after(detail);

  try {
    const datasets = await loadPatientDatasets(row);
    td.innerHTML = "";
    td.appendChild(renderPatientDatasets(row, datasets));
    refreshSelection();
  } catch (e) {
    td.innerHTML = `<div class="detail-loading">error: ${e.message}</div>`;
  }
}

const SOURCE_LABELS = [
  ["has_public_dicom", "Public DICOM (IDC)"], ["has_public_non_dicom", "Public non-DICOM"],
  ["has_controlled_data", "Controlled"], ["has_clinical", "Clinical"],
];

function renderPatientDatasets(row, datasets) {
  const wrap = document.createElement("div");
  wrap.className = "detail-panel";

  const head = document.createElement("div");
  head.className = "detail-head";
  let headText = `Patient ${row.patient_id} — in ${datasets.length} collection${datasets.length === 1 ? "" : "s"}`;
  if (lastActiveQuery) {
    const n = datasets.filter(d => d.matches_search).length;
    headText += ` · ${n} match your search (green)`;
  }
  head.textContent = headText;
  wrap.appendChild(head);

  if (!datasets.length) {
    wrap.appendChild(document.createTextNode("No dataset info available."));
    return wrap;
  }

  for (const d of datasets) {
    const card = document.createElement("div");
    card.className = "ds-card" + (d.is_current ? " current" : "")
      + (lastActiveQuery ? (d.matches_search ? " match" : " nomatch") : "");

    const sources = SOURCE_LABELS.filter(([k]) => d[k]).map(([, l]) => l).join(", ");
    const fields = [
      ["Title", d.title],
      ["Sources", sources],
      ["Diagnosis", d.diagnosis],
      ["Cancer type", d.cancer_types],
      ["Modalities", d.modalities],
      ["Stage", d.stage],
      ["Grade", d.grade],
      ["Vital status", d.vital_status],
      ["Dataset subjects", d.subjects],
      ["Program", d.program],
    ].filter(([, v]) => v !== null && v !== undefined && v !== "");

    const titleEl = document.createElement("div");
    titleEl.className = "ds-title";
    const name = document.createElement("span");
    name.className = "ds-name";

    const ccb = document.createElement("input");
    ccb.type = "checkbox";
    ccb.className = "collection-check";
    ccb.dataset.key = rowKey(row);
    ccb.dataset.coll = d.collection;
    ccb.title = "Select this collection for this patient";
    ccb.onchange = () => onCollectionToggle(rowKey(row), d.collection, ccb);
    name.appendChild(ccb);
    name.appendChild(document.createTextNode(" " + d.collection));
    if (d.is_current) {
      const badge = document.createElement("span");
      badge.className = "ds-current";
      badge.textContent = "current row";
      name.appendChild(document.createTextNode(" "));
      name.appendChild(badge);
    }
    titleEl.appendChild(name);

    const links = document.createElement("span");
    links.className = "ds-link";
    if (d.link) links.appendChild(makeLink(d.link, "TCIA page ↗"));
    if (d.doi) {
      if (d.link) links.appendChild(document.createTextNode(" · "));
      links.appendChild(makeLink(`https://doi.org/${encodeURIComponent(d.doi)}`, d.doi));
    }
    titleEl.appendChild(links);
    card.appendChild(titleEl);

    const dl = document.createElement("dl");
    dl.className = "ds-fields";
    for (const [k, v] of fields) {
      const dt = document.createElement("dt"); dt.textContent = k;
      const dd = document.createElement("dd"); dd.textContent = String(v);
      dl.appendChild(dt); dl.appendChild(dd);
    }
    card.appendChild(dl);
    wrap.appendChild(card);
  }
  return wrap;
}

function makeLink(href, text) {
  const a = document.createElement("a");
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener";
  a.textContent = text;
  return a;
}

init();
