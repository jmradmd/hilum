import assert from 'node:assert/strict';
import { createElement } from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { Simulate } from 'react-dom/test-utils';

// Only the host nodes are synthetic. React owns reconciliation, hooks and events.
class Element extends EventTarget {
  nodeType = 1;
  children = [];
  attributes = new Map();
  style = {};
  textContent = '';

  constructor(document, tag) {
    super();
    this.ownerDocument = document;
    this.nodeName = this.tagName = tag.toUpperCase();
  }
  appendChild(child) { this.insertBefore(child, null); }
  insertBefore(child, sibling) {
    child.parentNode?.removeChild(child);
    const index = sibling === null ? this.children.length : this.children.indexOf(sibling);
    assert.notEqual(index, -1);
    this.children.splice(index, 0, child);
    child.parentNode = this;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    assert.notEqual(index, -1);
    this.children.splice(index, 1);
    child.parentNode = null;
  }
  setAttribute(name, value) { this.attributes.set(name, value); }
  removeAttribute(name) { this.attributes.delete(name); }
  *descendants() {
    for (const child of this.children) {
      yield child;
      if (child instanceof Element) yield* child.descendants();
    }
  }
}

export function mountReport(Report, props) {
  window.HTMLIFrameElement = class {};
  const document = new EventTarget();
  document.createElement = (tag) => new Element(document, tag);
  document.createTextNode = (nodeValue) => ({ nodeType: 3, nodeValue });
  const container = document.createElement('div');
  const root = createRoot(container);
  let action;
  const run = (work) => (action = work());
  const render = (updates) => {
    Object.assign(props, updates);
    flushSync(() => root.render(createElement(Report, { ...props, run })));
  };
  const button = (label) => {
    const node = [...container.descendants()].find((n) => n.tagName === 'BUTTON' && n.textContent === label);
    assert.ok(node, 'Expected report button: ' + label);
    return node;
  };
  render();
  const rendered = (node) =>
    node.nodeType === 3
      ? node.nodeValue
      : node.children.length
        ? node.children.map(rendered).join('')
        : node.textContent;
  return {
    render, button,
    paragraphs: () => [...container.descendants()].filter((n) => n.tagName === 'P').map(rendered),
    click(label) {
      const node = button(label);
      assert.equal(node.attributes.has('disabled'), false, 'Disabled report button: ' + label);
      action = undefined;
      flushSync(() => Simulate.click(node));
      return action;
    },
    unmount: () => root.unmount(),
  };
}
