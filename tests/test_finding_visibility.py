"""Synthetic checks for saved finding labels and storyline markers."""

import subprocess
import unittest
from pathlib import Path

from web.storyline import _finding_label, _label, build_storyline
from web.flow import build_flow


class FindingVisibilityTests(unittest.TestCase):
    def test_saved_finding_label_keeps_identity_and_omits_pending_label(self):
        data = {"source_table": "findings", "source_record": {
            "id": 2, "severity": "high", "status": "pending",
            "name": "Synthetic report visible without sign-in (GET /demo/report)",
        }}
        label = _finding_label(data)
        self.assertIn("Finding #2 · high", label)
        self.assertNotIn("pending", label)
        self.assertIn("GET /demo/report", label)
        self.assertEqual(_label({"kind": "observation", "data": data}, False, "artex"), label)
        self.assertIsNone(_finding_label({"source_table": "activity", "source_record": data["source_record"]}))
        self.assertEqual(_finding_label({"source_table": "findings", "source_record": {"id": 8}}),
                         "Finding #8 · severity unknown")

    def test_finding_comes_from_source_row_even_without_conventional_event_id(self):
        record = {"id": 7, "severity": "moderate", "name": "Synthetic report"}
        bundle = {"manifest": {"source": {"adapter": "artex"}}, "events": [
            {"id": "row-seven", "kind": "observation", "data": {"source_table": "findings", "source_record": record}}]}
        message, = build_flow(bundle, {}, build_storyline(bundle, {}))["messages"]
        tag, = message["semantic_tags"]
        self.assertEqual((tag["kind"], tag["event_ids"], tag["label"]),
                         ("finding", ["row-seven"], "Finding #7 · moderate: Synthetic report"))
        bundle["manifest"]["source"]["adapter"] = "otlp"
        message, = build_flow(bundle, {}, build_storyline(bundle, {}))["messages"]
        self.assertFalse(message["semantic_tags"])

    def test_storyline_marker_is_a_recorded_claim(self):
        source = (Path(__file__).resolve().parents[1] / "web" / "flow.js").read_text()
        helpers = "\n".join(line for line in source.splitlines() if line.startswith((
            "function storyMarkerEntries(", "function markerLabel(",
        )))
        script = helpers + """
const assert=require('node:assert/strict');
const name='Synthetic report visible without sign-in (GET /demo/report)';
const messages=[1,2].map(number=>({id:'message:artex.findings.'+number,
  activity_id:'activity:artex.findings.'+number,
  title:'Finding #'+number+' · high: '+name,
  event_ids:['artex.findings.'+number],semantic_tags:[{kind:'finding',label:name,event_ids:['artex.findings.'+number]}]}));
for(const number of [1,2]){
  const entries=storyMarkerEntries(messages,{source_activity_ids:['activity:artex.findings.'+number]});
  assert.equal(entries.length,1);
  assert.equal(entries[0].tag.kind,'finding');
  assert.deepEqual(entries[0].tag.event_ids,['artex.findings.'+number]);
  assert.match(markerLabel(entries[0].tag),/Recorded finding/);
  assert.doesNotMatch(markerLabel(entries[0].tag),/pending/);
}
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
