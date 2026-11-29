"""Synthetic browser-controller checks for paged event navigation."""
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PagedViewerUiTests(unittest.TestCase):
    def test_scroll_indicator_direct_lookup_eviction_and_retry(self):
        viewer = (ROOT / 'web/paged_viewer.js').read_text()
        layout = (ROOT / 'web/paged_chat_layout.js').read_text()
        script = r"""
const assert = require('node:assert/strict');

class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tagName = tag;
    this.attributes = {};
    this.children = [];
    this.dataset = {};
    this.scrollTop = 0;
    this.classes = new Set();
    this.classList = {
      add: name => this.classes.add(name), remove: name => this.classes.delete(name),
      toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name),
    };
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text || ''; }
  setAttribute(key, value) { this.attributes[key] = value; }
  append(...children) {
    for (const child of children) this.insertBefore(child, null);
  }
  insertBefore(child, next) {
    if (child.tagName === 'fragment') {
      for (const element of child.children) this.insertBefore(element, next);
      return;
    }
    child.parentElement = this;
    const index = next ? this.children.indexOf(next) : this.children.length;
    this.children.splice(index, 0, child);
  }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  remove() {
    if (!this.parentElement) return;
    const siblings = this.parentElement.children;
    siblings.splice(siblings.indexOf(this), 1);
  }
  getBoundingClientRect() {
    if (this.dataset.page) {
      const parent = this.parentElement;
      const top = parent.children.indexOf(this) * 1000 - parent.scrollTop;
      return {top, bottom:top + 1000};
    }
    return {top:0, bottom:400};
  }
  get clientHeight() { return 400; }
  querySelector() { return this.children[0]; }
  querySelectorAll(selector) {
    const group = {'[data-view]':'view-switch', '[data-layout]':'layout-switch'}[selector];
    return this.children.find(child => child.tagName === group)?.children || [];
  }
}
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, new Element(id));
  return elements.get(id);
};
element('tf-flow').append(new Element('span'));
const views = new Element('view-switch');
for (const mode of ['chat', 'terminal']) {
  const toggle = new Element('button');
  toggle.dataset.view = mode;
  views.append(toggle);
}
element('tf-flow').append(views);
const layouts = new Element('layout-switch');
for (const mode of ['single', 'multi']) {
  const toggle = new Element('button');
  toggle.dataset.layout = mode;
  layouts.append(toggle);
}
element('tf-flow').append(layouts);
element('milestones').append(new Element('h2'));
global.document = {
  getElementById: element,
  createElement: tag => new Element(tag),
  createDocumentFragment: () => new Element('fragment'),
};
let reportPosition, scrub;
const shownPages = [];
global.window = {mountPagedTimeline({onPosition, showEvent, findSeekPage, loadSeekPage, onSeekPreview, seek}) {
  reportPosition = onPosition;
  scrub = {findSeekPage, loadSeekPage, onSeekPreview, seek};
  return {dispose(){}, showPage(pkg){ shownPages.push(pkg.paging.page); },
    async selectEvent(id) {
      const pkg = await showEvent(id);
      onPosition({page:pkg.paging.page,eventIndex:1,elapsedMs:6000,beforeStart:false,visitedUntimed:new Set([id])});
    }};
}};
global.requestAnimationFrame = callback => setImmediate(callback);
global.cancelAnimationFrame = id => clearImmediate(id);

const calls = [];
const summary = {duration_ms:6000, participants:{worker_count:2,session_count:3},
  page_ranges: [{page:1,start_ms:1,end_ms:1000}, {page:2,start_ms:1000,end_ms:2000},
    {page:3,start_ms:2001,end_ms:3000}, {page:4,start_ms:3001,end_ms:4000},
    {page:5,start_ms:4001,end_ms:4999}, {page:6,start_ms:null,end_ms:null}],
  participant_entities:[{id:'coordinator',display_name:'Coordinator',avatar_kind:'coordinator'}],
  findings:[{id:'event-5001',title:'Far finding',page:6,event_index:5001,elapsed_ms:null},
    {id:'event-1',title:'First finding',page:1,event_index:1,elapsed_ms:0},
    {id:'event-2',title:'Tied finding',page:1,event_index:2,elapsed_ms:0},
    {id:'event-5000',title:'Untimed finding',page:5,event_index:5000,elapsed_ms:null}]};
const makePackage = (page, target) => {
  const start = (page - 1) * 1000 + 1;
  const end = Math.min(start + 999, 5001);
  const events = Array.from({length:end - start + 1}, (_,i) => ({
    id:'event-' + (start + i), kind:'observation', data:{},
  }));
  const actor = {id:'coordinator',display_name:'Coordinator',avatar_kind:'coordinator'};
  const messages = events.slice(0, 2).map(event => ({
    id:'message-' + event.id, actor_id:actor.id, kind:'task.input', text:'Prompt for ' + event.id,
    event_ids:[event.id],
  }));
  return {payload:{bundle:{manifest:{run_id:'synthetic'},events},flow:{messages,actors:[actor]}},
    paging:{recording_id:'sample',page,total_events:5001,total_pages:6,
      start_index:start,end_index:end,summary,target_event_id:target,
      event_elapsed_ms:Object.fromEntries(events.map((event,i)=>{
        const n=start+i;
        return [event.id,n>=5000?null:n===1001?1000:n];
      }))}};
};
let failPage;
global.fetch = async (url, options) => {
  assert.equal(options.credentials, 'same-origin');
  const params = new URL(url, 'http://localhost').searchParams;
  assert.equal(params.get('recording_id'), 'sample');
  const target = params.get('event_id');
  const page = target ? 6 : Number(params.get('page'));
  calls.push(page);
  return {ok:page !== failPage,json:async () =>
    page === failPage ? {error:'Temporary page failure'} : makePackage(page,target)};
};

async function run() {
  const viewer = window.mountPagedViewer({initialPage:makePackage(1)});
  const [[indicator, previous, next, status], stream, conversation] = element('board').children.map(
    child => child.className === 'f-page-controls' ? child.children : child,
  );
  assert.equal(stream.children[0].children[1].children.length, 1000);
  assert.equal(element('run-time').textContent, 'Recorded duration · 00:00:06');
  assert.deepEqual(calls, []);
  assert.equal(stream.hidden, true);
  assert.equal(conversation.hidden, false);
  assert.equal(element('participants').children[0].children[0].dataset.avatar, 'coordinator');
  const [empty, transcript] = conversation.children[1].children;
  assert.equal(empty.hidden, false);
  const position = eventIndex => reportPosition({
    page:1,eventIndex,elapsedMs:0,beforeStart:eventIndex === 0,visitedUntimed:new Set(),
  });
  position(1);
  assert.equal(transcript.children[0].children.length, 1);
  const firstMessage = transcript.children[0].children[0];
  assert.equal(firstMessage.children[0].dataset.avatar, 'coordinator');
  assert.equal(firstMessage.children[1].children[1].textContent, 'Prompt for event-1');
  position(2);
  assert.equal(transcript.children[0].children.length, 2);
  layouts.children[1].onclick();
  assert.equal(conversation.hidden, true);
  const participantPanel = element('board').children[3];
  assert.equal(participantPanel.dataset.entity, 'coordinator');
  assert.equal(participantPanel.hidden, false);
  assert.equal(participantPanel.children[1].children[0].children.length, 2);
  layouts.children[0].onclick();
  assert.equal(conversation.hidden, false);
  assert.equal(transcript.children[0].children.length, 2);
  position(0);
  assert.equal(transcript.children[0].children.length, 0);
  views.children[1].onclick();
  assert.equal(element('tf-flow').classes.has('f-terminal'), true);
  assert.equal(conversation.hidden, false);
  views.children[2].onclick();
  assert.equal(conversation.hidden, true);
  assert.equal(stream.hidden, false);
  const [, firstFinding, tiedFinding, untimedFinding, farFinding] = element('milestone-list').children;
  assert.equal(farFinding.hidden, true);
  assert.equal(firstFinding.hidden, true);
  assert.equal(untimedFinding.hidden, true);
  reportPosition({page:1,eventIndex:0,elapsedMs:0,beforeStart:false,visitedUntimed:new Set()});
  assert.equal(firstFinding.hidden, true);
  position(1);
  assert.equal(firstFinding.hidden, false);
  assert.equal(tiedFinding.hidden, true);
  position(2);
  assert.equal(tiedFinding.hidden, false);
  assert.equal(farFinding.hidden, true);
  await farFinding.onclick();
  assert.equal(farFinding.hidden, false);
  assert.equal(untimedFinding.hidden, false);
  assert.deepEqual(calls, [6]);
  assert.equal(indicator.textContent, 'Page 6 of 6 · Events 5,001–5,001 of 5,001');
  assert.equal(next.disabled, true);
  await previous.onclick();
  reportPosition({page:5,eventIndex:1000,elapsedMs:6000,beforeStart:false,visitedUntimed:new Set(['event-5000'])});
  assert.equal(farFinding.hidden, true);
  assert.equal(untimedFinding.hidden, false);
  await previous.onclick();
  await previous.onclick();
  assert.deepEqual(calls, [6,5,4,3]);
  assert.equal(stream.children.length, 3);
  reportPosition({page:3,eventIndex:1,elapsedMs:0,beforeStart:false,visitedUntimed:new Set()});
  failPage = 2;
  await previous.onclick();
  assert.match(status.textContent, /Temporary page failure/);
  failPage = null;
  await status.children[0].onclick();
  assert.match(indicator.textContent, /Page 2 of 6/);
  assert.equal(stream.children.length, 3);
  await previous.onclick();
  assert.equal(calls.at(-1), 1);
  let index = stream.children.findIndex(child => child.dataset.page === 3);
  const shownBeforeAutomaticFetch = shownPages.length;
  stream.scrollTop = index * 1000 + 700;
  stream.dispatchEvent(new Event('scroll'));
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.at(-1), 4);
  assert.deepEqual(shownPages.slice(shownBeforeAutomaticFetch), [3]);
  assert.match(indicator.textContent, /Page 3 of 6/);
  assert.equal(stream.children.length, 3);
  index = stream.children.findIndex(child => child.dataset.page === 3);
  assert.equal(stream.scrollTop, index * 1000 + 700);
  position(0);
  assert.equal(farFinding.hidden, true);
  assert.equal(firstFinding.hidden, true);
  assert.equal(tiedFinding.hidden, true);
  assert.equal(untimedFinding.hidden, true);
  const initial = makePackage(1);
  assert.equal(scrub.findSeekPage(0, initial).package.paging.target_event_id, 'event-1');
  assert.equal(scrub.findSeekPage(1000, initial).package.paging.target_event_id, 'event-1000');
  assert.equal(scrub.findSeekPage(3000.9).page, 3);
  assert.equal(scrub.findSeekPage(6000).page, 5);
  viewer.dispose();
  const previewViewer = window.mountPagedViewer({initialPage:initial});
  const priorCalls = calls.length;
  const firstLoad = scrub.loadSeekPage(1001);
  const secondLoad = scrub.loadSeekPage(1002);
  const [early, later] = await Promise.all([firstLoad, secondLoad]);
  assert.deepEqual(calls.slice(priorCalls), [2]);
  assert.equal(early.paging.target_event_id, 'event-1001');
  assert.equal(later.paging.target_event_id, 'event-1002');
  assert.equal(scrub.findSeekPage(1001).package, null);
  scrub.onSeekPreview({page:2,eventIndex:1,package:early});
  assert.equal(scrub.findSeekPage(1001).package.paging.target_event_id, 'event-1001');
  scrub.onSeekPreview({page:2,eventIndex:2,package:later});
  await scrub.seek(1002, early);
  assert.deepEqual(calls.slice(priorCalls), [2]);
  previewViewer.dispose();
}
""" + layout + "\n" + viewer + "\nrun().catch(error => {console.error(error); process.exitCode = 1;});"
        result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
