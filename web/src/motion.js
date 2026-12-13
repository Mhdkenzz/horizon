// Horizon's motion system, matching Arc's: damped springs on transform and opacity only, so the
// browser can run them on the compositor. Each spring is turned into a CSS linear() easing once,
// at startup, and shared by CSS transitions (through custom properties) and the Web Animations API.

export const SPRINGS = {
  snappy: { stiffness: 1400, damping: .78 },
  gentle: { stiffness: 320, damping: .92 },
  bouncy: { stiffness: 520, damping: .52 },
  wobbly: { stiffness: 260, damping: .38 },
};

const reducedQuery = typeof matchMedia === "function" ? matchMedia("(prefers-reduced-motion: reduce)") : null;
export function reducedMotion() { return Boolean(reducedQuery?.matches); }

const supportsLinear = typeof CSS !== "undefined" && CSS.supports?.("transition-timing-function", "linear(0, 1)");
const FALLBACK = {
  snappy: "cubic-bezier(.2, .9, .25, 1.05)",
  gentle: "cubic-bezier(.22, 1, .36, 1)",
  bouncy: "cubic-bezier(.34, 1.56, .64, 1)",
  wobbly: "cubic-bezier(.34, 1.8, .5, 1)",
};

/** Position of a unit spring released from 0 towards 1 at time t (seconds), mass 1. */
function springAt({ stiffness, damping }, t) {
  const omega = Math.sqrt(stiffness);
  const zeta = Math.min(damping, .999);
  const decay = zeta * omega;
  const omegaD = omega * Math.sqrt(1 - zeta * zeta);
  return 1 - Math.exp(-decay * t) * (Math.cos(omegaD * t) + (decay / omegaD) * Math.sin(omegaD * t));
}

/** Returns { easing, duration } for one spring: a linear() curve sampled until it settles. */
export function springCurve(spec, samples = 44) {
  let settle = 0;
  for (let t = 0; t <= 3; t += .002) if (Math.abs(1 - springAt(spec, t)) > .0015) settle = t;
  const duration = Math.max(120, Math.round((settle + .016) * 1000));
  if (!supportsLinear) return { easing: FALLBACK[Object.keys(SPRINGS).find(key => SPRINGS[key] === spec)] ?? FALLBACK.gentle, duration };
  const stops = [];
  for (let i = 0; i <= samples; i += 1) {
    const value = i === samples ? 1 : springAt(spec, (i / samples) * duration / 1000);
    stops.push(Number(value.toFixed(4)));
  }
  return { easing: `linear(${stops.join(", ")})`, duration };
}

export const CURVES = Object.fromEntries(Object.entries(SPRINGS).map(([name, spec]) => [name, springCurve(spec)]));

/** Publishes every spring as --spring-<name> and --spring-<name>-ms for the stylesheet. */
export function installSprings(target = document.documentElement) {
  for (const [name, curve] of Object.entries(CURVES)) {
    target.style.setProperty(`--spring-${name}`, curve.easing);
    target.style.setProperty(`--spring-${name}-ms`, `${curve.duration}ms`);
  }
  const sync = () => target.classList.toggle("reduce-motion", reducedMotion());
  sync(); reducedQuery?.addEventListener?.("change", sync);
}

/** Runs keyframes on a spring. Resolves when done; a no-op under reduced motion. */
export function spring(node, keyframes, name = "gentle", { delay = 0, duration, fill = "backwards" } = {}) {
  if (!node || reducedMotion() || typeof node.animate !== "function") return Promise.resolve();
  const curve = CURVES[name] ?? CURVES.gentle;
  const animation = node.animate(keyframes, { duration: duration ?? curve.duration, easing: curve.easing, delay, fill });
  return animation.finished.catch(() => {});
}

function fade(node, from, to, duration, delay = 0) {
  if (!node || reducedMotion() || typeof node.animate !== "function") return Promise.resolve();
  return node.animate({ opacity: [from, to] }, { duration, delay, easing: "ease-out", fill: "backwards" }).finished.catch(() => {});
}

/** Message entry: your bubbles pop from the composer, replies rise and unroll top to bottom. */
export function enterMessage(node, index = 0) {
  if (!node || reducedMotion()) return;
  const delay = index * 45;
  const user = node.classList.contains("user-message");
  if (user) {
    node.style.transformOrigin = "100% 100%";
    spring(node, { transform: ["translate(10px, 18px) scale(.9)", "none"] }, "bouncy", { delay });
    void fade(node, 0, 1, 140, delay);
    return;
  }
  spring(node, { transform: ["translateY(14px)", "none"] }, "gentle", { delay });
  void fade(node, 0, 1, 180, delay);
  const avatar = node.querySelector(".message-avatar");
  spring(avatar, { transform: ["scale(.4) rotate(-90deg)", "none"] }, "wobbly", { delay });
  const content = node.querySelector(".message-content, .tool-history");
  if (content) {
    // Longer replies take a little longer to unroll, as they do in Arc.
    const height = content.getBoundingClientRect().height || 40;
    const duration = Math.round(Math.min(1100, 260 + height * 1.6));
    spring(content, { clipPath: ["inset(0 0 100% 0 round 6px)", "inset(0 0 0 0 round 6px)"] }, "gentle", { delay: delay + 40, duration });
  }
}

/** Shows or hides an element with a spring, keeping `hidden` in sync for assistive tech. */
export function presence(node, visible, { enter = "bouncy", from = "translateY(10px) scale(.92)" } = {}) {
  if (!node) return;
  const shown = !node.hidden && node.dataset.leaving !== "true";
  if (visible === shown) return;
  if (visible) {
    delete node.dataset.leaving;
    node.getAnimations?.().forEach(animation => animation.cancel());
    node.hidden = false;
    spring(node, { transform: [from, "none"] }, enter);
    void fade(node, 0, 1, 160);
    return;
  }
  if (reducedMotion() || typeof node.animate !== "function") { node.hidden = true; return; }
  node.dataset.leaving = "true";
  const out = node.animate({ transform: ["none", from], opacity: [1, 0] }, { duration: 160, easing: "cubic-bezier(.4, 0, 1, 1)", fill: "forwards" });
  out.finished.then(() => {
    if (node.dataset.leaving !== "true") return;
    delete node.dataset.leaving; node.hidden = true; out.cancel();
  }).catch(() => {});
}

/** Records element positions by key so a later call can play the moves (FLIP). */
export function measure(nodes, keyOf) {
  const rects = new Map();
  for (const node of nodes) { const key = keyOf(node); if (key) rects.set(key, node.getBoundingClientRect()); }
  return rects;
}

export function playMoves(before, nodes, keyOf, { enterFrom = "translateX(-14px)" } = {}) {
  if (reducedMotion()) return;
  let entering = 0;
  for (const node of nodes) {
    const key = keyOf(node);
    const previous = key ? before.get(key) : null;
    if (!previous) {
      if (!before.size) continue;
      spring(node, { transform: [enterFrom, "none"] }, "bouncy", { delay: entering * 40 });
      void fade(node, 0, 1, 180, entering * 40); entering += 1;
      continue;
    }
    const now = node.getBoundingClientRect();
    const dy = previous.top - now.top;
    if (Math.abs(dy) > .5) spring(node, { transform: [`translateY(${dy}px)`, "none"] }, "gentle");
  }
}

/** Slides an underline or pill to sit under `target` inside its positioned parent. */
export function moveInk(ink, target, { instant = false } = {}) {
  if (!ink || !target || !target.offsetParent) return;
  const parent = ink.offsetParent ?? ink.parentElement;
  const box = target.getBoundingClientRect(); const origin = parent.getBoundingClientRect();
  const left = box.left - origin.left + parent.scrollLeft; const width = box.width;
  if (instant || reducedMotion() || !ink.dataset.placed) ink.style.transition = "none";
  else ink.style.transition = "";
  ink.style.transform = `translateX(${left}px)`;
  ink.style.width = `${width}px`;
  ink.dataset.placed = "true";
  if (ink.style.transition === "none") { void ink.offsetWidth; ink.style.transition = ""; }
}

/** A short throw along a direction that a bouncy spring pulls back. */
export function kick(node, dx = 6, dy = -6) {
  spring(node, { transform: [`translate(${dx}px, ${dy}px) rotate(12deg)`, "none"] }, "wobbly");
}

/** Pops a node in place, for a status that just changed. */
export function pop(node, from = .55) {
  spring(node, { transform: [`scale(${from})`, "none"] }, "wobbly");
}

/** Brings a replaced panel in from the side its tab sits on. */
export function swapIn(node, direction = 0) {
  if (!node) return;
  const dx = direction === 0 ? 0 : direction > 0 ? 22 : -22;
  spring(node, { transform: [`translate(${dx}px, ${direction === 0 ? 8 : 0}px)`, "none"] }, "gentle");
  void fade(node, 0, 1, 200);
}

/** The Horizon orb: a glowing core with an orbiting comet arc and two eyes that blink. */
export function orb(el, size = "small") {
  return el("span", { class: `orb orb-${size}`, "aria-hidden": "true" },
    el("span", { class: "orb-arc" }), el("span", { class: "orb-core" }, el("i", {}), el("i", {})));
}
