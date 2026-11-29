"""Exercise held conversation previews using a synthetic paged timeline."""
import subprocess
import unittest

from tests.test_paged_timeline import DOM, PACING, SCRIPT


class PagedScrubPreviewTests(unittest.TestCase):
    def test_drag_coalesces_and_reuses_latest_destination(self):
        assertions = """
timeline.dispose();
const third = packageFor(3, [['thirdStart', 4000], ['thirdEnd', 5000]]);
overview.duration_ms = 5000;
const cached = new Map([[1, first]]);
const calls = [], previews = [], committed = [];
let timer, resolveLoad, rejectLoad;
global.setTimeout = callback => { timer = callback; return 1; };
global.clearTimeout = () => { timer = null; };
const fireTimer = async () => {
  const callback = timer;
  assert.ok(callback, 'expected a coalesced preview request');
  timer = null;
  callback();
  await Promise.resolve();
};
const flush = () => new Promise(resolve => setImmediate(resolve));
const withTarget = (pkg, time) => {
  const entries = Object.entries(pkg.paging.event_elapsed_ms);
  const selected = entries.find(([, stamp]) => stamp === time) ||
    entries.filter(([, stamp]) => stamp < time).at(-1) || entries[0];
  return {...pkg, paging: {...pkg.paging, target_event_id: selected[0]}};
};
const view = window.mountPagedTimeline({
  host, overview, initialPage: first,
  findSeekPage(time, fetched) {
    const page = time >= 4000 ? 3 : time >= 2000 ? 2 : 1;
    const pkg = cached.get(page) || (fetched?.paging.page === page ? fetched : null);
    return {page, package: pkg ? withTarget(pkg, time) : null};
  },
  loadSeekPage(time) {
    calls.push(time);
    return new Promise((resolve, reject) => { resolveLoad = resolve; rejectLoad = reject; });
  },
  onSeekPreview(cursor) {
    previews.push(cursor && [cursor.page, cursor.eventIndex]);
    if (cursor) cached.set(cursor.page, cursor.package);
  },
  seek(time, prepared) {
    committed.push([time, prepared?.paging.target_event_id]);
    return prepared;
  },
});
const ruler = control('lanes').children[0].children[0].children[2];
ruler.getBoundingClientRect = () => ({left: 0, width: 5000});
const pointer = (type, clientX) => host.listeners.get(type)({
  type, clientX, target: ruler, pointerId: 1, button: 0, preventDefault() {},
});
pointer('pointerdown', 100);
pointer('pointermove', 300);
pointer('pointermove', 1100);
await frame(0);
assert.deepEqual(previews, [[1, 2]]);
assert.equal(timer, null);
pointer('pointermove', 2200);
await frame(16);
pointer('pointermove', 3100);
await fireTimer();
assert.deepEqual(calls, [3100]);
pointer('pointermove', 4100);
await frame(32);
assert.equal(timer, null);
resolveLoad(second);
await flush();
await frame(48);
assert.deepEqual(previews, [[1, 2]]);
assert.match(control('status').textContent, /Loading conversation preview/);
await fireTimer();
assert.deepEqual(calls, [3100, 4100]);
pointer('pointermove', 5000);
await frame(64);
resolveLoad(third);
await flush();
await frame(80);
assert.deepEqual(previews.at(-1), [3, 2]);
assert.deepEqual(committed, []);
await pointer('pointerup', 4500);
assert.deepEqual(committed, [[4500, 'thirdStart']]);
assert.equal(previews.at(-1), null);

pointer('pointerdown', 2300);
await frame(96);
await fireTimer();
rejectLoad(new Error('synthetic failed preview'));
await flush();
await frame(112);
assert.match(control('status').textContent, /release to retry/);
pointer('pointermove', 2400);
await frame(128);
assert.equal(timer, null);
assert.deepEqual(calls, [3100, 4100, 2300]);
await pointer('pointerup', 2400);
assert.deepEqual(committed.at(-1), [2400, undefined]);
assert.match(control('status').textContent, /Recording page unavailable/);

pointer('pointerdown', 2300);
await frame(144);
await fireTimer();
const release = pointer('pointerup', 3900);
await Promise.resolve();
assert.deepEqual(committed.at(-1), [2400, undefined]);
resolveLoad(second);
await release;
assert.deepEqual(committed.at(-1), [3900, 'finding2']);
assert.deepEqual(calls, [3100, 4100, 2300, 2300]);
assert.equal(animation, null);
view.dispose();
"""
        script = ("global.window = {};\n" + PACING.read_text() + "\n" + SCRIPT.read_text() + DOM +
                  "\n(async () => {" + assertions +
                  "})().catch(error => {console.error(error); process.exitCode = 1;});")
        result = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
