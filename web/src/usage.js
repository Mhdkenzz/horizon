import { api } from "./api.js";
import { el, icon } from "./components.js";

const providers = [["claude", "Claude Code"], ["codex", "Codex"]];
const windows = [[300, "5-hour"], [10080, "7-day"]];
const formatPercent = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

function resetText(timestamp) {
  const minutes = Math.ceil((timestamp - Date.now()) / 60000);
  if (minutes <= 0) return "Reset due";
  const days = Math.floor(minutes / 1440), hours = Math.floor(minutes / 60) % 24;
  const left = days ? `${days}d ${hours}h` : hours ? `${hours}h ${minutes % 60}m` : `${minutes}m`;
  return `Resets in ${left}`;
}

export function createUsagePanel() {
  const title = el("h2", { id: "usage-title", tabindex: "-1" }, "Subscription usage");
  const refresh = el("button", { class: "usage-refresh", type: "button", "aria-label": "Refresh usage" }, icon("refresh", 14), "Refresh");
  const status = el("p", { class: "usage-status", role: "status" });
  const results = el("div", { class: "usage-results" });
  const panel = el("section", { class: "usage-panel", id: "usage-panel", role: "dialog", "aria-labelledby": title.id, hidden: true },
    el("header", { class: "usage-header" }, title, refresh), status, results);
  const trigger = el("button", { class: "provider-info usage-trigger", type: "button", "aria-controls": panel.id,
    "aria-expanded": "false", "aria-haspopup": "dialog" }, icon("chart", 17), el("span", {}, "Usage"), icon("chevronDown", 13));
  const node = el("div", { class: "usage-control" }, trigger, panel);
  let loading = false, clock;

  function updateResets() {
    for (const time of results.querySelectorAll("time")) {
      const text = resetText(Date.parse(time.dateTime));
      if (text !== time.textContent) time.textContent = text;
    }
  }

  function render(usage) {
    results.replaceChildren(...providers.map(([id, label]) => {
      const data = usage?.[id];
      const group = el("section", { class: "usage-provider", "aria-label": label }, el("h3", {}, label));
      if (!data?.windows?.length) {
        group.append(el("p", { class: "usage-unavailable" }, data?.error || "Usage is unavailable."));
        return group;
      }
      for (const [duration, name] of windows) {
        const window = data.windows.find(item => item.duration_minutes === duration);
        const row = el("div", { class: "usage-window" }, el("strong", {}, name));
        if (!window) row.append(el("span", { class: "usage-reset" }, "Not reported"));
        else {
          const used = window.used_percent;
          const reset = Number.isFinite(Date.parse(window.resets_at))
            ? el("time", { class: "usage-reset", datetime: window.resets_at })
            : el("span", { class: "usage-reset" }, "Reset not reported");
          row.append(reset, el("meter", { class: "usage-bar", min: 0, max: 100, value: used,
            "data-level": used >= 90 ? "high" : used >= 70 ? "medium" : "normal", "aria-label": `${label} ${name} usage` }),
          el("span", { class: "usage-percent", "aria-hidden": "true" }, `${formatPercent.format(used)}%`));
        }
        group.append(row);
      }
      return group;
    }));
    updateResets();
  }

  async function load() {
    if (loading) return;
    loading = true;
    refresh.setAttribute("aria-disabled", "true");
    status.classList.remove("usage-announcement");
    status.textContent = "Checking usage…";
    try {
      const usage = await api.providerUsage();
      render(usage);
      status.textContent = providers.every(([id]) => !usage?.[id]?.windows?.length)
        ? "Usage could not be read." : "Usage updated.";
      status.classList.add("usage-announcement");
    } catch (error) {
      results.replaceChildren();
      status.textContent = error.status === 429 ? "Usage is already being refreshed. Try again shortly."
        : "Could not read usage from Horizon. Try refreshing.";
    } finally {
      refresh.removeAttribute("aria-disabled");
      loading = false;
    }
  }

  function close(restoreFocus = false) {
    if (panel.hidden) return;
    panel.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    clearInterval(clock);
    if (restoreFocus) trigger.focus();
  }

  trigger.addEventListener("click", () => {
    if (!panel.hidden) return close(true);
    panel.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    title.focus({ preventScroll: true });
    updateResets();
    clock = setInterval(updateResets, 15000);
    void load();
  });
  refresh.addEventListener("click", load);
  document.addEventListener("click", event => { if (!node.contains(event.target)) close(); });
  node.addEventListener("keydown", event => {
    if (!panel.hidden && event.key === "Escape") {
      event.stopPropagation();
      close(true);
    }
  });
  return { node, close };
}
