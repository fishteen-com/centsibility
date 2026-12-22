// Global CSP-safe UI interactions: sortable tables, expandable rows, recursive category tree,
// confirmation prompts, select-all counters, custom-category toggle, and shared fetch helpers.

function setYearRowExpanded(yearRow, expanded) {
  const detailId = yearRow.dataset.detailId;
  if (!detailId) return;
  const detailRow = document.getElementById(detailId);
  if (!detailRow) return;
  detailRow.hidden = !expanded;
  detailRow.classList.toggle("is-open", expanded);
  yearRow.classList.toggle("is-expanded", expanded);
  const btn = yearRow.querySelector("button.row-expand-btn");
  if (btn) {
    btn.setAttribute("aria-expanded", expanded ? "true" : "false");
    btn.textContent = expanded ? "▾" : "▸";
  }
}

function syncCatTreeVisibility(table) {
  const collapsedNodes = new Set();
  table.querySelectorAll("tr[data-cat-node]").forEach((branchRow) => {
    if (!branchRow.classList.contains("is-expanded")) {
      const nid = branchRow.getAttribute("data-cat-node");
      if (nid) collapsedNodes.add(nid);
    }
  });
  table.querySelectorAll("tr[data-cat-ancestors]").forEach((row) => {
    const raw = (row.getAttribute("data-cat-ancestors") || "").trim();
    const ancestors = raw ? raw.split(/\s+/) : [];
    const hidden = ancestors.some((aid) => collapsedNodes.has(aid));
    row.classList.toggle("is-collapsed", hidden);
  });
}

function setCatNodeExpanded(branchRow, expanded, { sync = true } = {}) {
  const nodeId = branchRow.getAttribute("data-cat-node");
  if (!nodeId) return;
  branchRow.classList.toggle("is-expanded", expanded);
  const btn = branchRow.querySelector("button.cat-group-toggle");
  if (btn) {
    btn.setAttribute("aria-expanded", expanded ? "true" : "false");
    btn.textContent = expanded ? "▾" : "▸";
  }
  if (sync) {
    const table = branchRow.closest("table");
    if (table) syncCatTreeVisibility(table);
  }
}

function updateBulkSelectedCount() {
  const badge = document.getElementById("bulk-selected-count");
  if (!badge) return;
  const checked = document.querySelectorAll("input[name='tx_ids']:checked").length;
  badge.textContent = `${checked} selected`;
}

function updateTripSelectedCount() {
  const onTripBadge = document.getElementById("trip-selected-count");
  if (onTripBadge) {
    const onTripForm = document.getElementById("trip-ontrip-form");
    const root = onTripForm || document;
    const checked = root.querySelectorAll("input[name='trip_tx_id']:checked").length;
    onTripBadge.textContent = `${checked} selected`;
  }
  const preBadge = document.getElementById("prebooked-selected-count");
  if (preBadge) {
    const preForm = document.getElementById("trip-prebooked-form");
    const checked = preForm
      ? preForm.querySelectorAll("input[name='trip_tx_id']:checked").length
      : 0;
    preBadge.textContent = `${checked} selected`;
  }
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "className") node.className = v;
    else if (k === "dataset" && typeof v === "object") Object.assign(node.dataset, v);
    else if (k in node && !k.startsWith("data-") && !k.startsWith("aria-")) node[k] = v;
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const ch of children) {
    if (ch === null || ch === undefined || ch === false) continue;
    node.append(typeof ch === "string" ? document.createTextNode(ch) : ch);
  }
  return node;
}

async function fetchJsonWithAuth(url, options = {}) {
  const resp = await fetch(url, {
    credentials: "same-origin",
    headers: { Accept: "application/json", "X-Requested-With": "fetch", ...(options.headers || {}) },
    ...options,
  });
  if (resp.status === 401) {
    window.location.assign("/login");
    return { redirected: true, ok: false, data: null };
  }
  const data = await resp.json();
  return { redirected: false, ok: resp.ok && Boolean(data && data.ok), data };
}

async function postFormJson(url, formData, fallbackError = "Request failed.") {
  const res = await fetchJsonWithAuth(url, { method: "POST", body: formData });
  if (res.redirected) return null;
  if (!res.ok) {
    throw new Error((res.data && res.data.error) || fallbackError);
  }
  return res.data;
}

window.SM = {
  el,
  fetchJsonWithAuth,
  postFormJson,
  updateBulkSelectedCount,
};

document.addEventListener("click", (event) => {
  const confirmBtn = event.target.closest("button[data-confirm-click]");
  if (confirmBtn) {
    const msg = confirmBtn.getAttribute("data-confirm-click");
    if (msg && !window.confirm(msg)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
  }

  const collapseBtn = event.target.closest("#sidebar-collapse-btn");
  if (collapseBtn) {
    setSidebarCollapsed(true);
    return;
  }

  const expandSidebarBtn = event.target.closest("#sidebar-expand-btn");
  if (expandSidebarBtn) {
    setSidebarCollapsed(false);
    return;
  }

  const navBtn = event.target.closest("button.nav-toggle");
  if (navBtn) {
    const nav = document.getElementById("sidebar-nav");
    if (nav) {
      const open = nav.classList.toggle("is-open");
      navBtn.setAttribute("aria-expanded", open ? "true" : "false");
    }
    return;
  }

  const helpLink = event.target.closest("a.col-help");
  if (helpLink) {
    const guide = document.getElementById("column-guide");
    if (guide) guide.open = true;
    return;
  }

  // Recursive category tree expand/collapse (check before generic row-expand-btn)
  const catToggleBtn = event.target.closest("button.cat-group-toggle");
  if (catToggleBtn) {
    event.preventDefault();
    const branchRow = catToggleBtn.closest("tr[data-cat-node]");
    if (branchRow) {
      const isOpen = catToggleBtn.getAttribute("aria-expanded") === "true";
      setCatNodeExpanded(branchRow, !isOpen);
    }
    return;
  }

  // Expandable year detail drawers
  const expandBtn = event.target.closest("button.row-expand-btn:not(.cat-group-toggle)");
  if (expandBtn) {
    event.preventDefault();
    const yearRow = expandBtn.closest("tr.year-row");
    if (yearRow) {
      const isOpen = expandBtn.getAttribute("aria-expanded") === "true";
      setYearRowExpanded(yearRow, !isOpen);
    }
    return;
  }

  const clickedYearRow = event.target.closest("tr.year-row");
  if (clickedYearRow && !event.target.closest("a, button, input, select")) {
    const btn = clickedYearRow.querySelector("button.row-expand-btn");
    const isOpen = btn ? btn.getAttribute("aria-expanded") === "true" : false;
    setYearRowExpanded(clickedYearRow, !isOpen);
    return;
  }

  const clickedCatGroup = event.target.closest("tr[data-cat-node]");
  if (clickedCatGroup && !event.target.closest("a, button, input, select")) {
    const btn = clickedCatGroup.querySelector("button.cat-group-toggle");
    const isOpen = btn ? btn.getAttribute("aria-expanded") === "true" : true;
    setCatNodeExpanded(clickedCatGroup, !isOpen);
    return;
  }

  const expandAllBtn = event.target.closest("button[data-cat-expand-all]");
  if (expandAllBtn) {
    const tableId = expandAllBtn.getAttribute("data-cat-expand-all");
    const table = tableId ? document.getElementById(tableId) : null;
    if (table) {
      table
        .querySelectorAll("tr[data-cat-node]")
        .forEach((row) => setCatNodeExpanded(row, true, { sync: false }));
      syncCatTreeVisibility(table);
    }
    return;
  }

  const collapseAllBtn = event.target.closest("button[data-cat-collapse-all]");
  if (collapseAllBtn) {
    const tableId = collapseAllBtn.getAttribute("data-cat-collapse-all");
    const table = tableId ? document.getElementById(tableId) : null;
    if (table) {
      table
        .querySelectorAll("tr[data-cat-node]")
        .forEach((row) => setCatNodeExpanded(row, false, { sync: false }));
      syncCatTreeVisibility(table);
    }
    return;
  }

  // Client-side sortable table headers (skip server-sorted header links)
  if (event.target.closest("table.sortable th a")) return;
  const th = event.target.closest("table.sortable th");
  if (!th || th.dataset.nosort === "1") return;
  const table = th.closest("table");
  const index = Array.from(th.parentNode.children).indexOf(th);
  const ascending = th.getAttribute("aria-sort") !== "ascending";
  table.querySelectorAll("th").forEach((h) => h.removeAttribute("aria-sort"));
  th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
  const tbody = table.tBodies[0];
  const key = (row) => {
    const cell = row.cells[index];
    if (!cell) return null;
    let text = (cell.dataset.sort ?? cell.textContent).trim();
    if (cell.dataset.sort === undefined) {
      text = text.replace(/[$,%+\s▸▾]/g, "").replace(/^\((.*)\)$/, "-$1");
      if (text === "\u2014") text = "";
    }
    if (text === "") return null;
    if (!Number.isNaN(Number(text))) return Number(text);
    const parsedDate = Date.parse(cell.textContent.trim());
    if (cell.dataset.sort === undefined && !Number.isNaN(parsedDate) && /\d{4}/.test(text)) {
      return parsedDate;
    }
    return text;
  };

  // Sort primary rows and keep any paired tr.detail-row / tr.tx-suggest-row attached underneath
  const primaryRows = Array.from(tbody.rows).filter((r) => !r.classList.contains("detail-row"));
  primaryRows.sort((a, b) => {
    const x = key(a);
    const y = key(b);
    if (x === null || y === null) return x === y ? 0 : x === null ? 1 : -1;
    const cmp =
      typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
    return ascending ? cmp : -cmp;
  });
  primaryRows.forEach((row) => {
    tbody.appendChild(row);
    const detailId = row.dataset.detailId;
    if (detailId) {
      const detail = document.getElementById(detailId);
      if (detail) tbody.appendChild(detail);
    }
    const txId = row.dataset.txId;
    if (txId) {
      const suggestRow = tbody.querySelector(`tr.tx-suggest-row[data-for-tx='${CSS.escape(txId)}']`);
      if (suggestRow) tbody.appendChild(suggestRow);
    }
  });
});

// CSP-safe confirmation prompts on destructive / state-mutating forms
document.addEventListener("submit", (event) => {
  const form = event.target.closest("form[data-confirm]");
  if (form) {
    const msg = form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) {
      event.preventDefault();
    }
  }
});

// Global change handlers: bucket defaults, select-all, checkbox counters, custom-category toggle
document.addEventListener("change", (event) => {
  const togglePw = event.target.closest("input[data-toggle-password]");
  if (togglePw) {
    const sel = togglePw.getAttribute("data-toggle-password");
    if (sel) {
      document.querySelectorAll(sel).forEach((inp) => {
        inp.type = togglePw.checked ? "text" : "password";
      });
    }
    return;
  }

  const bucketSel = event.target.closest("select[data-bucket-selector='1']");
  if (bucketSel) {
    const form = bucketSel.closest("form");
    if (form) {
      syncBucketFields(form, bucketSel.value);
      if (bucketSel.getAttribute("data-bucket-defaults") === "1") {
        const us = form.querySelector("input[name='w_us_equity_pct']");
        const intl = form.querySelector("input[name='w_intl_equity_pct']");
        const bonds = form.querySelector("input[name='w_bonds_pct']");
        const cash = form.querySelector("input[name='w_cash_pct']");
        if (us && intl && bonds && cash) {
          const isPureCash = us.value === "0" && intl.value === "0" && bonds.value === "0" && cash.value === "100";
          const isPureUs = us.value === "100" && intl.value === "0" && bonds.value === "0" && cash.value === "0";
          if (bucketSel.value === "cash_treasury" && isPureUs) {
            us.value = "0";
            intl.value = "0";
            bonds.value = "0";
            cash.value = "100";
          } else if (bucketSel.value !== "cash_treasury" && isPureCash) {
            us.value = "100";
            intl.value = "0";
            bonds.value = "0";
            cash.value = "0";
          }
        }
      }
    }
    return;
  }

  const stateSel = event.target.closest("select[data-state-select='1']");
  if (stateSel) {
    syncStateProfileUI(stateSel);
    return;
  }

  const propTypeSel = event.target.closest("select[data-prop-type-select='1']");
  if (propTypeSel) {
    syncPropertyTypeFields(propTypeSel);
    return;
  }

  const armToggle = event.target.closest("input[data-arm-toggle='1']");
  if (armToggle) {
    const form = armToggle.closest("form");
    if (form) {
      form.querySelectorAll("[data-arm-fields='1']").forEach((elNode) => {
        elNode.hidden = !armToggle.checked;
      });
    }
    return;
  }

  const selectAll = event.target.closest("input[data-select-all]");
  if (selectAll) {
    const name = selectAll.getAttribute("data-select-all");
    const scope = selectAll.closest("table") || document;
    scope.querySelectorAll(`input[type='checkbox'][name='${name}']`).forEach((cb) => {
      cb.checked = selectAll.checked;
    });
    updateBulkSelectedCount();
    updateTripSelectedCount();
    return;
  }

  if (event.target.matches("input[type='checkbox'][name='tx_ids']")) {
    updateBulkSelectedCount();
    return;
  }

  if (event.target.matches("input[type='checkbox'][name='trip_tx_id']")) {
    updateTripSelectedCount();
    return;
  }

  const catSelect = event.target.closest("select[data-custom-cat-target]");
  if (catSelect) {
    const targetId = catSelect.getAttribute("data-custom-cat-target");
    const customInput = targetId ? document.getElementById(targetId) : null;
    if (customInput) {
      const isCustom = catSelect.value === "__custom__";
      customInput.hidden = !isCustom;
      customInput.required = isCustom;
      if (isCustom) {
        customInput.focus();
      } else {
        customInput.value = "";
      }
    }
  }
});

function syncBucketFields(form, bucketVal) {
  form.querySelectorAll("[data-bucket-field]").forEach((node) => {
    const allowed = (node.getAttribute("data-bucket-field") || "").split(/\s+/).filter(Boolean);
    node.hidden = allowed.length > 0 && !allowed.includes(bucketVal);
  });
}

function syncStateProfileUI(stateSel) {
  const code = (stateSel.value || "").trim().toUpperCase();
  const form = stateSel.closest("form");
  if (form) {
    form.querySelectorAll("[data-ca-only='1']").forEach((elNode) => {
      elNode.hidden = Boolean(code) && code !== "CA";
    });
  }
  const pill = document.getElementById("state-tax-pill");
  if (!pill) return;
  if (!code) {
    pill.hidden = true;
    return;
  }
  let meta = {};
  try {
    meta = JSON.parse(stateSel.dataset.stateMeta || "{}");
  } catch {
    meta = {};
  }
  const info = meta[code];
  if (!info) {
    pill.hidden = true;
    return;
  }
  const modeDesc =
    info.mode === "none"
      ? "No state income tax"
      : info.mode === "flat"
        ? `Flat ${(Number(info.flat_rate) * 100).toFixed(2)}% income tax`
        : "Progressive income tax brackets";
  const parts = [
    modeDesc,
    info.medicaid_expansion ? "Medicaid expansion state" : "Non-expansion state (100%–400% FPL ACA)",
  ];
  if (!info.hsa_conforming) parts.push("HSA non-conforming");
  if (info.exempts_ret) parts.push("Exempts retirement distributions");
  pill.replaceChildren(
    el("strong", {}, `${info.name} (${code}): `),
    document.createTextNode(parts.join(" · ")),
  );
  pill.hidden = false;
}

function syncPropertyTypeFields(propTypeSel) {
  const form = propTypeSel.closest("form");
  if (!form) return;
  const val = propTypeSel.value;
  const isRental = val === "us_rental" || val === "foreign_rental";
  const isForeign = val === "foreign_rental";
  form.querySelectorAll("[data-prop-section='rental']").forEach((elNode) => {
    elNode.hidden = !isRental;
  });
  form.querySelectorAll("[data-prop-section='foreign']").forEach((elNode) => {
    elNode.hidden = !isForeign;
  });
}

const SIDEBAR_STORAGE_KEY = "sm_sidebar_collapsed";

function setSidebarCollapsed(collapsed) {
  const shell = document.getElementById("app-shell");
  const collapseBtn = document.getElementById("sidebar-collapse-btn");
  const expandBtn = document.getElementById("sidebar-expand-btn");
  if (!shell) return;
  shell.classList.toggle("sidebar-collapsed", collapsed);
  if (collapseBtn) collapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  if (expandBtn) {
    expandBtn.hidden = !collapsed;
    expandBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  }
  try {
    window.localStorage.setItem(SIDEBAR_STORAGE_KEY, collapsed ? "1" : "0");
  } catch {
    // Ignore storage restrictions
  }
}

function initProgressiveDisclosure() {
  try {
    if (window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === "1") {
      setSidebarCollapsed(true);
    }
  } catch {
    // Ignore storage restrictions
  }
  document.querySelectorAll("select[data-bucket-selector='1']").forEach((sel) => {
    const form = sel.closest("form");
    if (form) syncBucketFields(form, sel.value);
  });
  document.querySelectorAll("select[data-state-select='1']").forEach((sel) => {
    syncStateProfileUI(sel);
  });
  document.querySelectorAll("select[data-prop-type-select='1']").forEach((sel) => {
    syncPropertyTypeFields(sel);
  });
}

document.addEventListener("input", (event) => {
  const catFilter = event.target.closest("input[data-cat-filter]");
  if (!catFilter) return;
  const tableId = catFilter.getAttribute("data-cat-filter");
  const table = tableId ? document.getElementById(tableId) : null;
  if (!table || !table.tBodies[0]) return;
  const needle = (catFilter.value || "").trim().toLowerCase();
  Array.from(table.tBodies[0].rows).forEach((row) => {
    if (!needle) {
      row.hidden = false;
    } else {
      const nameCell = row.cells[0];
      const text = (nameCell ? nameCell.textContent : row.textContent || "").toLowerCase();
      row.hidden = !text.includes(needle);
    }
  });
});

function openDetailsForHash(rawHash, { scroll = true } = {}) {
  const hash = (rawHash || window.location.hash || "").replace(/^#/, "").trim();
  // Highlight matching sidebar child link
  document.querySelectorAll(".nav-child.is-active").forEach((a) => a.classList.remove("is-active"));
  if (!hash) return;
  document.querySelectorAll(`.nav-child[href$='#${CSS.escape(hash)}']`).forEach((a) => {
    a.classList.add("is-active");
  });
  const target = document.getElementById(hash);
  if (!target) return;
  // Open the target if it is a <details>, and open any ancestor <details>
  let cur = target;
  while (cur && cur !== document.body) {
    if (cur.tagName === "DETAILS") {
      cur.open = true;
    }
    cur = cur.parentElement;
  }
  if (scroll) {
    target.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

window.addEventListener("hashchange", () => openDetailsForHash(window.location.hash));

document.addEventListener("click", (event) => {
  const subLink = event.target.closest("a.nav-sub-link");
  if (subLink) {
    const url = new URL(subLink.href, window.location.origin);
    if (url.pathname === window.location.pathname) {
      // Same page: let the parent <summary> toggle open/closed instead of reloading
      event.preventDefault();
    } else {
      // Navigating to another page: collapse other open sub-menus immediately
      const parentDetails = subLink.closest("details.nav-sub");
      document.querySelectorAll("aside.sidebar details.nav-sub[open]").forEach((other) => {
        if (other !== parentDetails) other.open = false;
      });
    }
    return;
  }

  const hashLink = event.target.closest("a.nav-child[href*='#']");
  if (hashLink) {
    const url = new URL(hashLink.href, window.location.origin);
    if (url.pathname === window.location.pathname && url.hash) {
      openDetailsForHash(url.hash, { scroll: true });
    }
  }
});

document.addEventListener(
  "toggle",
  (event) => {
    const opened = event.target;
    if (!(opened instanceof HTMLDetailsElement)) return;
    if (!opened.classList.contains("nav-sub") || !opened.open) return;
    document.querySelectorAll("aside.sidebar details.nav-sub[open]").forEach((other) => {
      if (other !== opened) other.open = false;
    });
  },
  true,
);

function applyPrivacyMode(enabled) {
  document.body.classList.toggle("privacy-mode", Boolean(enabled));
  const btn = document.getElementById("privacy-toggle-btn");
  if (btn) {
    btn.setAttribute("aria-pressed", enabled ? "true" : "false");
    btn.textContent = enabled ? "Show $" : "Hide $";
  }
}

function applyTheme(theme) {
  const isDark = theme === "dark";
  document.documentElement.dataset.theme = isDark ? "dark" : "light";
  const btn = document.getElementById("theme-toggle-btn");
  if (btn) {
    btn.setAttribute("aria-pressed", isDark ? "true" : "false");
    btn.textContent = isDark ? "Light" : "Dark";
  }
}

function initUiPreferences() {
  try {
    const priv = window.localStorage.getItem("sm_privacy_mode") === "1";
    applyPrivacyMode(priv);
    const savedTheme = window.localStorage.getItem("sm_theme");
    const prefersDark =
      window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    applyTheme(savedTheme || (prefersDark ? "dark" : "light"));
  } catch {
    applyPrivacyMode(false);
  }
}

document.addEventListener("click", (event) => {
  const privBtn = event.target.closest("#privacy-toggle-btn");
  if (privBtn) {
    const next = !document.body.classList.contains("privacy-mode");
    applyPrivacyMode(next);
    try {
      window.localStorage.setItem("sm_privacy_mode", next ? "1" : "0");
    } catch {}
    return;
  }
  const themeBtn = event.target.closest("#theme-toggle-btn");
  if (themeBtn) {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(next);
    try {
      window.localStorage.setItem("sm_theme", next);
    } catch {}
    return;
  }
});

function initMomChartHover() {
  const bar = document.getElementById("mom-hover-bar");
  if (!bar) return;
  const year = bar.dataset.year || "";
  const defaultHint = "Hover any month bar for per-category breakdown";

  function renderMonth(rawJson) {
    let data;
    try {
      data = JSON.parse(rawJson);
    } catch {
      return;
    }
    bar.classList.remove("muted");
    bar.replaceChildren();
    bar.append(el("strong", {}, `${data.month}${year ? ` ${year}` : ""}:`));
    if (Array.isArray(data.items) && data.items.length > 0) {
      for (const item of data.items) {
        bar.append(
          el(
            "span",
            { className: "mom-hover-item" },
            el("span", { className: `mom-swatch mom-swatch-${item.color}`, "aria-hidden": "true" }),
            `${item.cat} `,
            el("strong", {}, item.amt),
          ),
        );
      }
      bar.append(el("span", { className: "muted" }, "—"));
    }
    bar.append(el("span", {}, "Total ", el("strong", {}, data.total)));
    if (data.mom) {
      const momCls = data.mom.startsWith("-") ? "gain" : "loss";
      bar.append(el("strong", { className: momCls }, `(${data.mom} MoM)`));
    }
  }

  document.querySelectorAll(".mom-bar-group[data-mom-hover]").forEach((grp) => {
    const raw = grp.getAttribute("data-mom-hover");
    if (!raw) return;
    grp.addEventListener("mouseenter", () => renderMonth(raw));
    grp.addEventListener("focusin", () => renderMonth(raw));
  });

  const svg = bar.nextElementSibling;
  if (svg && svg.tagName && svg.tagName.toLowerCase() === "svg") {
    svg.addEventListener("mouseleave", () => {
      bar.classList.add("muted");
      bar.textContent = defaultHint;
    });
  }
}

function initAutoSubmitForms() {
  document.body.classList.add("js-ready");

  function submitForm(form) {
    if (typeof form.requestSubmit === "function") {
      form.requestSubmit();
    } else {
      form.submit();
    }
  }

  document.querySelectorAll("form[data-auto-submit]").forEach((form) => {
    const mode = form.getAttribute("data-auto-submit") || "select";
    let debounceTimer = null;

    form.querySelectorAll("select").forEach((sel) => {
      sel.addEventListener("change", () => submitForm(form));
    });

    if (mode === "immediate") {
      form.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
        cb.addEventListener("change", () => {
          if (debounceTimer) window.clearTimeout(debounceTimer);
          debounceTimer = window.setTimeout(() => submitForm(form), 350);
        });
      });
    } else if (mode === "popover") {
      let dirty = false;
      const picker = form.querySelector("details.mom-cat-picker");
      const summaryEl = picker ? picker.querySelector("summary") : null;
      const checkboxes = Array.from(form.querySelectorAll('input[type="checkbox"]'));

      function updateSummaryLabel() {
        if (!summaryEl) return;
        const count = checkboxes.filter((c) => c.checked).length;
        summaryEl.textContent =
          count > 0
            ? `MoM Chart Category: ${count} selected ▾`
            : "MoM Chart Category: All Spend ▾";
      }

      checkboxes.forEach((cb) => {
        cb.addEventListener("change", () => {
          dirty = true;
          updateSummaryLabel();
        });
      });

      if (picker) {
        picker.addEventListener("toggle", () => {
          if (!picker.open && dirty) {
            dirty = false;
            submitForm(form);
          }
        });
        document.addEventListener("click", (event) => {
          if (picker.open && !picker.contains(event.target)) {
            picker.open = false;
          }
        });
        document.addEventListener("keydown", (event) => {
          if (event.key === "Escape" && picker.open) {
            picker.open = false;
          }
        });
      }
    }
  });
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => {
    initUiPreferences();
    initProgressiveDisclosure();
    initMomChartHover();
    initAutoSubmitForms();
    openDetailsForHash(window.location.hash, { scroll: true });
  });
} else {
  initUiPreferences();
  initProgressiveDisclosure();
  initMomChartHover();
  initAutoSubmitForms();
  openDetailsForHash(window.location.hash, { scroll: true });
}
