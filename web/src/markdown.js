import { el } from "./components.js";

/* Turns a model's Markdown into page elements. Text only ever becomes text nodes, so nothing in a reply can run as HTML. */

const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])(?:(\s+)(.*)|$)/;
const FENCE = /^\s*(`{3,}|~{3,})\s*([^`\s]*)[^`]*$/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.+?)\s*$/;
const RULE = /^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/;
const QUOTE = /^\s{0,3}>\s?/;
const DIVIDER = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const DEPTH = 8;
// Lengths are bounded, so a long text with many unclosed marks stays quick to read.
const INLINE = new RegExp([
  "\\\\([\\\\`*_{}\\[\\]()#+\\-.!|~<>])",
  "(`+)([^`]|[^`][\\s\\S]{0,4000}?[^`])\\2(?!`)",
  "(\\*\\*|~~)(?=\\S)([\\s\\S]{1,2000}?\\*?)(?<=\\S)\\4",
  "(?<![\\p{L}\\p{N}_])__(?=\\S)([\\s\\S]{1,2000}?)(?<=\\S)__(?![\\p{L}\\p{N}_])",
  "\\*(?![\\s*])([\\s\\S]{1,2000}?)(?<![\\s*])\\*(?!\\*)",
  "(?<![\\p{L}\\p{N}_])_(?![\\s_])([\\s\\S]{1,2000}?)(?<![\\s_])_(?![\\p{L}\\p{N}_])",
  "!?\\[([^\\]\\n]{0,500})\\]\\(<?([^()\\s<>]{0,2000}(?:\\([^()\\s<>]{0,500}\\)[^()\\s<>]{0,2000}){0,3})>?(?:\\s+\"[^\"\\n]{0,300}\")?\\)",
  "(https?:\\/\\/[^\\s<>\"`]{1,2000})",
  "<br\\s*\\/?>",
].join("|"), "giu");

function link(label, address) {
  if (!/^(?:https?:\/\/|mailto:)/i.test(address)) return el("span", { title: address }, label);  // A file name, or something a page must not open.
  return el("a", { href: address, target: "_blank", rel: "noopener noreferrer" }, label);
}

function inline(text, depth = 0) {
  if (depth > DEPTH) return [text];
  const nodes = [];
  let from = 0;
  for (const match of text.matchAll(INLINE)) {
    if (match.index > from) nodes.push(text.slice(from, match.index));
    from = match.index + match[0].length;
    const [all, escaped, , code, mark, strong, strongLine, star, line, label, address, url] = match;
    const inside = value => inline(value, depth + 1);
    if (escaped) nodes.push(escaped);
    else if (code) nodes.push(el("code", {}, /^ .*\S.* $/s.test(code) ? code.slice(1, -1) : code));
    else if (strong) nodes.push(el(mark === "~~" ? "del" : "strong", {}, inside(strong)));
    else if (strongLine) nodes.push(el("strong", {}, inside(strongLine)));
    else if (star ?? line) nodes.push(el("em", {}, inside(star ?? line)));
    else if (address !== undefined) nodes.push(address ? link(label ? inside(label) : address, address) : all);
    else if (url) {
      let end = url.replace(/[.,;:!?*_~'\]]+$/, "");
      if (end.endsWith(")") && !end.includes("(")) end = end.replace(/\)+$/, "");
      nodes.push(link(end, end), url.slice(end.length));
    } else nodes.push(el("br"));
  }
  if (from < text.length) nodes.push(text.slice(from));
  return nodes;
}

function cells(row) {
  const line = row.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  return line.split(/(?<!\\)\|/).map(cell => cell.trim().replaceAll("\\|", "|"));
}

function table(rows) {
  const aligned = cells(rows[1]).map(cell => cell.endsWith(":") ? cell.startsWith(":") ? "center" : "right" : null);
  const head = cells(rows[0]);
  const row = (tag, values) => el("tr", {}, head.map((_, index) => el(tag, { class: aligned[index] ? `is-${aligned[index]}` : "" }, inline(values[index] ?? ""))));
  return el("div", { class: "md-table" }, el("table", {}, el("thead", {}, row("th", head)), el("tbody", {}, rows.slice(2).map(line => row("td", cells(line))))));
}

const isTable = (lines, at) => lines[at].includes("|") && lines[at + 1]?.includes("-") && lines[at + 1].includes("|")
  && DIVIDER.test(lines[at + 1]) && cells(lines[at]).length === cells(lines[at + 1]).length;
const startsBlock = (lines, at) => [FENCE, HEADING, RULE, QUOTE, ITEM].some(kind => kind.test(lines[at])) || isTable(lines, at);
const indent = line => /^\s*/.exec(line)[0].length;

function blocks(lines, options, depth = 0) {
  if (depth > DEPTH) return [el("p", {}, lines.join("\n"))];
  const nodes = [];
  let at = 0;
  while (at < lines.length) {
    const line = lines[at];
    if (!line.trim()) { at += 1; continue; }
    const fence = FENCE.exec(line);
    if (fence) {
      const closes = new RegExp(`^\\s*${fence[1][0]}{${fence[1].length},}\\s*$`), inset = indent(line), body = [];
      for (at += 1; at < lines.length && !closes.test(lines[at]); at += 1) body.push(lines[at].slice(Math.min(inset, indent(lines[at]))));
      at += 1;
      const text = body.join("\n");
      nodes.push(el("div", { class: "md-code" }, el("div", { class: "md-code-head" }, el("span", {}, fence[2]), options.copy?.(text)), el("pre", { tabindex: "0" }, el("code", {}, text))));
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      nodes.push(el(`h${Math.min(6, heading[1].length + 2)}`, {}, inline(heading[2].replace(/\s+#+$/, "")))); at += 1; continue;
    }
    if (RULE.test(line)) { nodes.push(el("hr")); at += 1; continue; }
    if (QUOTE.test(line)) {
      const body = [];
      for (; at < lines.length && QUOTE.test(lines[at]); at += 1) body.push(lines[at].replace(QUOTE, ""));
      nodes.push(el("blockquote", {}, blocks(body, options, depth + 1))); continue;
    }
    if (isTable(lines, at)) {
      const from = at;
      for (at += 2; at < lines.length && lines[at].trim() && lines[at].includes("|"); at += 1);
      nodes.push(table(lines.slice(from, at))); continue;
    }
    if (ITEM.test(line)) { at = list(lines, at, nodes, options, depth); continue; }
    const body = [line];
    for (at += 1; at < lines.length && lines[at].trim() && !startsBlock(lines, at); at += 1) body.push(lines[at]);
    nodes.push(el("p", {}, inline(body.join("\n"))));
  }
  return nodes;
}

function list(lines, at, nodes, options, depth) {
  const base = indent(lines[at]), first = ITEM.exec(lines[at])[2], ordered = /\d/.test(first), items = [];
  while (at < lines.length) {
    const item = ITEM.exec(lines[at]);
    if (!item || indent(lines[at]) < base || indent(lines[at]) > base + 1 || /\d/.test(item[2]) !== ordered || RULE.test(lines[at])) break;
    const inset = item[1].length + item[2].length + Math.min(4, (item[3] ?? " ").length), body = [item[4] ?? ""];
    for (at += 1; at < lines.length; at += 1) {
      const next = lines[at];
      if (!next.trim()) {
        let later = at + 1;
        while (later < lines.length && !lines[later].trim()) later += 1;
        if (later === lines.length || indent(lines[later]) < base + 2) break;
        body.push(""); at = later - 1;
      } else if (indent(next) >= base + 2) body.push(next.slice(Math.min(inset, indent(next))));
      else if (lines[at - 1].trim() && !startsBlock(lines, at)) body.push(next.trim());
      else break;
    }
    while (at < lines.length && !lines[at].trim()) at += 1;
    items.push(body);
  }
  nodes.push(el(ordered ? "ol" : "ul", ordered ? { start: parseInt(first, 10) } : {}, items.map(body => {
    const task = /^\[([ xX])\]\s+/.exec(body[0]);
    if (task) body[0] = body[0].slice(task[0].length);
    return el("li", { class: task ? "md-task" : "" }, task && el("input", { type: "checkbox", disabled: true, checked: task[1] !== " ", "aria-label": task[1] === " " ? "Not done" : "Done" }), blocks(body, options, depth + 1));
  })));
  return at;
}

/** `copy(text)` makes the button above a code block. */
export function markdown(text, options = {}) {
  return blocks(String(text).replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n"), options);
}
