import assert from "node:assert/strict";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";

// Minimal synthetic DOM host so React hooks, effects, clicks and form submits run in-process.
class DomElement extends EventTarget {
  nodeType = 1;
  children = [];
  attributes = new Map();
  textContent = "";
  style = {};
  value = "";
  disabled = false;
  scrollHeight = 0;
  scrollTop = 0;

  constructor(doc, tag) {
    super();
    this.ownerDocument = doc;
    this.nodeName = this.tagName = tag.toUpperCase();
  }
  focus() { this.ownerDocument.activeElement = this; }
  get options() { return this.children.filter(child => child.tagName === "OPTION"); }
  get text() {
    if (this.children.length === 0) return this.textContent;
    return this.children.map((c) => (c.nodeType === 3 ? c.nodeValue : c.text)).join("");
  }
  appendChild(child) {
    this.insertBefore(child, null);
  }
  insertBefore(child, sibling) {
    child.parentNode?.removeChild(child);
    const idx = sibling === null ? this.children.length : this.children.indexOf(sibling);
    assert.notEqual(idx, -1);
    this.children.splice(idx, 0, child);
    child.parentNode = this;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    assert.notEqual(idx, -1);
    this.children.splice(idx, 1);
    child.parentNode = null;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    if (name === "disabled") this.disabled = true;
    if (name === "value") this.value = String(value);
  }
  removeAttribute(name) {
    this.attributes.delete(name);
    if (name === "disabled") this.disabled = false;
  }
  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }
  hasAttribute(name) {
    return this.attributes.has(name);
  }
  *descendants() {
    for (const child of this.children) {
      if (child instanceof DomElement) {
        yield child;
        yield* child.descendants();
      }
    }
  }
}

export function mount(element) {
  const prevDoc = globalThis.document;
  const prevHtmlEl = globalThis.HTMLElement;
  const prevIframe = window.HTMLIFrameElement;
  window.HTMLIFrameElement = class {};
  globalThis.HTMLElement = DomElement;
  const doc = new EventTarget();
  doc.activeElement = null;
  doc.createElement = (tag) => new DomElement(doc, tag);
  doc.createElementNS = (_ns, tag) => new DomElement(doc, tag);
  doc.createTextNode = (nodeValue) => ({ nodeType: 3, nodeValue, parentNode: null });
  globalThis.document = doc;
  const container = doc.createElement("div");
  const root = createRoot(container);
  const render = (next) => flushSync(() => root.render(next));
  render(element);
  return {
    container,
    render,
    all: (pred) => [...container.descendants()].filter(pred),
    find: (pred) => [...container.descendants()].find(pred),
    byTestId: (id) => [...container.descendants()].find((n) => n.getAttribute("data-testid") === id),
    button: (label) => {
      const node =
        [...container.descendants()].find((n) => n.tagName === "BUTTON" && (n.getAttribute("aria-label") ?? n.text.trim()) === label) ??
        [...container.descendants()].find((n) => n.tagName === "BUTTON" && n.text.includes(label));
      assert.ok(node, "Expected button: " + label);
      return node;
    },
    unmount() {
      flushSync(() => root.unmount());
      globalThis.document = prevDoc;
      globalThis.HTMLElement = prevHtmlEl;
      window.HTMLIFrameElement = prevIframe;
    },
  };
}

export const flush = () => new Promise((r) => setTimeout(r, 15));
