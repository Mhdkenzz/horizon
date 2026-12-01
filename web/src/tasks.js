import { api } from "./api.js";
import { el } from "./components.js";

function button(text, action, disabled = false) {
  const node = el("button", { class: "small-primary", type: "button", disabled }, text);
  node.addEventListener("click", action);
  return node;
}

function pretty(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

export function createTaskPanel({ changed, notice, resume }) {
  let id = null, detail = null, checklist = null, review = null, task = null, pending = false;
  let sequence = 0, repositories = [], agents = [];
  const draft = { repository: "", directory: "", verification: "", agent: "" };

  async function call(action) {
    if (pending) return;
    pending = true;
    changed();
    try { await action(); } catch (error) { notice(error.message); }
    finally { pending = false; changed(); }
  }

  async function load(runId, { reset = false } = {}) {
    if (runId !== id || reset) {
      id = runId; detail = null; review = null; task = null; checklist = null;
    }
    const version = ++sequence;
    if (!id) { changed(); return; }
    try {
      const result = await api.run(id);
      if (version !== sequence) return;
      detail = result;
      checklist = detail.criteria;
      if (detail.run.status !== "running" && detail.inputs?.task_id) {
        try {
          const entry = await api.task(detail.inputs.task_id);
          if (version !== sequence) return;
          task = entry.task;
          if (task.status === "discarded") { review = null; changed(); return; }
          const value = await api.reviewTask(detail.inputs.task_id);
          if (version !== sequence) return;
          review = value; task = value.task;
        } catch {
          if (version !== sequence) return;
          review = null;
        }
      }
      changed();
    } catch (error) { if (version === sequence) notice(error.message); }
  }

  async function configuration() {
    const [repos, profiles] = await Promise.all([api.repositories(), api.agents()]);
    repositories = repos.repositories;
    agents = profiles.agents;
    if (!agents.some(item => item.name === draft.agent)) draft.agent = "";
    if (!repositories.some(item => item.id === draft.repository)) draft.repository = "";
    changed();
  }

  async function prepare(mode) {
    const payload = draft.agent ? { agent: draft.agent } : {};
    if (!draft.repository || mode === "room") return payload;
    if (draft.verification.trim()) {
      let argv;
      try { argv = JSON.parse(draft.verification); }
      catch { throw new Error("Enter the verification command as a JSON array of arguments."); }
      if (!Array.isArray(argv) || !argv.length || argv.some(value => typeof value !== "string" || !value.trim())) {
        throw new Error("Enter a non-empty verification command as a JSON array of strings.");
      }
      payload.verification = argv;
    }
    payload.mode = "coding";
    payload.task_id = (await api.createTask(draft.repository)).task.id;
    return payload;
  }

  function render(container, busy) {
    const criteria = checklist ?? detail?.criteria ?? [];
    if (id || criteria.length) {
      const heading = el("div", { class: "task-heading" },
        el("h3", {}, "Acceptance criteria"),
        detail?.run ? el("span", {}, detail.run.status) : null);
      container.append(heading);
      if (criteria.length) {
        const list = el("ol", { class: "task-checklist" });
        for (const item of criteria) {
          list.append(el("li", { class: `task-check ${item.status}` },
            el("strong", {}, item.status === "verified" ? "Verified" : "Pending"),
            el("span", {}, item.description),
            item.note ? el("small", {}, item.note) : null,
            item.evidence ? el("a", { href: `#step-${item.evidence}` }, "View evidence") : null));
        }
        container.append(list);
      } else container.append(el("p", { class: "context-intro" }, busy ? "Identifying acceptance criteria…" : "No acceptance criteria were saved."));
      const steps = (detail?.steps ?? []).filter(item => item.kind === "tool");
      if (steps.length) {
        container.append(el("h3", { class: "task-subheading" }, "Tool results"));
        for (const step of steps) {
          const result = el("details", { class: "task-result", id: `step-${step.id}` },
            el("summary", {}, `${step.name} · ${step.status}`),
            el("pre", { class: "tool-output" }, pretty(step.result ?? step.input)));
          if (step.result?.artifact) {
            result.append(button("Load full output", async event => {
              const control = event.currentTarget;
              control.disabled = true;
              try { const value = await api.artifact(id, step.id); result.querySelector("pre").textContent = pretty(value.artifact); }
              catch (error) { notice(error.message); }
              finally { control.disabled = false; }
            }));
          }
          container.append(result);
        }
      }
      if (review) {
        container.append(el("h3", { class: "task-subheading" }, "Review changes"));
        if (review.diff) container.append(el("pre", { class: "tool-output task-diff" }, review.diff));
        else container.append(el("p", { class: "context-intro" }, "There are no file changes."));
        if (task.status === "open") {
          const change = decision => call(async () => {
            const value = await api.decideTask(task.id, decision, review.digest);
            task = value.task;
            if (decision === "discarded") review = null;
          });
          container.append(el("div", { class: "skill-actions" },
            button("Accept reviewed diff", () => change("accepted"), busy || pending || !review.diff),
            button("Discard changes", () => change("discarded"), busy || pending)));
        }
      }
      if (task && task.status !== "open") {
        container.append(el("p", { class: "context-intro" },
          task.commit_id ? `Accepted on ${task.branch}` : "Changes discarded."));
      }
      if (["incomplete", "failed", "interrupted", "cancelled"].includes(detail?.run.status)
          && detail.inputs && (!task || task.status === "open")) {
        container.append(button("Resume run", () => call(() => resume(id)), busy || pending));
      }
    }

    const setup = el("section", { class: "task-setup" }, el("h3", {}, "Next run"));
    const select = el("select", { "aria-label": "Repository", disabled: busy },
      el("option", { value: "" }, "Chat workspace"),
      ...repositories.map(repo => el("option", { value: repo.id }, repo.path)));
    select.value = draft.repository;
    select.addEventListener("change", () => { draft.repository = select.value; changed(); });
    setup.append(el("label", {}, "Repository", select));
    const path = el("input", { "aria-label": "Repository path", placeholder: "/path/to/repo", value: draft.directory, disabled: busy });
    path.addEventListener("input", () => { draft.directory = path.value; });
    setup.append(el("div", { class: "task-repo-add" }, path,
      button("Add", () => call(async () => {
        const value = await api.registerRepo(draft.directory.trim());
        draft.repository = value.repository.id;
        draft.directory = "";
        await configuration();
      }), busy || pending)));
    if (draft.repository) {
      const verify = el("input", { "aria-label": "Verification command", placeholder: '["python3", "-m", "unittest"]',
        value: draft.verification, disabled: busy });
      verify.addEventListener("input", () => { draft.verification = verify.value; });
      setup.append(el("label", {}, "Verification command (JSON arguments)", verify));
    }
    if (agents.length) {
      const profile = el("select", { "aria-label": "Agent profile", disabled: busy },
        el("option", { value: "" }, "Default agent"),
        ...agents.map(agent => el("option", { value: agent.name }, agent.name)));
      profile.value = draft.agent;
      profile.addEventListener("change", () => { draft.agent = profile.value; });
      setup.append(el("label", {}, "Agent profile", profile));
    }
    container.append(setup);
  }

  return { load, configuration, prepare, render, profile: () => draft.agent,
    update(criteria) { checklist = criteria; changed(); } };
}
