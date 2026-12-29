import { api } from "./api.js";
import { el, icon } from "./components.js";

const providerOrder = ["codex", "ollama", "lmstudio", "openai"];
const providerKinds = { codex: "Subscription", ollama: "Local", lmstudio: "Local", openai: "Compatible API" };
const providerIcons = { codex: "spark", ollama: "command", lmstudio: "command", openai: "arrow" };
const orderedProviders = providers => providerOrder.map(id => providers.find(p => p.id === id)).filter(Boolean);
const providerIcon = p => el("span", { class: `provider-symbol provider-symbol-${p?.id ?? "codex"}` }, icon(providerIcons[p?.id] ?? "spark", 15));
const modelLabel = (provider, id) => provider?.modelDetails[id]?.label || (id === "default" ? "Codex default" : id);
const used = window => Math.round(Math.min(100, Math.max(0, window.used_percent)));

function windowLabel(minutes) {
  if (!minutes) return "Usage";
  if (minutes % 1440 === 0) return `${minutes / 1440}-day`;
  if (minutes % 60 === 0) return `${minutes / 60}-hour`;
  return `${minutes}-minute`;
}

export function createModelPicker({ onSelect, onManage }) {
  let providers = [], choice = {}, active = "", drawn = [];
  const panel = el("section", { id: "model-picker", class: "model-picker-panel", popover: "auto",
    role: "dialog", "aria-labelledby": "model-picker-title" });
  const trigger = el("button", { class: "model-picker-trigger", type: "button", popovertarget: panel.id,
    "aria-haspopup": "dialog", "aria-expanded": "false", disabled: true });
  const title = el("h2", { id: "model-picker-title" }, "Model for this conversation");
  const providerList = el("div", { class: "model-picker-providers", role: "group", "aria-label": "Providers" });
  const modelList = el("div", { class: "model-picker-models", role: "group", "aria-label": "Models" });
  const search = el("input", { type: "search", class: "model-picker-search", placeholder: "Find a model…",
    "aria-label": "Find a model", autocomplete: "off" });
  const results = el("div", { class: "model-picker-results" }, search, modelList);
  const status = el("span", { class: "model-picker-status" });
  const manage = el("button", { class: "model-picker-manage", type: "button", onclick: () => {
    panel.hidePopover();
    onManage();
  } }, icon("settings", 14), "Manage providers");
  panel.append(el("header", { class: "model-picker-heading" }, title),
    el("div", { class: "model-picker-columns" }, providerList, results),
    el("footer", { class: "model-picker-footer" }, status, manage));
  const node = el("div", { class: "model-picker" }, trigger, panel);

  function renderProviders() {
    providerList.replaceChildren(...orderedProviders(providers).map(p => el("button", {
      class: "model-picker-provider", type: "button", "aria-pressed": String(p.id === active),
      "aria-label": p.label,
      onclick: event => {
        active = p.id;
        search.value = "";
        for (const button of providerList.children) button.setAttribute("aria-pressed", String(button === event.currentTarget));
        renderModels();
      },
    }, providerIcon(p), el("span", { class: "model-picker-row-copy" }, el("strong", {}, p.id === "openai" ? "OpenAI" : p.label),
      el("small", {}, providerKinds[p.id])))));
  }

  function renderModels() {
    const provider = providers.find(p => p.id === active);
    const query = search.value.trim().toLowerCase();
    const available = provider?.configured ? [...provider.models] : [];
    if (provider?.configured && choice.provider === active && choice.model && !available.includes(choice.model)) {
      available.unshift(choice.model);
    }
    const models = query ? available.filter(id => `${id} ${modelLabel(provider, id)}`.toLowerCase().includes(query)) : available;
    status.textContent = provider?.usage.length
      ? provider.usage.map(window => `${windowLabel(window.duration_minutes)} · ${used(window)}% used`).join("  /  ")
      : provider?.configured ? `${available.length} ${available.length === 1 ? "model" : "models"}` : "";
    search.hidden = !available.length;
    if (!models.length) {
      modelList.replaceChildren(el("p", { class: "model-picker-empty" },
        query ? "No matching models." : provider?.detail || `${provider?.label ?? "Provider"} is unavailable.`));
      return;
    }
    modelList.replaceChildren(...models.map(id => {
      const selected = choice.provider === active && choice.model === id;
      const label = modelLabel(provider, id);
      const description = provider.modelDetails[id]?.description;
      return el("button", {
        class: "model-picker-model", type: "button", "aria-pressed": String(selected),
        title: description ? `${id} · ${description}` : id,
        onclick: () => { panel.hidePopover(); onSelect(provider.id, id); },
      }, el("span", { class: "model-picker-row-copy" }, el("strong", {}, label),
        id === provider.default_model ? el("small", {}, "Default") : null),
      selected ? icon("check", 15) : null);
    }));
    modelList.scrollTop = 0;
  }

  function position() {
    if (!panel.matches(":popover-open")) return;
    const box = trigger.getBoundingClientRect();
    const left = Math.max(10, Math.min(box.right - panel.offsetWidth, window.innerWidth - panel.offsetWidth - 10));
    panel.style.left = `${left}px`;
    panel.style.top = `${box.bottom + 9}px`;
    panel.style.maxHeight = `${window.innerHeight - box.bottom - 19}px`;
  }

  panel.addEventListener("beforetoggle", event => {
    const opening = event.newState === "open";
    trigger.setAttribute("aria-expanded", String(opening));
    if (opening) {
      active = choice.provider || orderedProviders(providers)[0]?.id;
      search.value = "";
      renderProviders();
      renderModels();
    }
  });
  panel.addEventListener("toggle", position);
  window.addEventListener("resize", position);
  search.addEventListener("input", renderModels);
  panel.addEventListener("keydown", event => {
    if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
    const list = event.target.closest(".model-picker-providers, .model-picker-models") || modelList;
    const items = [...list.querySelectorAll("button")];
    const next = items.indexOf(document.activeElement) + (event.key === "ArrowDown" ? 1 : -1);
    if (items[next]) { event.preventDefault(); items[next].focus(); }
  });

  return { node, update(config, providerId, model, disabled) {
    const next = [config, providerId, model, disabled];
    if (drawn.length && next.every((value, index) => value === drawn[index])) return;
    drawn = next;
    providers = config?.providers ?? [];
    choice = { provider: providerId, model };
    const provider = providers.find(p => p.id === providerId);
    const label = modelLabel(provider, model) || (provider ? "Choose model" : "Models");
    trigger.disabled = disabled || !providers.length;
    if (trigger.disabled && panel.matches(":popover-open")) panel.hidePopover();
    trigger.setAttribute("aria-label", `Choose provider and model. ${provider ? `${provider.label}, ` : ""}${label}`);
    trigger.replaceChildren(providerIcon(provider), el("span", { class: "model-picker-current" }, label),
      provider ? el("span", { class: "model-picker-current-provider" }, provider.label) : "", icon("chevronDown", 13));
    if (panel.matches(":popover-open")) { renderProviders(); renderModels(); }
  } };
}

export function createProviderSettings({ getConfig, refreshConfig }) {
  const cards = el("div", { class: "provider-settings-list" });
  const feedback = el("p", { class: "provider-settings-feedback", role: "status", hidden: true });
  const title = el("h2", { id: "provider-settings-title" }, "Providers");
  const refresh = el("button", { class: "small-primary", type: "button", onclick: () => {
    setFeedback("");
    refreshProviders().catch(error => setFeedback(error.message));
  } }, "Refresh");
  const close = el("button", { class: "icon-button", type: "button", "aria-label": "Close providers",
    onclick: () => dialog.close(), autofocus: true }, icon("close", 16));
  const dialog = el("dialog", { class: "provider-settings", "aria-labelledby": title.id },
    el("header", { class: "provider-settings-heading" }, title, close),
    cards, feedback, el("footer", { class: "provider-settings-footer" }, refresh));
  let refreshRequest, connecting = false, checkingLogin = false, trackingLogin = false, loginURL = "", loginTimer;

  function setFeedback(message) {
    feedback.textContent = message;
    feedback.hidden = !message;
  }

  function render() {
    const providers = orderedProviders(getConfig()?.providers ?? []);
    cards.replaceChildren(...providers.map(provider => {
      const codex = provider.id === "codex";
      const status = provider.detail || (provider.configured
        ? (providerKinds[provider.id] === "Local" ? "Local model server" : "Endpoint configured")
        : provider.id === "lmstudio" ? "Start the LM Studio server, then refresh."
          : "Configure an OpenAI-compatible endpoint on the Horizon server.");
      const action = codex && provider.connection !== "missing"
        ? loginURL
          ? el("a", { class: "small-primary", href: loginURL, target: "_blank", rel: "noopener noreferrer" }, "Open ChatGPT")
          : el("button", { class: "small-primary", type: "button", onclick: connect, disabled: connecting },
            connecting ? "Preparing…" : trackingLogin ? "Continue sign-in" : provider.configured ? "Reconnect" : "Connect")
        : null;
      const limits = provider.usage.map(window => {
        const label = windowLabel(window.duration_minutes);
        const reset = window.resets_at ? new Date(window.resets_at * 1000) : null;
        const resetText = reset && !Number.isNaN(reset.valueOf())
          ? `Resets ${new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(reset)}`
          : "";
        return el("div", { class: "provider-usage-window" },
          el("span", {}, `${label} limit`), el("strong", {}, `${used(window)}% used`),
          el("meter", { min: 0, max: 100, value: used(window), "aria-label": `${label} subscription usage` }),
          resetText ? el("small", {}, resetText) : null);
      });
      return el("section", { class: "provider-settings-card", "aria-label": provider.label },
        el("div", { class: "provider-settings-card-heading" }, providerIcon(provider),
          el("span", { class: "model-picker-row-copy" }, el("strong", {}, provider.label), el("small", {}, status)), action),
        limits.length ? el("div", { class: "provider-usage" }, limits) : null);
    }));
    refresh.disabled = Boolean(refreshRequest);
  }

  function refreshProviders() {
    if (refreshRequest) return refreshRequest;
    refreshRequest = refreshConfig().finally(() => {
      refreshRequest = null;
      render();
    });
    render();
    return refreshRequest;
  }

  async function watchLogin() {
    if (checkingLogin || (!dialog.open && !trackingLogin)) return;
    if (!getConfig()?.providers.some(provider => provider.id === "codex")) return;
    clearTimeout(loginTimer);
    checkingLogin = true;
    try {
      const status = await api.codexLoginStatus();
      if (status.pending) {
        if (!trackingLogin) {
          trackingLogin = true;
          setFeedback("Waiting for ChatGPT sign-in.");
          render();
        }
        return;
      }
      const wasTracking = trackingLogin;
      trackingLogin = false;
      loginURL = "";
      const isConnected = () => getConfig()?.providers.some(p => p.id === "codex" && p.configured);
      if (status.succeeded && (wasTracking || !isConnected())) {
        setFeedback("Codex connected. Loading models and usage…");
        await refreshConfig(false);
        render();
        await refreshProviders();
        setFeedback(isConnected() ? "Codex connected." : "Could not verify the Codex connection. Try Refresh.");
      } else if (wasTracking) {
        setFeedback(status.error || (isConnected() ? "Codex connected." : "Start ChatGPT sign-in again."));
        render();
      }
    } catch (error) {
      setFeedback(error.message);
    } finally {
      checkingLogin = false;
      if (trackingLogin) loginTimer = setTimeout(watchLogin, 2000);
    }
  }

  async function connect() {
    if (connecting) return;
    connecting = true;
    setFeedback("");
    render();
    try {
      loginURL = (await api.codexLogin()).url;
      trackingLogin = true;
      setFeedback("Open ChatGPT to finish signing in.");
      watchLogin();
    } catch (error) { setFeedback(error.message); }
    finally {
      connecting = false;
      render();
      if (loginURL) cards.querySelector("a")?.focus();
    }
  }

  window.addEventListener("focus", watchLogin);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) watchLogin(); });
  return { node: dialog, open() {
    if (dialog.open) return;
    render();
    dialog.showModal();
    watchLogin();
    if (!getConfig()) refreshProviders().then(watchLogin).catch(error => setFeedback(error.message));
  } };
}
