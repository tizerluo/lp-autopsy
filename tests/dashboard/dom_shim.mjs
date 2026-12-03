// Minimal DOM for running the dashboard's page modules in Node tests (no npm packages). It covers what ui.js /
// charts.js / pages use: elements and SVG elements, text nodes, attributes, className, dataset, style, append /
// prepend / replaceChildren, textContent, listeners (plus a dispatch() helper), focus, hidden, and querySelectorAll for
// ".class" and "[attr]" / "[data-x]".

class Node {}
Node.ELEMENT_NODE = 1;
Node.TEXT_NODE = 3;

class Text extends Node {
  constructor(data) { super(); this.nodeType = Node.TEXT_NODE; this.data = String(data); this.parentNode = null; }
  get textContent() { return this.data; }
}

class Element extends Node {
  constructor(tag, ns = null) {
    super();
    Object.assign(this, { nodeType: Node.ELEMENT_NODE, tagName: tag.toUpperCase(), namespaceURI: ns, childNodes: [], parentNode: null,
      attrs: new Map(), dataset: {}, style: {}, listeners: {}, hidden: false });
  }
  get children() { return this.childNodes.filter((n) => n.nodeType === Node.ELEMENT_NODE); }
  get parentElement() { return this.parentNode; }
  get className() { return this.getAttribute("class") || ""; }
  set className(value) { this.setAttribute("class", value); }
  setAttribute(key, value) { this.attrs.set(key, String(value)); }
  getAttribute(key) { return this.attrs.has(key) ? this.attrs.get(key) : null; }
  hasAttribute(key) { return this.attrs.has(key); }
  removeAttribute(key) { this.attrs.delete(key); }
  adopt(child) { const node = child instanceof Node ? child : new Text(child); node.parentNode = this; return node; }
  append(...children) { for (const child of children) this.childNodes.push(this.adopt(child)); }
  prepend(...children) { this.childNodes.unshift(...children.map((child) => this.adopt(child))); }
  replaceChildren(...children) { this.childNodes = []; this.append(...children); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(value) { this.childNodes = [this.adopt(String(value))]; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  // Test helper: run this element's listeners, then its ancestors' (bubbling), with a minimal event object.
  dispatch(type, props = {}) {
    const event = { type, target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...props };
    for (let node = this; node; node = node.parentNode) for (const fn of (node.listeners && node.listeners[type]) || []) fn(event);
    return event;
  }
  focus() { globalThis.document.activeElement = this; }
  contains(node) { for (let x = node; x; x = x.parentNode) if (x === this) return true; return false; }
  descendants() { return this.children.flatMap((c) => [c, ...c.descendants()]); }
  matches(selector) {
    if (selector.startsWith(".")) {
      const have = this.className.split(/\s+/);
      return selector.slice(1).split(".").every((c) => have.includes(c));
    }
    const attr = /^(\w*)\[([\w-]+)\]$/.exec(selector);
    if (attr) {
      const [, tag, name] = attr;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (!name.startsWith("data-")) return this.hasAttribute(name);
      return name.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase()) in this.dataset;
    }
    return this.tagName === selector.toUpperCase();
  }
  // Space-separated descendant selectors of simple parts, e.g. ".ov-legend li"; "a > b" for a direct child, and
  // "tag[attr]" (e.g. "details[open] > summary").
  querySelectorAll(selector) {
    let scope = [this];
    let child = false;
    for (const part of selector.trim().split(/\s+/)) {
      if (part === ">") { child = true; continue; }
      scope = [...new Set(scope.flatMap((e) => (child ? e.children : e.descendants()).filter((d) => d.matches(part))))];
      child = false;
    }
    return scope;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const frames = [];
globalThis.Node = Node;
globalThis.document = {
  createElement: (tag) => new Element(tag),
  createElementNS: (ns, tag) => new Element(tag, ns),
  addEventListener() {},
  querySelectorAll: () => [],
  activeElement: null,
};
globalThis.window = { matchMedia: () => ({ matches: false }) };
globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };

// Run queued animation frames at the given clock times (ms since performance.now() at the start of the roll).
export function runFrames(times) {
  const start = performance.now();
  for (const t of times) {
    const batch = frames.splice(0);
    for (const fn of batch) fn(start + t);
  }
}

export function setReducedMotion(reduce) {
  globalThis.window.matchMedia = () => ({ matches: reduce });
}

export { Element };
