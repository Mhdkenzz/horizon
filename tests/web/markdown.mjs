// Prints the HTML that web/src/markdown.js makes of each text in a JSON list on stdin. A few lines stand in for the page.
import { readFileSync } from "node:fs";
const escape = text => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
class Node {}
class Text extends Node { constructor(data) { super(); this.data = data; } get html() { return escape(this.data); } }
class Element extends Node {
  constructor(tag) { super(); this.tag = tag; this.kids = []; this.attributes = []; }
  set className(value) { if (value) this.setAttribute("class", value); }
  setAttribute(name, value) { this.attributes.push(` ${name}="${escape(value)}"`); }
  append(...kids) { this.kids.push(...kids); }
  get html() { return `<${this.tag}${this.attributes.join("")}>${this.kids.map(kid => kid.html).join("")}</${this.tag}>`; }
}
Object.assign(globalThis, { Node, document: { createElement: tag => new Element(tag), createTextNode: text => new Text(text) } });
const { markdown } = await import("../../web/src/markdown.js");
console.log(JSON.stringify(JSON.parse(readFileSync(0, "utf8")).map(text => markdown(text).map(node => node.html).join(""))));
