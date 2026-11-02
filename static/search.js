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

// "Select all N matches" bulk mode — see the selection-state section below.
let selectAllActive = false;
let selectAllScope = "matching"; // "matching" | "all" — chosen once via a momentary popover
const bulkOverrides = new Map(); // "patient_id␟collection" -> include (only the exceptions)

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
    resetBulkSelection();
    render();
  };
  document.getElementById("nl-send").onclick = handleNlSend;
  document.getElementById("nl-apply").onclick = handleNlApply;
  document.getElementById("nl-query").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) handleNlSend();
  });

  document.getElementById("run").onclick = () => { resetBulkSelection(); currentPage = 0; runSearch(); };
  document.getElementById("include-non-tcia").onchange = () => {
    resetBulkSelection(); currentPage = 0; scheduleLiveCount(); runSearch();
  };
  document.getElementById("page-size").onchange = (e) => { pageSize = +e.target.value; currentPage = 0; runSearch(); };
  document.getElementById("prev").onclick = () => { if (currentPage > 0) { currentPage--; runSearch(); } };
  document.getElementById("next").onclick = () => {
    if ((currentPage + 1) * pageSize < lastTotal) { currentPage++; runSearch(); }
  };
  document.getElementById("generate-manifest").onclick = handleGenerateManifest;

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
  scheduleLiveCount();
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
    sel.onchange = (e) => { rule.value = e.target.value === "true"; scheduleLiveCount(); };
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
    sel.onchange = (e) => { rule.value = e.target.value; scheduleLiveCount(); };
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
    a.oninput = (e) => { rule.value[0] = e.target.value === "" ? "" : +e.target.value; scheduleLiveCount(); };
    const b = document.createElement("input");
    b.type = "number"; b.placeholder = "max"; b.value = v[1]; b.className = "value"; b.style.flex = "1";
    b.oninput = (e) => { rule.value[1] = e.target.value === "" ? "" : +e.target.value; scheduleLiveCount(); };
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
    scheduleLiveCount();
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

// ---------- live match-count preview ----------
// As the builder tree changes, debounce a cheap count-only request so the user
// sees roughly how many patients the query-in-progress matches before
// clicking Search.

let liveCountTimer = null;
let liveCountSeq = 0;

function scheduleLiveCount() {
  clearTimeout(liveCountTimer);
  liveCountTimer = setTimeout(fetchLiveCount, 300);
}

async function fetchLiveCount() {
  const el = document.getElementById("live-count");
  if (!el) return;
  const cleaned = cleanQuery(rootGroup) || { op: "and", rules: [] };
  const includeNonTcia = document.getElementById("include-non-tcia").checked;

  const seq = ++liveCountSeq;
  el.textContent = "…";
  el.classList.add("loading");
  try {
    const res = await fetch("/api/count", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: cleaned, include_non_tcia: includeNonTcia, age_sources: ageSourcesPayload() }),
    }).then(r => r.json());
    if (seq !== liveCountSeq) return; // superseded by a later edit
    el.classList.remove("loading");
    if (res.error) { el.textContent = ""; return; }
    const suffix = res.total === res.distinct_patients ? "" : ` (${res.distinct_patients.toLocaleString()} distinct patients)`;
    el.textContent = `${res.total.toLocaleString()} matches${suffix}`;
  } catch (e) {
    if (seq !== liveCountSeq) return;
    el.classList.remove("loading");
    el.textContent = "";
  }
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
    renderQuerySummary(lastQuery, lastIncludeNonTcia);
    // Match counts live in the live-count preview (updates as you type) and the
    // results header above the table — repeating them here, only updated on
    // search, was redundant and could go stale relative to the live one.
    status.textContent = "";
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
  const selectAllCb = document.createElement("input");
  selectAllCb.type = "checkbox";
  selectAllCb.id = "select-all-matches";
  selectAllCb.title = "Select all matches (every page), not just this one";
  selectAllCb.checked = selectAllActive;
  selectAllCb.onchange = () => onSelectAllHeaderChange(selectAllCb);
  thSelect.appendChild(selectAllCb);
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
    pcb.dataset.pid = row.patient_id ?? "";
    pcb.dataset.collection = row.collection ?? "";
    pcb.title = selectAllActive
      ? "Included in the bulk selection — uncheck to leave this one out"
      : "Select this patient (and all its collections)";
    pcb.onchange = () => {
      if (selectAllActive) bulkToggle(row.patient_id, row.collection, true, pcb.checked);
      else onPatientToggle(row, pcb);
    };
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

// ---------- query summary (human-readable recap above the results) ----------
// Renders the query that produced the *current* results (lastQuery/
// lastIncludeNonTcia, set by runSearch) as chips joined by AND/OR connectors,
// with nested groups shown as a bracketed cluster — a readable counterpart to
// the raw rule tree in the builder above.

const NUM_SYMBOLS = { "=": "=", "!=": "≠", "<": "<", "<=": "≤", ">": ">", ">=": "≥" };
const TEXT_VERBS = { contains: "contains", starts_with: "starts with", equals: "is", not_equals: "is not" };

function describeRule(rule) {
  const spec = FIELD_MAP[rule.field];
  const label = spec ? spec.label : rule.field;
  const op = rule.op;

  if (op === "is_null") return `${label} is empty`;
  if (op === "is_not_null") return `${label} is set`;

  if (spec && spec.type === "bool") {
    const truthy = rule.value === true || rule.value === "true" || rule.value === 1;
    return truthy ? label : `Not ${label.charAt(0).toLowerCase()}${label.slice(1)}`;
  }

  if (spec && spec.type === "number" && op === "between") {
    const v = Array.isArray(rule.value) ? rule.value : ["", ""];
    return `${label} between ${v[0]} and ${v[1]}`;
  }

  if (Array.isArray(rule.value)) {
    const joined = rule.value.map(v => `"${v}"`).join(", ");
    if (op === "contains") return `${label} contains any of ${joined}`;
    return `${label} is ${op === "not_in" ? "not " : ""}one of ${joined}`;
  }

  if (spec && spec.type === "number" && NUM_SYMBOLS[op]) {
    return `${label} ${NUM_SYMBOLS[op]} ${rule.value}`;
  }

  const verb = TEXT_VERBS[op] || op;
  const val = spec && spec.type === "text" ? `"${rule.value}"` : rule.value;
  return `${label} ${verb} ${val}`;
}

function renderSummaryGroup(group, nested) {
  const wrap = document.createElement("span");
  wrap.className = nested ? "qs-group qs-group-nested" : "qs-group";
  group.rules.forEach((node, i) => {
    if (i > 0) {
      const conn = document.createElement("span");
      conn.className = "qs-connector";
      conn.textContent = group.op === "or" ? "or" : "and";
      wrap.appendChild(conn);
    }
    if (node.rules) {
      wrap.appendChild(renderSummaryGroup(node, true));
    } else {
      const chip = document.createElement("span");
      chip.className = "qs-chip";
      chip.textContent = describeRule(node);
      wrap.appendChild(chip);
    }
  });
  return wrap;
}

function renderQuerySummary(query, includeNonTcia) {
  const el = document.getElementById("query-summary");
  if (!el) return;
  el.innerHTML = "";
  el.classList.remove("empty");

  const hasRules = query && Array.isArray(query.rules) && query.rules.length > 0;
  if (!hasRules && !includeNonTcia) {
    el.classList.add("empty");
    el.textContent = "Showing all patients — no filters applied.";
    return;
  }

  const label = document.createElement("span");
  label.className = "qs-label";
  label.textContent = "Showing:";
  el.appendChild(label);

  if (hasRules) el.appendChild(renderSummaryGroup(query, false));

  if (includeNonTcia) {
    const chip = document.createElement("span");
    chip.className = "qs-chip qs-chip-muted";
    chip.textContent = "including clinical-only patients";
    el.appendChild(chip);
  }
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

// ---------- "select all N matches" bulk mode ----------
// Everything matching the search is included by default (scope "matching": just
// the rows that satisfy the query, same as the table; scope "all": every
// collection each matched patient belongs to — resolved server-side via the
// bundle's curated participant_group_id). Any row/collection checkbox can still
// be toggled to carve out an exception — `bulkOverrides` remembers only the
// exceptions, not the whole (potentially 100k-row) selection. Pairs are keyed by
// the raw (patient_id, collection) shown in that row, not by participant_key —
// unlike the explicit-selection `selected` map, this travels straight to
// /api/manifest's bulk resolution, which works in those terms.

function resetBulkSelection() {
  selectAllActive = false;
  bulkOverrides.clear();
}

function bulkKey(pid, coll) { return `${pid}␟${coll}`; }

// Default inclusion for a given row absent any override. Main-table rows always
// satisfy the active query by construction; only expand-panel rows carry a real
// matches_search flag, which only matters when scope is "matching".
function bulkDefaultIncluded(matchesSearch) {
  return selectAllScope === "all" ? true : matchesSearch !== false;
}

function bulkIsIncluded(pid, coll, matchesSearch) {
  const k = bulkKey(pid, coll);
  return bulkOverrides.has(k) ? bulkOverrides.get(k) : bulkDefaultIncluded(matchesSearch);
}

function bulkToggle(pid, coll, matchesSearch, checked) {
  const k = bulkKey(pid, coll);
  if (checked === bulkDefaultIncluded(matchesSearch)) bulkOverrides.delete(k);
  else bulkOverrides.set(k, checked);
  refreshSelection();
}

// The header checkbox asks which collections to include exactly once, at the
// moment it's turned on, via a small popover — not a permanently-visible control.
function onSelectAllHeaderChange(checkbox) {
  if (!checkbox.checked) {
    resetBulkSelection();
    refreshSelection();
    return;
  }
  showSelectAllScopePopover(checkbox,
    (scope) => { selectAllScope = scope; selectAllActive = true; bulkOverrides.clear(); refreshSelection(); },
    () => { checkbox.checked = false; },
  );
}

function showSelectAllScopePopover(anchorEl, onChoose, onCancel) {
  document.getElementById("select-all-popover")?.remove();

  const pop = document.createElement("div");
  pop.id = "select-all-popover";
  pop.className = "select-all-popover";

  const label = document.createElement("div");
  label.className = "select-all-popover-label";
  label.textContent = "Include which collections?";
  pop.appendChild(label);

  let resolved = false;
  const choose = (value) => { resolved = true; cleanup(); onChoose(value); };
  const mkBtn = (text, value) => {
    const b = document.createElement("button");
    b.className = "btn";
    b.textContent = text;
    b.onclick = (e) => { e.stopPropagation(); choose(value); };
    return b;
  };
  pop.appendChild(mkBtn("Matching collections only", "matching"));
  pop.appendChild(mkBtn("All collections per patient", "all"));

  function onDocMouseDown(e) {
    if (!pop.contains(e.target) && e.target !== anchorEl) { cleanup(); if (!resolved) onCancel(); }
  }
  function cleanup() {
    document.removeEventListener("mousedown", onDocMouseDown, true);
    pop.remove();
  }
  // Deferred so the click that opened the popover doesn't also close it.
  setTimeout(() => document.addEventListener("mousedown", onDocMouseDown, true), 0);

  anchorEl.parentElement.appendChild(pop);
}

function refreshSelection() {
  const selectAllCb = document.getElementById("select-all-matches");
  if (selectAllCb) selectAllCb.checked = selectAllActive;

  document.querySelectorAll(".patient-check").forEach(cb => {
    if (selectAllActive) {
      cb.checked = bulkIsIncluded(cb.dataset.pid, cb.dataset.collection, true);
      cb.indeterminate = false;
      return;
    }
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
    if (selectAllActive) {
      cb.checked = bulkIsIncluded(cb.dataset.pid, cb.dataset.coll, cb.dataset.matches === "true");
      return;
    }
    cb.checked = !!selected.get(cb.dataset.key)?.has(cb.dataset.coll);
  });

  const el = document.getElementById("selection-info");
  if (!el) return;
  if (selectAllActive) {
    let excluded = 0, added = 0;
    bulkOverrides.forEach(v => { if (v) added++; else excluded++; });
    const scopeLabel = selectAllScope === "all" ? "all collections" : "matching collections";
    let txt = `All ${lastTotal.toLocaleString()} matches selected (${scopeLabel})`;
    if (excluded) txt += `, ${excluded} excluded`;
    if (added) txt += `, ${added} added`;
    el.textContent = txt + " · ";
    return;
  }
  let patients = 0, colls = 0;
  selected.forEach(set => { if (set.size) { patients++; colls += set.size; } });
  el.textContent = patients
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
    ccb.dataset.pid = d.patient_id;
    ccb.dataset.matches = String(!!d.matches_search);
    ccb.title = selectAllActive
      ? "Included in the bulk selection — uncheck to leave this one out"
      : "Select this collection for this patient";
    ccb.onchange = () => {
      if (selectAllActive) bulkToggle(d.patient_id, d.collection, !!d.matches_search, ccb.checked);
      else onCollectionToggle(rowKey(row), d.collection, ccb);
    };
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

// ---------- manifest generation ----------
// Builds a download manifest for the current selection: each (patient_id,
// collection) pair resolves server-side to real DICOM SeriesInstanceUIDs where
// available, falling back to a direct asset URL, falling back to the
// collection's TCIA page — see app.py's _build_manifest.

async function handleGenerateManifest() {
  const status = document.getElementById("manifest-status");
  let body;

  if (selectAllActive) {
    const overrides = [];
    bulkOverrides.forEach((include, key) => {
      const i = key.indexOf("␟");
      overrides.push({ patient_id: key.slice(0, i), collection: key.slice(i + 1), include });
    });
    body = {
      query: lastQuery, include_non_tcia: lastIncludeNonTcia, age_sources: lastAgeSources,
      scope: selectAllScope, overrides,
    };
  } else {
    const selection = [];
    selected.forEach((collections, key) => {
      const ds = patientDatasetsCache[key] || [];
      for (const d of ds) {
        if (collections.has(d.collection)) selection.push({ patient_id: d.patient_id, collection: d.collection });
      }
    });
    if (!selection.length) {
      status.textContent = "Select at least one patient first.";
      return;
    }
    body = { selection };
  }

  status.textContent = "Generating manifest…";
  try {
    const res = await fetch("/api/manifest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(r => r.json());
    if (res.error) { status.textContent = `error: ${res.error}`; return; }

    const blob = new Blob([res.manifest], { type: "text/csv" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = res.filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);

    const parts = [`${res.series_count} series downloaded to ${res.filename}`];
    if (typeof res.matched_patients === "number") {
      // Bulk "select all" response: aggregate counts only, no per-pair arrays.
      parts.unshift(`${res.matched_patients.toLocaleString()} patients, ${res.total_pairs.toLocaleString()} collection-selections`);
      if (res.image_fallback_pairs) parts.push(`${res.image_fallback_pairs.toLocaleString()} used direct asset URLs`);
      if (res.dataset_fallback_pairs) parts.push(`${res.dataset_fallback_pairs.toLocaleString()} used a dataset-level download link`);
      if (res.unresolved_pairs) {
        const colls = res.unresolved_collections.length
          ? ` (${res.unresolved_collections.slice(0, 5).join(", ")}${res.unresolved_collections.length > 5 ? ", …" : ""})`
          : "";
        parts.push(`${res.unresolved_pairs.toLocaleString()} selections skipped${colls}`);
      }
    } else {
      if (res.fallback_count) {
        parts.push(`${res.fallback_count} link(s) included in place of series for ${res.fallback.length} non-DICOM selection(s)`);
      }
      if (res.unresolved.length) {
        parts.push(`${res.unresolved.length} selection(s) skipped (no series or link found)`);
      }
    }
    status.textContent = parts.join(" · ");
  } catch (e) {
    status.textContent = `error: ${e.message}`;
  }
}

init();
