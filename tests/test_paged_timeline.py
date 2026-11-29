"""Exercise recorded playback and cross-page marker navigation with synthetic evidence."""
from pathlib import Path
import subprocess
import unittest


WEB = Path(__file__).resolve().parents[1] / 'web'
SCRIPT = WEB / 'paged_timeline.js'
PACING = WEB / 'paged_playback.js'
DOM = """
const assert = require('node:assert/strict');
let elementCreations = 0, classUpdates = 0;
class Element {
  constructor() {
    elementCreations++;
    this.children = [];
    this.listeners = new Map();
    this.style = {setProperty: (key, value) => { this.style[key] = value; }};
    this.dataset = {};
    this.attributes = {};
    this.classList = {
      add: name => this.className += ' ' + name,
      contains: name => this.className.split(' ').includes(name),
      toggle: (name, present) => {
        classUpdates++;
        const classes = this.className.split(' ').filter(value => value !== name);
        if (present) classes.push(name);
        this.className = classes.join(' ');
      },
    };
  }
  append(...items) {
    for (const item of items) {
      item.parentNode = this;
      this.children.push(item);
    }
  }
  insertBefore(item, next) {
    this.children.splice(this.children.indexOf(next), 0, item);
  }
  after(item) { this.afterElement = item; }
  remove() {}
  focus() {}
  setPointerCapture(id) { this.capturedPointer = id; }
  hasPointerCapture(id) { return this.capturedPointer === id; }
  releasePointerCapture() { this.capturedPointer = null; }
  replaceChildren(...items) {
    this.children = [];
    this.append(...items);
  }
  get firstElementChild() { return this.children[0]; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(name, callback) { this.listeners.set(name, callback); }
  removeEventListener(name) { this.listeners.delete(name); }
  querySelectorAll() {
    return this.children.flatMap(child => [
      ...(child.dataset.eventId ? [child] : []), ...child.querySelectorAll(),
    ]);
  }
}
const controls = new Map();
global.document = {
  createElement: () => new Element(),
  getElementById(id) {
    if (!controls.has(id)) controls.set(id, new Element());
    return controls.get(id);
  },
};
const control = id => document.getElementById(id);
const descendants = element => element.children.flatMap(child => [child, ...descendants(child)]);
let animation, sequence = 0;
global.requestAnimationFrame = callback => { animation = callback; return ++sequence; };
global.cancelAnimationFrame = () => { animation = null; };
const frame = async now => {
  const callback = animation;
  assert.ok(callback, 'expected a pending playback frame');
  animation = null;
  await callback(now);
};
const packageFor = (page, entries, target) => ({
  paging: {
    page, total_pages: 2, target_event_id: target,
    event_elapsed_ms: Object.fromEntries(entries),
    start_ms: entries[0][1],
  },
  payload: {bundle: {events: entries.map(([id]) => ({id}))}},
});
const first = packageFor(1, [['start', 0], ['finding1', 1000]]);
const second = packageFor(2, [['finding2', 2000], ['end', 4000]]);
const overview = {
  duration_ms: 4000,
  page_ranges: [{page: 1, start_ms: 0}, {page: 2, start_ms: 2000}],
  findings: [
    {id: 'finding1', elapsed_ms: 1000, title: 'Finding #1'},
    {id: 'finding2', elapsed_ms: 2000, title: 'Finding #2'},
  ],
  intent_sessions: [{id: 'intent1', lane_id: 'worker1', lane_label: 'Worker 1', label: 'Intent session 1'}],
  milestones: [
    {event_id: 'end', provenance: 'suggested', method: 'offline-development-worker', local_rules: true,
      title: 'Evidence review', elapsed_ms: 4000},
  ],
};
first.payload.storyline = {
  activities: [{id: 'activity1', event_ids: ['finding1'], label: 'Finding activity',
    category: 'observation', timing: 'instant', lane_id: 'source1', start_ms: 1000}],
};
first.payload.flow = {logical_storyline: {
  lanes: [{id: 'worker1', label: 'Worker 1', kind: 'worker', accent: '#abcdef', worker_sessions: {intent1: ['activity1']}}],
  activity_lanes: {activity1: 'worker1'},
}};
const loaded = [], highlighted = [], opened = [], seeks = [], positions = [];
const host = new Element();
const timeline = window.mountPagedTimeline({
  host, overview, initialPage: first,
  async loadPage(number) {
    loaded.push(number);
    return number === 1 ? first : second;
  },
  async showEvent(id) {
    opened.push(id);
    return {...second, paging: {...second.paging, target_event_id: id}};
  },
  async seek(time) {
    seeks.push(time);
    return {...second, paging: {...second.paging, target_event_id: 'finding2'}};
  },
  highlightEvent(id) { highlighted.push(id); },
  onPosition({elapsedMs, beforeStart, visitedUntimed}) {
    positions.push([elapsedMs, beforeStart, [...visitedUntimed]]);
  },
});
"""


class PagedTimelineTests(unittest.TestCase):
    def evaluate(self, assertions):
        flow = (WEB / 'flow.js').read_text()
        display_clock = flow[flow.index('function storylineDisplayClock('):flow.index('function storyAxisFromFlow(')]
        script = "global.window = {};\n" + display_clock + PACING.read_text() + '\n' + SCRIPT.read_text() + DOM + '\n(async () => {' + assertions + '})().catch(error => {'
        script += 'console.error(error); process.exitCode = 1;});'
        result = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_activity_clock_preserves_evidence_coordinates_on_scrub_and_axis_switch(self):
        self.evaluate("""
timeline.dispose();
const start = 23 * 3600000;
const end = start + 61000;
const duration = end + 7200000;
const recorded = packageFor(1, [['setup', 0], ['action', start], ['finding', start + 12000], ['export', duration]]);
const activityOverview = {
  duration_ms: duration, findings: [{id: 'finding', title: 'Recorded finding', elapsed_ms: start + 12000}],
  activity_window: {start_ms: start, end_ms: end},
  story_axis: {display_duration_ms: 71000, segments: [
    {kind:'idle_break', recorded_start_ms:0, recorded_end_ms:start, display_start_ms:0, display_end_ms:5000},
    {kind:'active', recorded_start_ms:start, recorded_end_ms:end, display_start_ms:5000, display_end_ms:66000},
    {kind:'idle_break', recorded_start_ms:end, recorded_end_ms:duration, display_start_ms:66000, display_end_ms:71000},
  ]},
};
const heading = new Element();
host.closest = () => ({querySelector: () => heading, classList: {toggle() {}}});
const view = window.mountPagedTimeline({host, overview:activityOverview, initialPage:recorded,
  displayClock:storylineDisplayClock, async seek(time) { seeks.push(time); return recorded; }});
assert.equal(control('clock').textContent, 'Before activity · 00:01:01 observed');
const ticks = () => descendants(host).filter(el => el.className === 'f-story-tick').map(el => el.textContent);
assert.ok(ticks().includes('00:00:00') && ticks().includes('00:01:01'));
const marker = () => descendants(host).find(el => el.dataset.eventId === 'finding');
assert.match(marker().title, /Activity elapsed 00:00:12/);
const scrub = control('scrub');
scrub.value = String(start + 12000);
scrub.listeners.get('input')();
assert.equal(control('clock').textContent, 'Activity elapsed 00:00:12 / 00:01:01');
await scrub.listeners.get('change')();
assert.equal(seeks.at(-1), start + 12000);
const mode = name => descendants(heading).find(el => el.id === 'story-axis-' + name).listeners.get('click')();
mode('recorded');
assert.equal(control('clock').textContent, 'Evidence elapsed 23:00:12 / 25:01:01');
assert.match(marker().title, /Evidence elapsed 23:00:12/);
mode('condensed');
scrub.value = String(duration);
scrub.listeners.get('input')();
assert.equal(control('clock').textContent, 'After activity · 00:01:01 observed');
view.dispose();
""")

    def test_playback_crosses_boundary_in_recorded_order(self):
        self.evaluate("""
await control('play').listeners.get('click')();
await frame(10);
assert.deepEqual(highlighted, ['start']);
await frame(1010);
assert.deepEqual(highlighted, ['start', 'finding1']);
assert.deepEqual(loaded, []);
await frame(1610);
assert.deepEqual(loaded, []);
await frame(2010);
assert.deepEqual(loaded, [2]);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2']);
await frame(9000);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2']);
await frame(11000);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2', 'end']);
assert.equal(control('status').textContent, 'End of recorded flow');
assert.equal(animation, null);
timeline.dispose();
""")

    def test_finding_marker_opens_cross_page_evidence_and_suggestions_use_explained_mode(self):
        self.evaluate("""
const markers = host.querySelectorAll();
const finding = markers.find(marker => marker.dataset.eventId === 'finding2');
assert.equal(finding.style.left, '50%');
assert.equal(finding.className, 'f-paged-finding');
assert.match(finding.title, /Finding #2/);
await finding.onclick();
assert.deepEqual(opened, ['finding2']);
assert.equal(finding.attributes['aria-pressed'], 'true');
assert.match(control('review-clock').textContent, /Page 2/);
assert.match(control('clock').textContent, /00:00:02/);
const suggestion = markers.find(marker => marker.dataset.eventId === 'end');
assert.match(suggestion.title, /Local rules/);
assert.equal(suggestion.parentNode.hidden, undefined);
const suggestionRow = suggestion.parentNode.parentNode;
assert.equal(suggestionRow.hidden, true);
timeline.setTextMode('explained');
assert.equal(suggestionRow.hidden, false);
timeline.setTextMode('original');
assert.equal(suggestionRow.hidden, true);
control('scrub').value = '2500';
await control('scrub').listeners.get('change')();
assert.deepEqual(seeks, [2500]);
timeline.dispose();
""")

    def test_playhead_drag_previews_zoomed_time_and_seeks_once_before_resuming(self):
        self.evaluate("""
const storyline = control('lanes').children[0];
const ruler = storyline.children[0].children[2];
const handle = ruler.children[0];
const cursor = storyline.children.at(-1).children[0];
const pointer = (type, target, clientX, pointerId = 1) => host.listeners.get(type)({
  type, target, clientX, pointerId, button: 0, preventDefault() {},
});
ruler.getBoundingClientRect = () => ({left: -700, width: 1600});
control('story-zoom-in').listeners.get('click')();
await control('play').listeners.get('click')();
await frame(0);
await frame(1000);
pointer('pointerdown', cursor, -300);
assert.ok(host.hasPointerCapture(1));
assert.equal(animation, null);
pointer('pointermove', host, 100);
pointer('pointermove', host, 850, 2);
assert.equal(handle.style.left, '50%');
assert.equal(cursor.style.left, '50%');
assert.equal(handle.attributes['aria-valuenow'], '2000');
assert.equal(handle.attributes['aria-valuetext'], '00:00:02');
assert.match(control('clock').textContent, /00:00:02/);
assert.deepEqual(positions.at(-1), [1000, false, []]);
assert.deepEqual(seeks, []);
await pointer('pointerup', host, 300);
assert.deepEqual(seeks, [2500]);
assert.equal(host.hasPointerCapture(1), false);
assert.deepEqual(positions.at(-1), [2500, false, []]);
assert.match(control('play').textContent, /Pause/);
await frame(2000);
assert.equal(handle.style.left, '62.5%');
timeline.dispose();
""")

    def test_playhead_ruler_cancellation_and_keyboard_use_recorded_time(self):
        self.evaluate("""
timeline.dispose();
overview.story_axis = {display_duration_ms: 2800, segments: [
  {kind: 'active', recorded_start_ms: 0, recorded_end_ms: 1000, display_start_ms: 0, display_end_ms: 1000},
  {kind: 'idle_break', recorded_start_ms: 1000, recorded_end_ms: 3000, display_start_ms: 1000, display_end_ms: 1800},
  {kind: 'active', recorded_start_ms: 3000, recorded_end_ms: 4000, display_start_ms: 1800, display_end_ms: 2800},
]};
const view = window.mountPagedTimeline({host, overview, initialPage: first, async seek(value) {
  seeks.push(value);
  return second;
}});
const ruler = control('lanes').children[0].children[0].children[2];
const handle = ruler.children[0];
ruler.getBoundingClientRect = () => ({left: 0, width: 280});
const pointer = (type, target, clientX) => host.listeners.get(type)({
  type, target, clientX, pointerId: 1, button: 0, preventDefault() {},
});
pointer('pointerdown', ruler, 100);
pointer('pointermove', host, 140);
assert.deepEqual(seeks, []);
await pointer('pointercancel', host, 280);
await pointer('lostpointercapture', host, 0);
assert.deepEqual(seeks, [2000]);
assert.equal(host.hasPointerCapture(1), false);
const key = (key, shiftKey = false) => handle.listeners.get('keydown')({
  key, shiftKey, preventDefault() {}, stopPropagation() {},
});
await key('ArrowRight');
await key('ArrowDown');
await key('ArrowUp', true);
await key('Home');
await key('End');
assert.deepEqual(seeks, [2000, 3000, 2000, 4000, 0, 4000]);
assert.equal(animation, null);
view.dispose();
""")

    def test_follow_tracks_playhead_and_respects_manual_horizontal_navigation(self):
        self.evaluate("""
const storyline = control('lanes').children[0];
const ruler = storyline.children[0].children[2];
const follow = control('story-follow');
const scroll = host.listeners.get('scroll');
const wheel = host.listeners.get('wheel');
const pointer = (type, target, clientX) => host.listeners.get(type)({
  type, target, clientX, pointerId: 1, button: 0, preventDefault() {},
});
const following = () => follow.attributes['aria-pressed'];
host.scrollLeft = 0;
host.clientWidth = 800;
host.getBoundingClientRect = () => ({left: 10, width: 800});
ruler.getBoundingClientRect = () => ({
  left: 10 - host.scrollLeft, width: storyline.style.width === '200%' ? 1600 : 800,
});
control('story-zoom-in').listeners.get('click')();
assert.equal(host.scrollLeft, 400);
scroll();
assert.equal(following(), 'true');
host.scrollLeft = 700;
scroll();
assert.equal(following(), 'false');
pointer('pointerdown', ruler, 410);
await pointer('pointerup', host, 510);
assert.deepEqual(seeks, [3000]);
assert.equal(host.scrollLeft, 700);
follow.listeners.get('click')();
assert.equal(host.scrollLeft, 840);
scroll();
host.scrollTop = 15;
scroll();
assert.equal(following(), 'true');
wheel({deltaX: 1});
assert.equal(following(), 'false');
await control('play').listeners.get('click')();
assert.equal(following(), 'true');
host.listeners.get('keydown')({key: 'ArrowRight'});
assert.equal(following(), 'false');
timeline.dispose();
""")

    def test_whole_run_worker_intents_remain_expanded_after_page_changes(self):
        self.evaluate("""
const activities = control('lanes').children[0].children.find(element => element.className === 'f-paged-activities');
const worker = () => activities.children.find(row => row.dataset.laneId === 'worker1');
const toggle = () => worker().children[0].children[1];
assert.equal(worker().dataset.laneKind, 'worker');
assert.equal(toggle().textContent, 'Expand sessions');
toggle().onclick();
assert.equal(toggle().attributes['aria-expanded'], 'true');
assert.equal(activities.children[1].dataset.laneKind, 'session');
assert.equal(activities.children[1].children[0].children[0].textContent, 'Intent session 1');
timeline.showPage(second);
assert.equal(toggle().attributes['aria-expanded'], 'true');
timeline.dispose();
""")

    def test_browsing_keeps_playhead_and_rewind_hides_reached_milestones(self):
        self.evaluate("""
assert.deepEqual(positions, [[0, true, []]]);
timeline.showPage(second);
assert.deepEqual(positions, [[0, true, []]]);
assert.match(control('review-clock').textContent, /Page 2/);
await control('play').listeners.get('click')();
await frame(100);
await frame(1100);
assert.deepEqual(positions.at(-1), [1000, false, []]);
timeline.showPage(second);
assert.deepEqual(positions.at(-1), [1000, false, []]);
await control('restart').listeners.get('click')();
assert.deepEqual(positions.at(-1), [0, true, []]);
timeline.dispose();
""")

    def test_skip_idle_advances_to_next_recorded_event_and_resumes(self):
        self.evaluate("""
first.paging.event_elapsed_ms.finding1 = 1000;
second.paging.event_elapsed_ms.finding2 = 80000;
second.paging.event_elapsed_ms.end = 82000;
overview.duration_ms = 82000;
overview.page_ranges[1].start_ms = 80000;
timeline.dispose();
const view = window.mountPagedTimeline({
  host, overview, initialPage: first,
  async loadPage(number) {
    loaded.push(number);
    return second;
  },
  highlightEvent(id) { highlighted.push(id); },
});
await control('play').listeners.get('click')();
await frame(10);
await frame(1010);
const skip = control('next').afterElement;
assert.equal(skip.hidden, false);
await skip.listeners.get('click')();
assert.deepEqual(loaded, [2]);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2']);
assert.match(control('clock').textContent, /00:01:20/);
assert.match(control('play').textContent, /Pause/);
await frame(2000);
await frame(4000);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2', 'end']);
view.dispose();
""")

    def test_failed_boundary_load_can_resume_at_same_recorded_time(self):
        self.evaluate("""
timeline.dispose();
const view = window.mountPagedTimeline({
  host, overview, initialPage: first,
  async loadPage(number) {
    loaded.push(number);
    if (loaded.length === 1) throw new Error('Temporary page load failure');
    return second;
  },
  highlightEvent(id) { highlighted.push(id); },
});
await control('play').listeners.get('click')();
await frame(10);
await frame(2510);
assert.deepEqual(highlighted, ['start', 'finding1']);
assert.match(control('status').textContent, /Temporary page load failure.*retry/);
await control('play').listeners.get('click')();
await frame(3000);
assert.deepEqual(loaded, [2, 2]);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2']);
view.dispose();
""")

    def test_activity_retains_shared_presentation_and_absolute_recorded_position(self):
        self.evaluate("""
const clip = host.querySelectorAll().find(marker => marker.dataset.id === 'activity1');
assert.ok(clip.classList.contains('f-story-clip'));
assert.ok(clip.classList.contains('f-story-point'));
assert.equal(clip.children[0].className, 'f-point-caption');
assert.equal(clip.children[0].textContent, 'Finding activity');
assert.equal(clip.parentNode.dataset.tiers, '1');
assert.ok(clip.classList.contains('f-future'));
assert.equal(clip.style.left, '25%');
const row = clip.parentNode.parentNode;
assert.equal(row.dataset.laneKind, 'worker');
assert.equal(row.style['--lane-accent'], '#abcdef');
await control('play').listeners.get('click')();
await frame(10);
await frame(1010);
assert.ok(!clip.classList.contains('f-future'));
assert.equal(clip.attributes['aria-pressed'], 'true');
timeline.dispose();
""")

    def test_smart_pace_compresses_wait_and_reports_page_cursor(self):
        self.evaluate("""
timeline.dispose();
const checkpoints = [];
overview.duration_ms = 100000;
overview.page_ranges[1].start_ms = 99000;
second.paging.event_elapsed_ms.finding2 = 99000;
second.paging.event_elapsed_ms.end = 100000;
control('pacing').value = 'smart';
const view = window.mountPagedTimeline({
  host, overview, initialPage: first,
  async loadPage(number) {
    loaded.push(number);
    return second;
  },
  highlightEvent(id) { highlighted.push(id); },
  onPosition(position) { checkpoints.push(position); },
});
await control('play').listeners.get('click')();
await frame(10);
await frame(1010);
await frame(3510);
assert.deepEqual(loaded, [2]);
assert.deepEqual(highlighted, ['start', 'finding1', 'finding2']);
const checkpoint = checkpoints.at(-1);
assert.equal(checkpoint.elapsedMs, 99000);
assert.equal(checkpoint.page, 2);
assert.equal(checkpoint.eventIndex, 1);
assert.equal(checkpoint.playing, true);
view.dispose();
""")

    def test_smart_pace_spaces_visible_messages_at_one_timestamp_across_pages(self):
        self.evaluate("""
timeline.dispose();
const time = 23 * 60 * 60 * 1000;
const opening = packageFor(1, [['first', time], ['bookkeeping', time], ['second', time]]);
const continuation = packageFor(2, [['crossed', time], ['last', time]]);
const overview = {duration_ms: time, page_ranges: [{page: 1, start_ms: time}, {page: 2, start_ms: time}]};
control('pacing').value = 'smart';
control('speed').value = '4';
const view = window.mountPagedTimeline({
  host, overview, initialPage: opening,
  async loadPage(number) {
    loaded.push(number);
    return continuation;
  },
  isConversationEvent: id => id !== 'bookkeeping',
  highlightEvent(id) { highlighted.push(id); },
});
await control('play').listeners.get('click')();
await frame(0);
await frame(625);
assert.deepEqual(highlighted, ['first']);
assert.deepEqual(loaded, []);
await frame(1374);
assert.deepEqual(highlighted, ['first']);
await frame(1375);
assert.deepEqual(highlighted, ['first', 'bookkeeping', 'second']);
assert.deepEqual(loaded, []);
await frame(2125);
assert.deepEqual(loaded, [2]);
assert.deepEqual(highlighted, ['first', 'bookkeeping', 'second', 'crossed']);
assert.match(control('clock').textContent, /23:00:00/);
await control('next').listeners.get('click')();
assert.deepEqual(highlighted, ['first', 'bookkeeping', 'second', 'crossed', 'last']);
view.dispose();
""")

    def test_logical_groups_replace_covered_clips_and_preserve_contacts(self):
        self.evaluate("""
timeline.dispose();
const logical = first.payload.flow.logical_storyline;
logical.activity_groups = [{
  id: 'presentation:activity1', entity_id: 'worker1', source_activity_ids: ['activity1'],
  event_ids: ['finding1'], label: 'Grouped activity', start_ms: 1000, timing: 'instant',
}];
logical.activity_entities = {activity1: {target_entity_id: 'target', target_ms: 1200}};
overview.logical_lanes = [
  {id: 'worker1', label: 'Worker 1', kind: 'worker'},
  {id: 'target', label: 'Target', kind: 'target'},
];
const view = window.mountPagedTimeline({host, overview, initialPage: first});
const clips = host.querySelectorAll().filter(marker => marker.classList.contains('f-story-clip'));
assert.deepEqual(clips.map(clip => clip.dataset.id), ['presentation:activity1', 'activity1']);
assert.equal(clips[0].children[0].textContent, 'Grouped activity');
assert.equal(clips[1].dataset.contact, 'true');
assert.equal(clips[1].style.left, '30%');
assert.equal(clips[1].parentNode.parentNode.dataset.laneKind, 'target');
view.dispose();
""")

    def test_loaded_storyline_pages_preserve_evidence_and_expanded_sessions(self):
        self.evaluate("""
timeline.dispose();
second.payload.storyline = {activities: [{
  id: 'activity2', event_ids: ['finding2'], label: 'Later activity',
  category: 'observation', timing: 'instant', lane_id: 'source1', start_ms: 2000,
}]};
second.payload.flow = {logical_storyline: {
  lanes: [{id: 'worker1', worker_sessions: {intent1: ['activity2']}}],
  activity_lanes: {activity2: 'worker1'},
}};
const layouts = [], inspected = [];
positions.length = 0;
const view = window.mountPagedTimeline({
  host, overview, initialPage: first,
  onRelationshipLayout({clips}) {
    layouts.push(clips.map(({activity}) => [activity.id, ...activity.event_ids]));
  },
  onPosition({elapsedMs, page}) { positions.push([elapsedMs, page]); },
  async showEvent(id) {
    inspected.push(id);
    return {...first, paging: {...first.paging, target_event_id: id}};
  },
});
const graph = control('lanes').children[0].children.find(row => row.className === 'f-paged-activities');
const worker = () => graph.children.find(row => row.dataset.laneId === 'worker1');
worker().children[0].children[1].onclick();
const sessionClips = () => graph.children.find(row => row.dataset.laneKind === 'session').children[1].children;
view.addStoryPage(second);
assert.deepEqual(sessionClips().map(clip => [clip.dataset.eventId, clip.style.left]), [
  ['finding1', '25%'], ['finding2', '50%'],
]);
assert.deepEqual(layouts.at(-1), [['activity1', 'finding1'], ['activity2', 'finding2']]);
assert.deepEqual(positions, [[0, 1]]);
assert.match(control('review-clock').textContent, /Page 1/);
const rendered = sessionClips()[0];
view.showPage(second);
view.addStoryPage({...second});
assert.equal(sessionClips()[0], rendered);
assert.match(control('review-clock').textContent, /Page 2/);
await rendered.onclick();
assert.deepEqual(inspected, ['finding1']);
assert.deepEqual(positions.at(-1), [1000, 1]);
assert.equal(sessionClips().length, 2);
view.dispose();
""")

    def test_page_coverage_loads_a_sparse_page_without_moving_the_playhead(self):
        self.evaluate(r"""
timeline.dispose();
const third = packageFor(3, [['last', 6000]]);
for (const page of [first, second, third]) {
  Object.assign(page.paging, {page_size: 2, total_events: 5, total_pages: 3});
}
third.payload.storyline = {activities: [{
  id: 'activity3', event_ids: ['last'], label: 'Final activity',
  category: 'observation', timing: 'instant', lane_id: 'source1', start_ms: 6000,
}]};
const coverageOverview = {...overview, duration_ms: 6000, page_ranges: [
  ...overview.page_ranges, {page: 3, start_ms: 6000},
]};
const requests = [], playbackRequests = [], reported = [];
let resolvePage;
const view = window.mountPagedTimeline({
  host, overview: coverageOverview, initialPage: first,
  loadStoryPage(page) {
    requests.push(page);
    return new Promise(resolve => { resolvePage = resolve; });
  },
  loadPage(page) { playbackRequests.push(page); },
  onPosition({elapsedMs, page}) { reported.push([elapsedMs, page]); },
});
const storyline = control('lanes').children[0];
const coverage = storyline.children.find(row => row.classList.contains('f-page-coverage'));
assert.ok(coverage, 'expected a page coverage row');
assert.equal(storyline.children.indexOf(coverage), 1);
const buttons = () => descendants(coverage).filter(element => element.dataset.coveragePage);
const states = () => buttons().map(button => [Number(button.dataset.coveragePage), button.dataset.state]);
const summary = () => [coverage, ...descendants(coverage)].map(element => element.textContent || '').join(' ');
assert.deepEqual(states(), [[1, 'loaded'], [2, 'unloaded'], [3, 'unloaded']]);
assert.match(summary(), /2\s*(?:\/|of)\s*5/);
assert.match(summary(), /1\s*(?:\/|of)\s*3/);
const request = buttons()[2].onclick();
assert.deepEqual(states(), [[1, 'loaded'], [2, 'unloaded'], [3, 'loading']]);
resolvePage(third);
await request;
assert.deepEqual(requests, [3]);
assert.deepEqual(playbackRequests, []);
assert.deepEqual(states(), [[1, 'loaded'], [2, 'unloaded'], [3, 'loaded']]);
assert.match(summary(), /3\s*(?:\/|of)\s*5/);
assert.match(summary(), /2\s*(?:\/|of)\s*3/);
assert.ok(descendants(storyline).some(element => element.dataset.id === 'activity3'));
assert.deepEqual(reported, [[0, 1]]);
assert.match(control('review-clock').textContent, /Page 1/);
view.addStoryPage(second);
view.addStoryPage(second);
assert.deepEqual(states(), [[1, 'loaded'], [2, 'loaded'], [3, 'loaded']]);
assert.match(summary(), /5\s*(?:\/|of)\s*5/);
assert.match(summary(), /3\s*(?:\/|of)\s*3/);
assert.deepEqual(reported, [[0, 1]]);
view.dispose();
""")

    def test_storyline_reuses_cumulative_clips_when_loading_later_pages(self):
        self.evaluate("""
timeline.dispose();
function packet(page, entries, withActivities = true) {
  const result = packageFor(page, entries);
  Object.assign(result.paging, {total_pages: 3, page_size: 1000, total_events: 2001});
  const activities = withActivities ? entries.map(([id, start_ms]) => ({
    id, start_ms, event_ids: [id], label: id, category: 'observation', timing: 'instant',
  })) : [];
  result.payload.storyline = {activities};
  result.payload.flow = {logical_storyline: {
    lanes: [{id: 'worker', label: 'Worker', kind: 'worker'}],
    activity_lanes: Object.fromEntries(activities.map(({id}) => [id, 'worker'])),
  }};
  return result;
}
const wave = offset => Array.from({length: 1000}, (_, index) => ['clip-' + (offset + index), offset + index]);
const pages = [packet(1, wave(0)), packet(2, wave(1000)), packet(3, [['tail', 2000]], false)];
const layouts = [];
const view = window.mountPagedTimeline({
  host, overview: {duration_ms: 2000, page_ranges: [
    {page: 1, start_ms: 0, end_ms: 999}, {page: 2, start_ms: 1000, end_ms: 1999},
    {page: 3, start_ms: 2000, end_ms: 2000},
  ]},
  initialPage: pages[0],
  async loadStoryPage(page) { return pages[page - 1]; },
  onRelationshipLayout({clips}) { layouts.push(clips.length); },
});
const plot = () => host.querySelectorAll().filter(clip => clip.classList.contains('f-story-clip'));
const firstClip = plot()[0];
elementCreations = 0;
view.showPage(pages[1]);
assert.equal(plot().length, 2000);
assert.equal(plot()[0], firstClip);
assert.equal(layouts.at(-1), 2000);
assert.ok(elementCreations <= 2010, 'only new clips and captions should be created');
const priorLayoutCount = layouts.length;
classUpdates = elementCreations = 0;
view.showPage(pages[2]);
assert.equal(elementCreations, 0);
assert.equal(classUpdates, 0);
assert.equal(layouts.length, priorLayoutCount);
assert.equal(plot()[0], firstClip);
assert.equal(control('review-clock').textContent, 'Page 3 / 3');
const coverage = descendants(host).find(node => node.className === 'f-coverage-count');
assert.match(coverage.textContent, /3 of 3 pages loaded/);
view.dispose();
""")

    def test_page_coverage_retries_a_failed_load(self):
        self.evaluate("""
timeline.dispose();
Object.assign(first.paging, {page_size: 2, total_events: 4});
const requests = [];
const view = window.mountPagedTimeline({
  host, overview, initialPage: first,
  async loadStoryPage(page) {
    requests.push(page);
    if (requests.length === 1) throw new Error('Synthetic page load failed.');
    return second;
  },
});
const storyline = control('lanes').children[0];
const coverage = storyline.children.find(row => row.classList.contains('f-page-coverage'));
assert.ok(coverage, 'expected a page coverage row');
const button = () => descendants(coverage).find(element => Number(element.dataset.coveragePage) === 2);
await button().onclick();
assert.equal(button().dataset.state, 'error');
assert.equal(Boolean(button().disabled), false);
await button().onclick();
assert.equal(button().dataset.state, 'loaded');
assert.deepEqual(requests, [2, 2]);
assert.match(control('review-clock').textContent, /Page 1/);
view.dispose();
""")
