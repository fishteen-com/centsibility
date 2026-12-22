// Transactions Grid page script: auto-save, spend-type auto-fill, 1-to-N split sum helper,
// CC payment presets, AJAX bulk updates, and inline/floating similar-row suggestion cards.

(() => {
  const { el, fetchJsonWithAuth, postFormJson, updateBulkSelectedCount } = window.SM;

  const TX_ELIG_CLASSES = [
    "tx-elig-fixed",
    "tx-elig-discretionary",
    "tx-elig-maybe",
    "tx-elig-excluded",
    "tx-elig-unreviewed",
  ];

  const txRowInFlight = new Map();
  const txRowPending = new Map();
  const txRowStatusTimers = new Map();
  let txFloatingTimer = null;

  function getTxGridTable() {
    return document.querySelector("table.tx-grid-table");
  }

  function getCategoryDefaultBuckets() {
    const table = getTxGridTable();
    if (!table || !table.dataset.categoryDefaults) return {};
    try {
      return JSON.parse(table.dataset.categoryDefaults);
    } catch {
      return {};
    }
  }

  function formatUsd(val) {
    const num = Number(val);
    if (Number.isNaN(num)) return `$${val}`;
    return `$${num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function pluralLabel(count, singular) {
    return `${count} ${singular}${count === 1 ? "" : "s"}`;
  }

  function syncEligibilitySelectClass(sel) {
    if (!sel) return;
    TX_ELIG_CLASSES.forEach((cls) => sel.classList.remove(cls));
    const val = (sel.value || "").trim().toLowerCase();
    if (val) sel.classList.add(`tx-elig-${val}`);
  }

  function ensureCategoryOptionOnPage(categoryName) {
    const clean = (categoryName || "").trim();
    if (!clean) return;
    document
      .querySelectorAll("select[name='expense_type'], select[name='bulk_expense_type']")
      .forEach((sel) => {
        if (Array.from(sel.options).some((o) => o.value === clean)) return;
        const opt = el("option", { value: clean }, clean);
        const customOpt = Array.from(sel.options).find((o) => o.value === "__custom__");
        if (customOpt) sel.insertBefore(opt, customOpt);
        else sel.appendChild(opt);
      });
  }

  function maybeAutoFillSpendType(row, categoryName) {
    const clean = (categoryName || "").trim();
    if (!clean || clean === "__custom__") return;
    const eligSel = row.querySelector("select[name='eligible_expense']");
    if (!eligSel || eligSel.value !== "Unreviewed") return;
    const defaults = getCategoryDefaultBuckets();
    const bucket = defaults[clean.toLowerCase()] || "Discretionary";
    if (bucket && bucket !== "Unreviewed") {
      eligSel.value = bucket;
      syncEligibilitySelectClass(eligSel);
    }
  }

  function setRowStatus(txId, text, stateClass, autoClearMs = 0) {
    const statusEl = document.querySelector(`[data-row-status='${CSS.escape(txId)}']`);
    if (!statusEl) return;
    const prevTimer = txRowStatusTimers.get(txId);
    if (prevTimer) {
      clearTimeout(prevTimer);
      txRowStatusTimers.delete(txId);
    }
    statusEl.classList.remove("is-saving", "is-saved", "is-error");
    statusEl.textContent = text;
    if (stateClass) statusEl.classList.add(stateClass);
    if (autoClearMs > 0) {
      const tid = setTimeout(() => {
        if (statusEl.textContent === text) {
          statusEl.textContent = "";
          statusEl.classList.remove("is-saving", "is-saved", "is-error");
        }
        txRowStatusTimers.delete(txId);
      }, autoClearMs);
      txRowStatusTimers.set(txId, tid);
    }
  }

  function updateLiveKpiUnreviewed(count) {
    if (typeof count !== "number") return;
    const kpi = document.getElementById("kpi-unreviewed-count");
    if (!kpi) return;
    kpi.textContent = String(count);
    kpi.classList.toggle("loss", count > 0);
    kpi.classList.toggle("gain", count <= 0);
  }

  function syncRefundBadge(row, isRefund) {
    const badges = row.querySelector(".tx-meta-badges");
    if (!badges) return;
    let badge = badges.querySelector("[data-refund-badge='1']");
    if (isRefund) {
      if (!badge) {
        badge = el("span", { className: "badge badge-ok", "data-refund-badge": "1" }, "Refund Offset");
        badges.appendChild(badge);
      }
    } else if (badge) {
      badge.remove();
    }
  }

  function applyRowPatch(patch, { pulse = true } = {}) {
    if (!patch || !patch.id) return;
    const row = document.querySelector(`tr.tx-data-row[data-tx-id='${CSS.escape(patch.id)}']`);
    if (!row) return;

    if (typeof patch.expense_type === "string") {
      if (patch.expense_type) ensureCategoryOptionOnPage(patch.expense_type);
      const catSel = row.querySelector("select[name='expense_type']");
      if (catSel) catSel.value = patch.expense_type;
      const customInp = row.querySelector("input[name='expense_type_custom']");
      if (customInp) {
        customInp.value = "";
        customInp.hidden = true;
        customInp.required = false;
      }
    }
    if (typeof patch.eligible_expense === "string") {
      const eligSel = row.querySelector("select[name='eligible_expense']");
      if (eligSel) {
        eligSel.value = patch.eligible_expense;
        syncEligibilitySelectClass(eligSel);
      }
    }
    if (typeof patch.deposit_type === "string") {
      const depInp = row.querySelector("input[name='deposit_type']");
      if (depInp) {
        depInp.value = patch.deposit_type;
        depInp.dataset.lastSaved = patch.deposit_type;
      }
    }
    if (typeof patch.eligible_deposit === "string") {
      const depSel = row.querySelector("select[name='eligible_deposit']");
      if (depSel) depSel.value = patch.eligible_deposit;
    }
    if (typeof patch.is_refund_offset === "boolean") {
      const refCb = row.querySelector("input[name='is_refund_offset']");
      if (refCb) refCb.checked = patch.is_refund_offset;
      syncRefundBadge(row, patch.is_refund_offset);
    }
    if (typeof patch.comments === "string") {
      const cInp = row.querySelector("input[name='comments']");
      if (cInp) {
        cInp.value = patch.comments;
        cInp.dataset.lastSaved = patch.comments;
      }
    }

    row.classList.remove("is-dirty", "is-save-error");
    if (pulse) {
      row.classList.add("is-just-saved");
      setTimeout(() => row.classList.remove("is-just-saved"), 1100);
    }
  }

  function showFloatingToast(message, { isError = false, durationMs = 3200 } = {}) {
    const tray = document.getElementById("tx-floating-tray");
    if (!tray) return;
    if (txFloatingTimer) {
      clearTimeout(txFloatingTimer);
      txFloatingTimer = null;
    }
    tray.replaceChildren();
    tray.classList.remove("is-toast-ok", "is-toast-err");
    tray.classList.add(isError ? "is-toast-err" : "is-toast-ok");

    const dismissBtn = el("button", { type: "button", className: "secondary small" }, "Dismiss");
    dismissBtn.addEventListener("click", () => {
      tray.hidden = true;
      tray.replaceChildren();
    });
    tray.appendChild(
      el(
        "div",
        { className: "tx-suggest-head" },
        el("span", { className: isError ? "tx-suggest-error" : "tx-suggest-result" }, message),
        dismissBtn,
      ),
    );
    tray.hidden = false;

    if (durationMs > 0) {
      txFloatingTimer = setTimeout(() => {
        tray.hidden = true;
        tray.replaceChildren();
        txFloatingTimer = null;
      }, durationMs);
    }
  }

  function buildPreviewDetails(samples) {
    if (!Array.isArray(samples) || samples.length === 0) return null;
    const items = samples.map((s) => {
      const tagText = s.expense_type
        ? `${s.expense_type} (${s.eligible_expense})`
        : s.eligible_expense || "Unreviewed";
      const manualTag = s.is_manual_override ? " · edited" : "";
      return el(
        "div",
        { className: "tx-suggest-preview-item" },
        el("span", {}, `${s.tx_date} · ${s.account_name} · ${s.description}`),
        el("span", { className: "muted" }, `${formatUsd(s.amount_usd)} · ${tagText}${manualTag}`),
      );
    });
    return el(
      "details",
      { className: "tx-suggest-preview" },
      el("summary", {}, `Preview ${samples.length} matching row${samples.length === 1 ? "" : "s"}`),
      el("div", { className: "tx-suggest-preview-list" }, ...items),
    );
  }

  function buildTagBadgeSummary(suggestion) {
    const isDep = suggestion.direction === "deposit";
    const label = isDep
      ? suggestion.deposit_type || "this deposit tag"
      : suggestion.expense_type || "this tag";
    const elig = isDep ? suggestion.eligible_deposit : suggestion.eligible_expense;
    const badgeClass = isDep ? "badge badge-ok" : "badge badge-info";
    return el(
      "span",
      {},
      el("strong", {}, label),
      elig ? " " : null,
      elig ? el("span", { className: badgeClass }, elig) : null,
    );
  }

  async function submitApplySimilar(payload) {
    const table = getTxGridTable();
    const fd = new FormData();
    fd.append("csrf_token", table ? table.dataset.csrfToken || "" : "");
    fd.append("return_qs", table ? table.dataset.returnQs || "" : "");
    fd.append("save_rule", payload.saveRule ? "true" : "false");
    fd.append("include_manual", payload.includeManual ? "true" : "false");
    fd.append("direction", payload.direction || "withdrawal");
    const optFields = {
      source_bank: payload.sourceBank,
      account_kind: payload.accountKind,
      expense_type: payload.expenseType,
      eligible_expense: payload.eligibleExpense,
      deposit_type: payload.depositType,
      eligible_deposit: payload.eligibleDeposit,
    };
    for (const [k, v] of Object.entries(optFields)) {
      if (v) fd.append(k, v);
    }
    (payload.patterns || []).forEach((p) => fd.append("patterns", p));
    (payload.existingRuleIds || []).forEach((rid) => fd.append("existing_rule_ids", rid || ""));
    (payload.excludeTxIds || []).forEach((tid) => fd.append("exclude_tx_ids", tid));

    const data = await postFormJson(
      "/expenses/transactions/apply-similar",
      fd,
      "Could not apply to similar rows.",
    );
    if (!data) throw new Error("Session expired. Redirecting to login…");
    if (Array.isArray(data.updated_rows)) {
      data.updated_rows.forEach((patch) => applyRowPatch(patch, { pulse: true }));
    }
    updateLiveKpiUnreviewed(data.unreviewed_count);
    return data;
  }

  function buildSuggestionActionBar() {
    const ruleBtn = el("button", { type: "button", className: "small", "data-suggest-apply": "rule" });
    const onlyBtn = el("button", {
      type: "button",
      className: "secondary small",
      "data-suggest-apply": "only",
    });
    const feedbackEl = el("span");
    const actions = el("div", { className: "tx-suggest-actions" }, ruleBtn, onlyBtn, feedbackEl);
    return { actions, ruleBtn, onlyBtn, feedbackEl };
  }

  function renderInlineSuggestion(anchorRow, initialSuggestion) {
    const tbody = anchorRow.parentNode;
    if (!tbody) return;
    tbody.querySelectorAll("tr.tx-suggest-row").forEach((r) => r.remove());

    const txId = anchorRow.dataset.txId || "";
    const state = { ...initialSuggestion };
    const summaryEl = el("div", { className: "tx-suggest-summary" });
    const dismissBtn = el("button", { type: "button", className: "secondary small" }, "Dismiss");
    const head = el("div", { className: "tx-suggest-head" }, summaryEl, dismissBtn);

    const patInput = el("input", {
      type: "text",
      className: "tx-suggest-pattern-input",
      value: state.pattern || "",
    });
    const sameBankCb = el("input", { type: "checkbox" });
    const manualCb = el("input", {
      type: "checkbox",
      checked: state.non_manual_count === 0 && state.manual_count > 0,
    });
    const manualLabelText = el("span");
    const manualLabel = el("label", { className: "tx-suggest-check" }, manualCb, manualLabelText);

    const controls = el(
      "div",
      { className: "tx-suggest-controls" },
      el("label", { className: "tx-suggest-pattern-label" }, "Pattern", patInput),
      el("label", { className: "tx-suggest-check" }, sameBankCb, "Same bank/card only"),
      manualLabel,
    );

    const { actions, ruleBtn, onlyBtn, feedbackEl } = buildSuggestionActionBar();
    const previewSlot = el("div");
    const box = el("div", { className: "tx-suggest-box" }, head, controls, actions, previewSlot);
    const tr = el(
      "tr",
      { className: "detail-row is-open tx-suggest-row", "data-for-tx": txId },
      el("td", { colSpan: anchorRow.cells.length || 9 }, box),
    );
    dismissBtn.addEventListener("click", () => tr.remove());

    function refreshUI() {
      const activeCount = manualCb.checked ? state.matching_count : state.non_manual_count;
      summaryEl.replaceChildren(
        el(
          "strong",
          {},
          state.existing_rule_name
            ? `Update Rule "${state.existing_rule_name}" & Similar Rows? `
            : "Similar Rows Found: ",
        ),
        document.createTextNode(
          `${pluralLabel(state.matching_count, "other matching row")} (${formatUsd(state.matching_total_usd)}) — apply `,
        ),
        buildTagBadgeSummary(state),
        document.createTextNode("?"),
      );

      if (state.manual_count > 0) {
        manualLabel.hidden = false;
        manualLabelText.textContent = `Also overwrite ${pluralLabel(state.manual_count, "previously edited row")}`;
      } else {
        manualLabel.hidden = true;
        manualCb.checked = false;
      }

      const disableApply = activeCount <= 0 || patInput.value.trim().length < 3;
      ruleBtn.disabled = disableApply;
      onlyBtn.disabled = disableApply;
      ruleBtn.textContent = state.existing_rule_name
        ? `Update Rule & Apply (${activeCount})`
        : `Apply & Save Rule (${activeCount})`;
      onlyBtn.textContent = `Apply to ${pluralLabel(activeCount, "Row")} (No Rule)`;

      previewSlot.replaceChildren();
      const previewEl = buildPreviewDetails(state.samples);
      if (previewEl) previewSlot.appendChild(previewEl);
    }

    let previewTimer = null;
    async function refreshPreviewFromServer() {
      const pat = patInput.value.trim();
      if (pat.length < 3) {
        Object.assign(state, {
          matching_count: 0,
          non_manual_count: 0,
          manual_count: 0,
          matching_total_usd: "0.00",
          samples: [],
        });
        refreshUI();
        return;
      }
      const qs = new URLSearchParams({
        pattern: pat,
        direction: state.direction || "withdrawal",
        source_bank: sameBankCb.checked ? state.source_bank || "" : "",
        account_kind: sameBankCb.checked ? state.account_kind || "" : "",
        expense_type: state.expense_type || "",
        eligible_expense: state.eligible_expense || "",
        deposit_type: state.deposit_type || "",
        eligible_deposit: state.eligible_deposit || "",
        exclude_tx_id: txId,
      });
      try {
        const res = await fetchJsonWithAuth(`/expenses/transactions/similar-preview?${qs.toString()}`);
        if (!res.ok || !res.data) return;
        const data = res.data;
        Object.assign(state, {
          pattern: data.pattern,
          matching_count: data.matching_count,
          matching_total_usd: data.matching_total_usd,
          non_manual_count: data.non_manual_count,
          manual_count: data.manual_count,
          samples: data.samples || [],
          existing_rule_id: data.existing_rule_id,
          existing_rule_name: data.existing_rule_name,
        });
        if (state.non_manual_count === 0 && state.manual_count > 0) {
          manualCb.checked = true;
        }
        refreshUI();
      } catch {
        // Ignore transient preview errors while typing
      }
    }

    patInput.addEventListener("input", () => {
      if (previewTimer) clearTimeout(previewTimer);
      previewTimer = setTimeout(refreshPreviewFromServer, 300);
    });
    sameBankCb.addEventListener("change", refreshPreviewFromServer);
    manualCb.addEventListener("change", refreshUI);

    async function onApply(saveRule) {
      const pat = patInput.value.trim();
      if (pat.length < 3) return;
      ruleBtn.disabled = true;
      onlyBtn.disabled = true;
      feedbackEl.className = "tx-save-status is-saving";
      feedbackEl.textContent = "Applying…";
      try {
        const data = await submitApplySimilar({
          saveRule,
          includeManual: manualCb.checked,
          direction: state.direction,
          sourceBank: sameBankCb.checked ? state.source_bank : "",
          accountKind: sameBankCb.checked ? state.account_kind : "",
          expenseType: state.expense_type,
          eligibleExpense: state.eligible_expense,
          depositType: state.deposit_type,
          eligibleDeposit: state.eligible_deposit,
          patterns: [pat],
          existingRuleIds: [state.existing_rule_id || ""],
          excludeTxIds: [txId],
        });
        box.replaceChildren(el("div", { className: "tx-suggest-result" }, `✓ ${data.message}`));
        setTimeout(() => tr.remove(), 2200);
      } catch (err) {
        feedbackEl.className = "tx-suggest-error";
        feedbackEl.textContent = err instanceof Error ? err.message : "Apply failed.";
        refreshUI();
      }
    }

    ruleBtn.addEventListener("click", () => onApply(true));
    onlyBtn.addEventListener("click", () => onApply(false));
    refreshUI();
    anchorRow.insertAdjacentElement("afterend", tr);
  }

  function renderBulkSuggestionsTray(suggestions, { bulkMessage, excludeTxIds }) {
    const tray = document.getElementById("tx-floating-tray");
    if (!tray) return;
    if (txFloatingTimer) {
      clearTimeout(txFloatingTimer);
      txFloatingTimer = null;
    }
    tray.replaceChildren();
    tray.classList.remove("is-toast-ok", "is-toast-err");

    const first = suggestions[0];
    const totalMatches = suggestions.reduce((acc, s) => acc + (s.matching_count || 0), 0);
    const dismissBtn = el("button", { type: "button", className: "secondary small" }, "Dismiss");
    dismissBtn.addEventListener("click", () => {
      tray.hidden = true;
      tray.replaceChildren();
    });

    const head = el(
      "div",
      { className: "tx-suggest-head" },
      el(
        "div",
        { className: "tx-suggest-summary" },
        el("strong", {}, `${bulkMessage} — `),
        `Found ${pluralLabel(totalMatches, "similar row")} across ${pluralLabel(suggestions.length, "merchant pattern")}. Apply `,
        buildTagBadgeSummary(first),
        "?",
      ),
      dismissBtn,
    );

    const controls = el("div", { className: "tx-suggest-controls" });
    let singlePatternInput = null;
    const patternCheckboxes = [];
    const box = el("div", { className: "tx-suggest-box" }, head);

    if (suggestions.length === 1) {
      singlePatternInput = el("input", {
        type: "text",
        className: "tx-suggest-pattern-input",
        value: first.pattern || "",
      });
      controls.appendChild(
        el("label", { className: "tx-suggest-pattern-label" }, "Pattern", singlePatternInput),
      );
    } else {
      const items = suggestions.map((s) => {
        const cb = el("input", {
          type: "checkbox",
          checked: true,
          dataset: {
            pattern: s.pattern,
            existingRuleId: s.existing_rule_id || "",
            matchingCount: String(s.matching_count || 0),
            nonManualCount: String(s.non_manual_count || 0),
          },
        });
        patternCheckboxes.push(cb);
        return el(
          "label",
          { className: "tx-bulk-pattern-item" },
          cb,
          `${s.pattern} (${pluralLabel(s.matching_count, "row")} · ${formatUsd(s.matching_total_usd)})`,
        );
      });
      box.appendChild(el("div", { className: "tx-bulk-pattern-list" }, ...items));
    }

    const totalManual = suggestions.reduce((acc, s) => acc + (s.manual_count || 0), 0);
    const totalNonManual = suggestions.reduce((acc, s) => acc + (s.non_manual_count || 0), 0);
    const manualCb = el("input", {
      type: "checkbox",
      checked: totalNonManual === 0 && totalManual > 0,
    });
    if (totalManual > 0) {
      controls.appendChild(
        el(
          "label",
          { className: "tx-suggest-check" },
          manualCb,
          `Also overwrite ${pluralLabel(totalManual, "previously edited row")}`,
        ),
      );
    }

    const { actions, ruleBtn, onlyBtn, feedbackEl } = buildSuggestionActionBar();

    function refreshBulkButtons() {
      let selectedCount = 0;
      let selectedPatterns = 0;
      if (suggestions.length === 1) {
        const valid = singlePatternInput && singlePatternInput.value.trim().length >= 3;
        selectedPatterns = valid ? 1 : 0;
        selectedCount = valid
          ? manualCb.checked
            ? first.matching_count
            : first.non_manual_count
          : 0;
      } else {
        patternCheckboxes.forEach((cb) => {
          if (!cb.checked) return;
          selectedPatterns += 1;
          selectedCount += Number(
            manualCb.checked ? cb.dataset.matchingCount : cb.dataset.nonManualCount,
          );
        });
      }
      const disabled = selectedPatterns === 0 || selectedCount <= 0;
      ruleBtn.disabled = disabled;
      onlyBtn.disabled = disabled;
      ruleBtn.textContent =
        selectedPatterns > 1
          ? `Apply & Save ${selectedPatterns} Rules (${selectedCount})`
          : first.existing_rule_name && suggestions.length === 1
            ? `Update Rule & Apply (${selectedCount})`
            : `Apply & Save Rule (${selectedCount})`;
      onlyBtn.textContent = `Apply to ${pluralLabel(selectedCount, "Row")} (No Rule)`;
    }

    if (singlePatternInput) singlePatternInput.addEventListener("input", refreshBulkButtons);
    patternCheckboxes.forEach((cb) => cb.addEventListener("change", refreshBulkButtons));
    manualCb.addEventListener("change", refreshBulkButtons);

    async function onBulkApply(saveRule) {
      const patterns = [];
      const existingRuleIds = [];
      if (suggestions.length === 1) {
        const p = singlePatternInput ? singlePatternInput.value.trim() : first.pattern;
        if (p.length >= 3) {
          patterns.push(p);
          existingRuleIds.push(first.existing_rule_id || "");
        }
      } else {
        patternCheckboxes.forEach((cb) => {
          if (cb.checked && cb.dataset.pattern) {
            patterns.push(cb.dataset.pattern);
            existingRuleIds.push(cb.dataset.existingRuleId || "");
          }
        });
      }
      if (patterns.length === 0) return;
      ruleBtn.disabled = true;
      onlyBtn.disabled = true;
      feedbackEl.className = "tx-save-status is-saving";
      feedbackEl.textContent = "Applying…";
      try {
        const data = await submitApplySimilar({
          saveRule,
          includeManual: manualCb.checked,
          direction: first.direction || "withdrawal",
          expenseType: first.expense_type,
          eligibleExpense: first.eligible_expense,
          depositType: first.deposit_type,
          eligibleDeposit: first.eligible_deposit,
          patterns,
          existingRuleIds,
          excludeTxIds,
        });
        showFloatingToast(`✓ ${data.message}`, { isError: false, durationMs: 3200 });
      } catch (err) {
        feedbackEl.className = "tx-suggest-error";
        feedbackEl.textContent = err instanceof Error ? err.message : "Apply failed.";
        refreshBulkButtons();
      }
    }

    ruleBtn.addEventListener("click", () => onBulkApply(true));
    onlyBtn.addEventListener("click", () => onBulkApply(false));
    refreshBulkButtons();

    if (controls.childNodes.length > 0) box.appendChild(controls);
    box.appendChild(actions);
    if (suggestions.length === 1) {
      const previewEl = buildPreviewDetails(first.samples);
      if (previewEl) box.appendChild(previewEl);
    }

    tray.appendChild(box);
    tray.hidden = false;
  }

  async function saveTransactionRow(row) {
    const txId = row ? row.dataset.txId : "";
    if (!txId) return;
    const form = document.getElementById(`txf-${txId}`);
    if (!form) return;

    if (txRowInFlight.get(txId)) {
      txRowPending.set(txId, true);
      return;
    }
    txRowInFlight.set(txId, true);
    txRowPending.delete(txId);
    setRowStatus(txId, "Saving…", "is-saving");

    try {
      const data = await postFormJson(form.action, new FormData(form), "Save failed");
      if (!data) return;

      if (data.tx) {
        applyRowPatch(data.tx, { pulse: true });
      } else {
        row.classList.remove("is-dirty", "is-save-error");
      }
      setRowStatus(txId, "✓ Saved", "is-saved", 2200);
      updateLiveKpiUnreviewed(data.unreviewed_count);

      if (data.suggestion) {
        renderInlineSuggestion(row, data.suggestion);
      } else {
        const existing = document.querySelector(`tr.tx-suggest-row[data-for-tx='${CSS.escape(txId)}']`);
        if (existing) existing.remove();
      }
    } catch (err) {
      row.classList.add("is-save-error");
      setRowStatus(txId, "Error", "is-error");
      showFloatingToast(err instanceof Error ? err.message : "Could not save transaction.", {
        isError: true,
        durationMs: 4500,
      });
    } finally {
      txRowInFlight.delete(txId);
      if (txRowPending.get(txId)) {
        txRowPending.delete(txId);
        saveTransactionRow(row);
      }
    }
  }

  function handleTxGridFieldChange(row, field) {
    const name = field.name || "";
    if (name === "expense_type") {
      if (field.value === "__custom__") return;
      maybeAutoFillSpendType(row, field.value);
      saveTransactionRow(row);
      return;
    }
    if (name === "eligible_expense") {
      syncEligibilitySelectClass(field);
      saveTransactionRow(row);
      return;
    }
    if (name === "eligible_deposit" || name === "is_refund_offset") {
      saveTransactionRow(row);
    }
  }

  function commitCustomCategoryInput(row, customInput) {
    const val = customInput.value.trim();
    if (!val) return;
    ensureCategoryOptionOnPage(val);
    const catSel = row.querySelector("select[name='expense_type']");
    if (catSel) catSel.value = val;
    customInput.value = "";
    customInput.hidden = true;
    customInput.required = false;
    maybeAutoFillSpendType(row, val);
    saveTransactionRow(row);
  }

  function updateSplitRemaining(container) {
    if (!container) return;
    const badge = container.querySelector("[data-split-remaining='1']");
    if (!badge) return;
    const targetCents = Math.round(Number(container.dataset.splitTarget || "0") * 100);
    let sumCents = 0;
    container.querySelectorAll("input[data-split-amt='1']").forEach((inp) => {
      const val = Number(inp.value.replace(/[$,\s]/g, ""));
      if (!Number.isNaN(val) && Number.isFinite(val)) {
        sumCents += Math.round(val * 100);
      }
    });
    const remCents = targetCents - sumCents;
    const sign = remCents < 0 ? "-" : "";
    const formatted = `${sign}$${(Math.abs(remCents) / 100).toFixed(2)}`;
    badge.textContent = remCents === 0 ? "Exact match ($0.00 remaining)" : `Remaining: ${formatted}`;
    badge.classList.toggle("badge-ok", remCents === 0);
    badge.classList.toggle("badge-err", remCents < 0);
  }

  // Page-specific event listeners: date/trip filters, CC controls, split drawer, tx grid edits
  document.addEventListener("change", (event) => {
    const dateFilter = event.target.closest("input[data-tx-date-filter='1']");
    if (dateFilter && dateFilter.value) {
      const filterForm = dateFilter.closest("form");
      const yearSel = filterForm ? filterForm.querySelector("select[name='year']") : null;
      const pickedYear = dateFilter.value.slice(0, 4);
      if (yearSel && yearSel.value !== "all" && pickedYear && yearSel.value !== pickedYear) {
        yearSel.value = "all";
      }
    }

    const tripFilter = event.target.closest("select[data-tx-trip-filter='1']");
    if (tripFilter && tripFilter.value) {
      const filterForm = tripFilter.closest("form");
      const yearSel = filterForm ? filterForm.querySelector("select[name='year']") : null;
      if (yearSel && yearSel.value !== "all") {
        yearSel.value = "all";
      }
    }

    const ccActionSel = event.target.closest("select[data-cc-label-target]");
    if (ccActionSel) {
      const targetId = ccActionSel.getAttribute("data-cc-label-target");
      const labelInp = targetId ? document.getElementById(targetId) : null;
      if (labelInp) {
        labelInp.hidden = !ccActionSel.value.startsWith("count_");
      }
    }

    const txCellInput = event.target.closest("table.tx-grid-table input, table.tx-grid-table select");
    if (txCellInput && txCellInput.name !== "tx_ids" && !txCellInput.closest("tr.tx-suggest-row")) {
      const row = txCellInput.closest("tr.tx-data-row");
      if (row) {
        row.classList.add("is-dirty");
        handleTxGridFieldChange(row, txCellInput);
      }
    }
  });

  document.addEventListener("input", (event) => {
    const splitInp = event.target.closest("input[data-split-amt='1']");
    if (splitInp) {
      updateSplitRemaining(splitInp.closest("[data-split-container='1']"));
      return;
    }
    const txCellInput = event.target.closest("table.tx-grid-table input");
    if (txCellInput && txCellInput.name !== "tx_ids" && !txCellInput.closest("tr.tx-suggest-row")) {
      const row = txCellInput.closest("tr.tx-data-row");
      if (row) row.classList.add("is-dirty");
    }
  });

  document.addEventListener("click", (event) => {
    const addBtn = event.target.closest("button[data-split-add='1']");
    if (addBtn) {
      const container = addBtn.closest("[data-split-container='1']");
      const list = container ? container.querySelector("[data-split-parts='1']") : null;
      const first = list ? list.querySelector(".split-part-row") : null;
      if (list && first) {
        const clone = first.cloneNode(true);
        clone.querySelectorAll("input").forEach((inp) => {
          inp.value = "";
        });
        list.appendChild(clone);
        updateSplitRemaining(container);
      }
      return;
    }

    const remBtn = event.target.closest("button[data-split-remove='1']");
    if (remBtn) {
      const container = remBtn.closest("[data-split-container='1']");
      const list = container ? container.querySelector("[data-split-parts='1']") : null;
      if (list && list.querySelectorAll(".split-part-row").length > 2) {
        const row = remBtn.closest(".split-part-row");
        if (row) row.remove();
        updateSplitRemaining(container);
      }
      return;
    }

    const presetBtn = event.target.closest("button[data-cc-preset-issuer]");
    if (presetBtn) {
      const issuer = presetBtn.getAttribute("data-cc-preset-issuer") || "";
      const statusFilter = presetBtn.getAttribute("data-cc-preset-status") || "all";
      const targetVal = presetBtn.getAttribute("data-cc-preset-value") || "skip";
      document
        .querySelectorAll(`select[name='cc_action'][data-cc-issuer='${CSS.escape(issuer)}']`)
        .forEach((sel) => {
          const rowStatus = sel.getAttribute("data-cc-status") || "";
          if (statusFilter !== "all" && rowStatus !== statusFilter) return;
          sel.value = targetVal;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
          const tr = sel.closest("tr");
          if (tr) tr.classList.add("is-dirty");
        });
    }
  });

  // Initialize auto-save & AJAX bulk form when the transactions grid is present
  if (getTxGridTable()) {
    document.body.classList.add("js-autosave");

    document
      .querySelectorAll(
        "table.tx-grid-table input[name='comments'], table.tx-grid-table input[name='deposit_type']",
      )
      .forEach((inp) => {
        inp.dataset.lastSaved = inp.value;
      });

    document.addEventListener(
      "blur",
      (event) => {
        const target = event.target;
        if (!(target instanceof HTMLInputElement)) return;
        if (!target.closest("table.tx-grid-table") || target.closest("tr.tx-suggest-row")) return;
        const row = target.closest("tr.tx-data-row");
        if (!row) return;

        if (target.name === "expense_type_custom") {
          if (target.value.trim()) commitCustomCategoryInput(row, target);
          return;
        }
        if (target.name === "comments" || target.name === "deposit_type") {
          if (target.value !== (target.dataset.lastSaved ?? "")) {
            saveTransactionRow(row);
          }
        }
      },
      true,
    );

    document.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      const target = event.target;
      if (!(target instanceof HTMLInputElement)) return;
      if (!target.closest("table.tx-grid-table") || target.closest("tr.tx-suggest-row")) return;
      const row = target.closest("tr.tx-data-row");
      if (!row) return;

      if (target.name === "expense_type_custom") {
        event.preventDefault();
        if (target.value.trim()) commitCustomCategoryInput(row, target);
        return;
      }
      if (target.name === "comments" || target.name === "deposit_type") {
        event.preventDefault();
        target.blur();
      }
    });

    document.addEventListener("submit", (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement)) return;
      if (form.id && form.id.startsWith("txf-")) {
        event.preventDefault();
        const txId = form.id.slice(4);
        const row = document.querySelector(`tr.tx-data-row[data-tx-id='${CSS.escape(txId)}']`);
        if (row) saveTransactionRow(row);
      }
    });

    const bulkForm = document.getElementById("bulk-tx-form");
    if (bulkForm && bulkForm.dataset.ajaxBulk === "1") {
      bulkForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const submitter = event.submitter;
        const action =
          submitter instanceof HTMLButtonElement && submitter.name === "bulk_action"
            ? submitter.value
            : "tag";

        const checkedBoxes = Array.from(
          document.querySelectorAll("input[type='checkbox'][name='tx_ids']:checked"),
        );
        const statusEl = document.getElementById("bulk-status-msg");
        if (checkedBoxes.length === 0) {
          showFloatingToast("Select at least one transaction row first.", {
            isError: true,
            durationMs: 3000,
          });
          return;
        }

        const fd = new FormData(bulkForm);
        fd.set("bulk_action", action);
        const selectedIds = checkedBoxes.map((cb) => cb.value);

        if (statusEl) {
          statusEl.className = "tx-save-status is-saving";
          statusEl.textContent = "Applying…";
        }

        try {
          const data = await postFormJson(bulkForm.action, fd, "Bulk update failed.");
          if (!data) return;

          if (data.action === "delete" && Array.isArray(data.deleted_ids)) {
            data.deleted_ids.forEach((tid) => {
              const r = document.querySelector(`tr.tx-data-row[data-tx-id='${CSS.escape(tid)}']`);
              if (r) r.remove();
              const sr = document.querySelector(
                `tr.tx-suggest-row[data-for-tx='${CSS.escape(tid)}']`,
              );
              if (sr) sr.remove();
            });
          } else if (Array.isArray(data.updated_rows)) {
            data.updated_rows.forEach((patch) => applyRowPatch(patch, { pulse: true }));
          }

          checkedBoxes.forEach((cb) => {
            cb.checked = false;
          });
          const selectAll = document.querySelector("input[data-select-all='tx_ids']");
          if (selectAll) selectAll.checked = false;
          updateBulkSelectedCount();
          updateLiveKpiUnreviewed(data.unreviewed_count);

          if (statusEl) {
            statusEl.className = "tx-save-status is-saved";
            statusEl.textContent = `✓ ${data.message}`;
            setTimeout(() => {
              if (statusEl.textContent === `✓ ${data.message}`) {
                statusEl.textContent = "";
                statusEl.className = "tx-save-status";
              }
            }, 3000);
          }

          if (Array.isArray(data.suggestions) && data.suggestions.length > 0) {
            renderBulkSuggestionsTray(data.suggestions, {
              bulkMessage: data.message,
              excludeTxIds: selectedIds,
            });
          } else {
            showFloatingToast(`✓ ${data.message}`, { isError: false, durationMs: 2800 });
          }
        } catch (err) {
          if (statusEl) {
            statusEl.className = "tx-save-status is-error";
            statusEl.textContent = "Error";
          }
          showFloatingToast(err instanceof Error ? err.message : "Bulk update failed.", {
            isError: true,
            durationMs: 4500,
          });
        }
      });
    }

    // Keyboard navigation for power-user transaction triage (j/k, arrows, c, s, /)
    let kbIndex = -1;
    function getGridRows() {
      return Array.from(document.querySelectorAll("tr.tx-data-row"));
    }
    function focusKbRow(nextIdx) {
      const gridRows = getGridRows();
      if (!gridRows.length) return;
      const clamped = Math.max(0, Math.min(gridRows.length - 1, nextIdx));
      gridRows.forEach((r, idx) => r.classList.toggle("is-kb-focus", idx === clamped));
      kbIndex = clamped;
      gridRows[clamped].scrollIntoView({ block: "nearest" });
    }
    document.addEventListener("keydown", (event) => {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target;
      const isTyping =
        target instanceof HTMLInputElement ||
        target instanceof HTMLSelectElement ||
        target instanceof HTMLTextAreaElement;
      if (event.key === "Escape" && isTyping) {
        target.blur();
        return;
      }
      if (isTyping) return;
      if (event.key === "/") {
        const searchInp = document.getElementById("tx-search-input");
        if (searchInp) {
          event.preventDefault();
          searchInp.focus();
          searchInp.select();
        }
        return;
      }
      if (event.key === "j" || event.key === "ArrowDown") {
        event.preventDefault();
        focusKbRow(kbIndex + 1);
        return;
      }
      if (event.key === "k" || event.key === "ArrowUp") {
        event.preventDefault();
        focusKbRow(kbIndex <= 0 ? 0 : kbIndex - 1);
        return;
      }
      if (kbIndex >= 0 && (event.key === "c" || event.key === "s")) {
        const gridRows = getGridRows();
        const row = gridRows[kbIndex];
        if (!row) return;
        const sel =
          event.key === "c"
            ? row.querySelector("select[name='expense_type']")
            : row.querySelector("select[name='eligible_expense']");
        if (sel) {
          event.preventDefault();
          sel.focus();
        }
      }
    });
  }
})();
