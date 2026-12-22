// CSP-safe live Rule Impact Preview for /expenses/import (Add / Edit Rule form).

(function () {
  const form = document.getElementById("rule-editor-form");
  const container = document.getElementById("rule-impact-preview");
  if (!form || !container || !window.SM) return;

  const { el, postFormJson } = window.SM;
  const previewBtn = document.getElementById("rule-preview-btn");

  let debounceTimer = null;
  let activeSeq = 0;

  function formatMoney(raw) {
    const num = Number(raw || 0);
    if (!Number.isFinite(num)) return "$0.00";
    return (
      "$" +
      Math.abs(num).toLocaleString("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })
    );
  }

  function formatTag(row, prefix) {
    if (row.is_deposit) {
      const dt = row[`${prefix}_deposit_type`] || "(Untagged)";
      const de = row[`${prefix}_eligible_deposit`] || "None";
      return `${dt} [${de}]`;
    }
    const et = row[`${prefix}_expense_type`] || "(Uncategorized)";
    const ee = row[`${prefix}_eligible_expense`] || "Unreviewed";
    return `${et} [${ee}]`;
  }

  function statusBadge(row) {
    if (row.status === "would_change") {
      return el("span", { className: "badge badge-ok" }, "Will Update");
    }
    if (row.status === "shadowed") {
      const label = row.shadowed_by_rule_name
        ? `Shadowed by ${row.shadowed_by_rule_name}`
        : "Shadowed";
      return el("span", { className: "badge badge-warn" }, label);
    }
    if (row.status === "manual_protected") {
      return el("span", { className: "badge badge-info" }, "Manual (Protected)");
    }
    return el("span", { className: "badge badge-muted" }, "Unchanged");
  }

  function renderPreview(data) {
    if (data.empty_pattern) {
      container.replaceChildren(
        el(
          "p",
          { className: "muted m-0" },
          "Enter a Match Pattern above to preview which existing transactions this rule would impact.",
        ),
      );
      return;
    }

    const badges = [
      el(
        "span",
        { className: "badge badge-info" },
        `${data.matched_count} matched (${formatMoney(data.matched_total_usd)})`,
      ),
      el(
        "span",
        { className: data.would_change_count > 0 ? "badge badge-ok" : "badge badge-muted" },
        `${data.would_change_count} would update (${formatMoney(data.would_change_total_usd)})`,
      ),
    ];
    if (data.shadowed_count > 0) {
      badges.push(
        el(
          "span",
          { className: "badge badge-warn" },
          `${data.shadowed_count} shadowed by higher priority`,
        ),
      );
    }
    if (data.manual_protected_count > 0) {
      badges.push(
        el(
          "span",
          { className: "badge badge-muted" },
          `${data.manual_protected_count} manual (protected)`,
        ),
      );
    }
    if (data.unchanged_count > 0) {
      badges.push(
        el("span", { className: "badge badge-muted" }, `${data.unchanged_count} already matching`),
      );
    }

    const summaryBar = el("div", { className: "actions mb-075" }, ...badges);
    const nodes = [summaryBar];

    if (!data.rows || data.rows.length === 0) {
      nodes.push(
        el(
          "p",
          { className: "muted m-0" },
          "No existing transactions match this rule's pattern and scope.",
        ),
      );
      container.replaceChildren(...nodes);
      return;
    }

    const tbody = el("tbody");
    for (const row of data.rows) {
      const beforeTag = formatTag(row, "before");
      const afterTag = formatTag(row, "after");
      const amtText = (row.is_deposit ? "+" : "") + formatMoney(row.amount_usd);
      const tr = el(
        "tr",
        { className: row.status === "would_change" ? "row-accent-soft" : "" },
        el("td", {}, row.tx_date),
        el("td", { className: "muted" }, row.account_name),
        el("td", {}, row.description),
        el("td", { className: row.is_deposit ? "num gain" : "num" }, amtText),
        el("td", { className: "muted" }, beforeTag),
        el("td", {}, row.status === "would_change" ? el("strong", {}, afterTag) : "—"),
        el("td", {}, statusBadge(row)),
      );
      tbody.appendChild(tr);
    }

    const table = el(
      "table",
      { className: "compact-table" },
      el(
        "thead",
        {},
        el(
          "tr",
          {},
          el("th", {}, "Date"),
          el("th", {}, "Account"),
          el("th", {}, "Description"),
          el("th", { className: "num" }, "Amount"),
          el("th", {}, "Current Tag"),
          el("th", {}, "New Tag"),
          el("th", {}, "Impact"),
        ),
      ),
      tbody,
    );
    nodes.push(el("div", { className: "table-wrap" }, table));

    if (data.truncated) {
      nodes.push(
        el(
          "p",
          { className: "muted mt-035 m-0" },
          `Showing first ${data.rows.length} of ${data.matched_count} matched rows (changes listed first).`,
        ),
      );
    }

    container.replaceChildren(...nodes);
  }

  async function runPreview() {
    const seq = ++activeSeq;
    const fd = new FormData(form);
    try {
      const data = await postFormJson(
        "/expenses/rules/preview-impact",
        fd,
        "Could not preview rule impact.",
      );
      if (!data || seq !== activeSeq) return;
      renderPreview(data);
    } catch (err) {
      if (seq !== activeSeq) return;
      container.replaceChildren(
        el("p", { className: "loss m-0" }, err.message || "Could not preview rule impact."),
      );
    }
  }

  function schedulePreview() {
    if (debounceTimer) window.clearTimeout(debounceTimer);
    debounceTimer = window.setTimeout(runPreview, 250);
  }

  form.addEventListener("input", schedulePreview);
  form.addEventListener("change", schedulePreview);
  if (previewBtn) {
    previewBtn.addEventListener("click", (e) => {
      e.preventDefault();
      runPreview();
    });
  }
})();
