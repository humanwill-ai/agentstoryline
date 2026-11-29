"""Verify paged Artex relationship navigation with synthetic source records."""
from pathlib import Path
import subprocess
import unittest


MODULE = Path(__file__).resolve().parents[1] / 'web' / 'paged_relationships.js'


class PagedRelationshipTests(unittest.TestCase):
    def test_arrows_use_display_anchors_and_evidence_links_preserve_native_ids(self):
        script = r"""
const assert = require('node:assert/strict');
class Element {
  constructor(text, className) {
    this.textContent = text;
    this.className = className;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.classes = new Set();
    this.classList = {add: value => this.classes.add(value), remove: value => this.classes.delete(value)};
  }
  append(...children) {
    this.children.push(...children);
    for (const child of children) child.parentElement = this;
  }
  before(value) { this.parentElement.append(value); }
  replaceChildren() { this.children = []; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getBoundingClientRect() { return this.rect || {left: 0, top: 0, width: 100, height: 100}; }
}
global.document = {createElementNS: () => new Element(), createTextNode: text => new Element(text)};
global.window = {};
require(process.argv[1]);
const root = new Element(), storyline = new Element(), inspector = new Element();
const timeline = new Element(), track = new Element(), source = new Element(), target = new Element();
track.rect = {left: 20, top: 0, width: 80, height: 100};
source.rect = {left: 0, top: 15, width: 30, height: 10};
target.rect = {left: 0, top: 45, width: 30, height: 10};
track.append(source, target);
timeline.append(track);
root.append(storyline);
root.querySelector = () => storyline;
const visited = [];
const controller = window.mountPagedRelationships({
  root,
  summary: {
    artex_relationship_count: 2,
    artex_relationships: [{
      id: 'rel', kind: 'evidence_binding', label: 'evidence: proof',
      source_event_id: 'native-source', target_event_id: 'native-target',
      evidence_event_ids: ['relationship-row', 'display-source'],
      display_source_event_id: 'display-source', display_target_event_id: 'display-target',
      display_anchor_basis: {source: 'unique source record'},
    }],
    artex_edges: [{
      relationship_id: 'rel', source_event_id: 'display-source', target_event_id: 'display-target',
      source_ms: 25, target_ms: 75,
    }],
  },
  node: (_tag, text, className) => new Element(text, className),
  button: (text, onclick, className) => Object.assign(new Element(text, className), {onclick}),
  section: (label, value) => Object.assign(new Element(label), {value}),
  open(title) {
    inspector.replaceChildren();
    inspector.title = title;
    return inspector;
  },
  selectEvent: id => visited.push(id),
  clearSelection() {},
});
const [header, list] = root.children[1].children;
assert.equal(header.children[0].textContent, 'Artex recorded relationships · 2');
assert.equal(header.children[1].textContent, 'Showing 1 of 2');
const geometry = {
  timeline, fraction: time => time / 100,
  clips: [
    {element: source, activity: {id: 'source-activity', event_ids: ['display-source']}},
    {element: target, activity: {id: 'target-activity', event_ids: ['display-target']}},
  ],
};
controller.onLayout(geometry);
const overlay = timeline.children[1];
assert.match(overlay.children[0].attributes.d, /^M 40 20 .+ 80 50$/);
list.children[0].onclick();
assert.equal(inspector.title, 'Recorded evidence binding');
assert.equal(inspector.children.find(child => child.textContent === 'Display anchors').value.source_event_id, 'display-source');
assert.ok(source.classes.has('f-correlation-selected'));
for (const child of inspector.children.filter(element => element.className === 'f-reference')) child.onclick();
assert.deepEqual(visited, ['native-source', 'native-target', 'relationship-row', 'display-source', 'display-target']);
const backlinkContainer = new Element();
controller.appendEventLinks(backlinkContainer, 'native-target');
assert.equal(backlinkContainer.children.length, 1);
const evidenceToggle = header.children.at(-1).children[0];
evidenceToggle.checked = false;
evidenceToggle.onchange();
assert.equal(overlay.children.length, 0);
assert.ok(!source.classes.has('f-correlation-selected'));
evidenceToggle.checked = true;
evidenceToggle.onchange();
controller.onLayout({...geometry, clips: geometry.clips.slice(0, 1)});
assert.equal(overlay.children.length, 0);
"""
        result = subprocess.run(['node', '-e', script, str(MODULE)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
