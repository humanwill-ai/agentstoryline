# AgentStoryline

<img src="web/assets/sleepy-replicant-512.png" alt="Sleepy Replicant — AgentStoryline’s robot detective with a coffee cup" width="160" height="160">

AI agents can perform thousands of actions across model conversations, tool calls and parallel workers. Following what happened—and understanding how one step led to the next—becomes difficult when that activity is scattered across logs. Security teams investigating an incident and researchers studying the behaviour of agents such as Artex need a clear view of the sequence, its participants and the evidence behind it.

**AgentStoryline is a local-first viewer that turns agent recordings into an interactive timeline and chat.** It supports recordings captured at the agent level and model telemetry captured at the AI gateway level. Explore either source on its own, or combine supported sources—currently Artex recordings with OrcaRouter telemetry—to connect agent activity with model exchanges. Inspect original evidence and optionally use AI to add short, evidence-linked descriptions that make the flow easier to follow.

**v0.3.0 is a viewer: playback never executes recorded commands or tools.** Read the [v0.3.0 release notes](docs/RELEASE_NOTES_V0_3.md) for the source update and measured performance gains. Source agents and telemetry systems remain independent projects.

<img src="docs/assets/agentstoryline-overview.png" alt="AgentStoryline Spotlight theme showing a synthetic Artex storyline and recorded conversation" width="900">

<img src="docs/assets/agentstoryline-chat.png" alt="AgentStoryline evidence detail beside the synthetic recorded conversation" width="900">

[Watch the current playback demo](docs/assets/AgentStorylineMusic.mov). The 34.7-second edited preview combines short title cards with a full-frame Spotlight playback from a retained Artex recording against an authorized isolated synthetic target. It shows the storyline and chat advancing through credential and token milestones, an exploitation attempt and protected-document retrieval. It does not expose the recorded credential or token value, and the source recording is not distributed. The owner-supplied music edit is included unchanged, with its original audio and metadata.

Python 3.10+ and the standard library are sufficient for the viewer. Native Artex `.tar.zst` imports additionally require an installed `zstd` executable; `.tar`, extracted exports, Codex rollout JSONL, OTLP JSON and experimental OrcaReplay ZIP/directory/plain tar imports do not. No model provider is required to import or play a recording.

`agentstoryline.py` is the preferred command. The compatibility entry point `traceforge.py`, existing `.traceforge.json` files, bundle schema identifiers and local saved-description state remain supported. Compatibility identifiers and original source evidence retain their existing names.

The application version is `0.3.0`:

```bash
python3 agentstoryline.py --version
```

See the [v0.3.0 notes](docs/RELEASE_NOTES_V0_3.md), [changelog](CHANGELOG.md), [contribution guide](CONTRIBUTING.md), and [security policy](SECURITY.md). Maintainers can use the [release commands](docs/RELEASE_COMMANDS.md) and [publication checklist](docs/PUBLICATION_CHECKLIST.md) to prepare and review a deterministic source candidate.

## What's new in v0.3

Long Artex recordings open with a whole-run overview and the first 1,000 events. Details load as you browse. Eligible archives verify evidence in the background and reuse a verified disk index on reopen. The indexed path supports eligible plain tar archives up to 600 MiB. Recorded findings remain visible across pages, and the Condensed ruler focuses on observed model/tool activity.

In a three-trial local comparison, a 6,751-event synthetic recording became playable in **1.50 s instead of 4.72 s**, with peak server memory falling from **195 to 140 MiB**. This compares the final on-demand detail change with the earlier indexed importer, using fresh state and warm filesystem cache. A separate default-loader check opened a 4,733-event recording in **2.35 s cold and 0.60 s on verified reopen** (one trial each). The [release notes](docs/RELEASE_NOTES_V0_3.md) explain the fixture-specific baselines, verification time and capacity costs.

## Try the synthetic viewer

```bash
python3 scripts/viewer_demo.py work/viewer-demo
python3 agentstoryline.py viewer work/viewer-demo/recording.traceforge.json --state-dir work/viewer-state
```

Open the local URL printed by `viewer`. The demo writes a normalized bundle, standalone HTML and portable `.traceforge.json` from newly authored synthetic Artex-shaped records. It starts no target or model service and executes no recorded commands. Open the generated HTML directly for offline viewing. Generated artifacts stay in ignored `work/`; choose a new demo output directory on subsequent runs.

## Open a recording

```bash
python3 agentstoryline.py viewer /path/to/recording.tar --state-dir work/viewer-state
```

The local viewer and its file picker use the indexed loader by default for eligible Artex archives on POSIX systems with `/dev/fd`. It handles plain Artex v3 tar archives with a streamed model table over 8 MiB, enough model content to require compact storage, and more than 1,000 events.

Page one includes the duration, participants, and findings for the whole recording. You can play, seek, and load more pages while the viewer verifies the evidence in the background. After verification, **Load exact event** reads the selected evidence. Full analysis and export build the complete package, subject to the portable recording limits.

Reopen the same archive with the same state directory to reuse its verified index. The viewer checks the archive's digest on each import. If you close the viewer during verification, importing the same archive again restarts verification and reclaims the abandoned preview. The retained archive and index take disk space in the state directory.

To use the previous synchronous loader, start the viewer with this setting. It applies to files opened from the command line and the file picker.

```bash
AGENTSTORYLINE_INDEXED_IMPORT=0 python3 agentstoryline.py viewer /path/to/recording.tar --state-dir work/viewer-state
```

The same command accepts `.tar.zst`, an extracted Artex export directory, a supported snapshot JSON, a Codex native rollout JSONL, canonical offline OTLP protobuf-JSON, a native OrcaReplay `.orca`/`.orca.zip`, trajectory directory or plain tar, or a portable recording:

```bash
python3 agentstoryline.py viewer /path/to/recording.traceforge.json --state-dir work/viewer-state
python3 agentstoryline.py viewer /path/to/codex-rollout.jsonl --state-dir work/viewer-state
python3 agentstoryline.py viewer /path/to/otlp-export.json --state-dir work/viewer-state
python3 agentstoryline.py viewer /path/to/orcareplay-trajectory.orca.zip --state-dir work/viewer-state
```

The loopback service detects supported native input, normalizes it and retains imported evidence under unique private state paths. It does not overwrite the source. In the served viewer, **Import recording** presents the Artex, Codex, OTLP, OrcaReplay and portable AgentStoryline choices before opening the local file picker; content detection remains authoritative. The standalone HTML viewer opens portable recordings, while native and telemetry import requires the local service. `explanation-serve` remains a compatibility command for existing portable recordings. Codex `exec --json` is a separate event stream and is reported as unsupported rather than misidentified as a native rollout. Unknown JSON is rejected instead of guessed to be Artex.

Try the [illustrated Artex + Orca walkthrough](docs/ARTEX_ORCA_WALKTHROUGH.md) with the included sanitized demo: import Artex first, then optionally attach model telemetry and compare Story, Model telemetry and Both.

The viewer combines a storyline with animated chat or terminal messages, single/multiple chats, an evidence inspector and optional notification audio. Choose **Green**, **Spotlight** (the default), or **Dark** in the Theme menu. **Recorded playback reveals recorded messages; it never executes tools.** Smart pacing condenses waits for reading; Recorded pacing follows original elapsed timing. Neither changes evidence timestamps. Scrub by dragging the storyline playhead, and click a message or milestone to inspect its evidence.

The Artex adapter accepts TaskArchiveSnapshot formats 1–3, including exports from the authenticated, read-only `GET /api/tasks/{id}/recording-export` endpoint. Prefer that endpoint for active tasks; it does not invoke archive lifecycle changes. Historical exports remain partial when data was not captured. AgentStoryline does not need Artex installed to inspect them.

Native archives retain bounded source files with checksums. Transcript rows appear as recorded history, with evidence links under **Recording coverage → Source archive files**. The local viewer provides text previews and downloads for retained files. Single native file uploads stream to the loopback service. Eligible indexed Artex archives and their designated model stream can be up to **600 MiB**. To use the earlier 192 MiB ceiling, set `AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB=192` when starting the viewer. Individual model rows, other archive members, and ordinary native uploads retain the 64 MiB limit, subject to adapter-specific limits. **Recording coverage** shows the local import receipt and offers **Download original native file** for retained single-file imports.

## Browse long recordings

The local viewer indexes the recording before opening it. With more than 1,000 events, the browser receives a whole-run overview and the first 1,000 events. The ruler, duration, participant counts and finding markers cover the full run. Use **Play** in Chat to watch messages arrive with Smart pacing. Drag the yellow playhead to preview the conversation as you move. An uncached destination loads while you hold the playhead there.

When an Artex archive includes setup or export well outside its timestamped model and tool activity, the **Condensed** ruler measures elapsed time from the first observed model or tool action. **Before activity** and **After activity** mark the surrounding evidence. Select **Recorded** to see elapsed time from the start of the archive.

The **Page coverage** strip below the ruler shows which pages have contributed clips to the storyline. A solid segment is loaded. Select a hatched segment to load that page without moving playback. When page ranges are too narrow to select or lack timestamps, the strip displays **Pages in order**.

Switch to **Events** to browse the source rows, then scroll near the end of the list or use **Load next page**. Each loaded page adds its activity clips to the storyline. Older clips remain clickable after their event details leave the browser’s three-page cache. Clicking a clip or finding opens its evidence on demand.

Recorded findings appear on the overview immediately and enter the milestone list at their recorded times. **Explained** adds saved milestone suggestions. When available, **Export recording** includes all pages. Native runs that exceed the portable format’s size or structure budget open locally with **Portable export unavailable**. For eligible recordings, **Full analysis view** opens the complete workspace for description generation, telemetry and other analysis tools.

## Improve descriptions optionally

To use your own API key, start the local viewer as above and load a recording:

1. Choose **Improve descriptions**. With Artex + Orca attached, first select **View → Story**.
2. Set **Use → API**; the default is Offline / Codex session.
3. Paste your provider's **API key** (without a `Bearer` prefix) and enter its exact **Model** identifier.
4. For another compatible provider or gateway, open **Optional details → Provider / gateway endpoint URL** and replace the default `https://api.openai.com/v1` with its API base URL. Do not append `/chat/completions` yourself.
5. Leave **Suggest milestones** checked, or uncheck it for descriptions only, then choose **Generate descriptions**. Missing descriptions are selected by default.
6. Close the dialog and select **Text → Explained** to review the results. **Export recording** saves a portable copy with the annotations.

Generation sends selected recording excerpts to the configured provider and may incur charges. AgentStoryline keeps the API key in service memory for generation/retry; it is not included in saved recordings. Import and playback do not start generation. See the [API setup and troubleshooting guide](docs/IMPROVE_DESCRIPTIONS.md) for compatible providers, environment-key configuration and saving results.

For offline review, start the viewer with `--offline-worker local` to generate descriptions and optional milestones from recorded evidence using local rules. To deliver a job to an existing Codex session, use `--codex-thread SESSION`. The viewer distinguishes delivery, worker pickup and saved progress. With telemetry attached, generation targets the Artex Story and the results also appear in Both. See [offline review and worker options](docs/IMPROVE_DESCRIPTIONS.md#review-with-a-codex-session).

Annotations are evidence-linked interpretations, stored separately with recoverable revisions. **Text → Original / Explained** chooses which text is displayed. Validation checks structure and citations; it does not establish factual correctness. Artex uses its dedicated profile; other sources use a conservative generic profile. See [description workflow and limits](docs/RELEASE_SCOPE_V0_1.md#optional-descriptions).

Milestones depend on supported source outcome evidence. Optional **Suggest milestones (AI-inferred)** is enabled by default in the UI and can be unchecked; suggestions appear only after generation in **Explained** mode and may return none. Ordinary tool completion or model prose does not guarantee a milestone. See [milestone contracts and limits](docs/MILESTONES.md).

## Save portable copies

The top-level **Export recording** button downloads the currently loaded portable AgentStoryline JSON and is disabled until a recording is loaded. It includes current descriptions and attached scripts, but does not embed original archive/workspace bytes. Under **Improve descriptions → Optional details**, **Save enriched recording** exports the current annotations and **Download HTML** exports a standalone viewer. Standalone HTML supports offline review; generating or persistently saving new descriptions requires the local service. Exports preserve recorded content and are not automatically redacted.

Recording JSON is limited to 128 MiB. The local paged viewer accepts up to 50,000 rows in each main collection, subject to the JSON structure and adapter limits. Standalone HTML and the full analysis view support 5,000 rows per collection. The local viewer opens native imports with more than 8 MiB of normalized event data in a compact view. **Export compact recording** preserves every normalized event ID and timestamp along with bounded evidence previews. Use **Load exact event** in the local inspector for the corresponding full record. Reopen the portable copy with the same state directory to restore access to exact events and source downloads. With a different state directory, the portable copy remains viewable and the native file must be imported there for exact evidence access. The original native archive is a separate download. See [export boundaries](docs/RELEASE_SCOPE_V0_1.md#exports-and-original-evidence).

## Experimental sharing

The sharing implementation is experimental and its **Share recording** button is currently hidden. When enabled for development, it accepts custom terms and a **Preview** step. Review the redacted JSON and report, then check the review acknowledgment before downloading the derivative. The original recording stays unchanged. Attachments, original artifact references and audio are omitted by default. Redacted explanations are marked as derived.

Identifiers are retained for evidence links. Automatic redaction and custom terms do not guarantee removal of every sensitive value; inspect the derivative before sharing it. This workflow downloads a local file and does not publish or upload it.

## Source support and experimental modules

Artex archive import is supported; Codex native-rollout, offline OTLP protobuf-JSON and read-only OrcaReplay trajectory import are experimental. See the [source support matrix](docs/RELEASE_SCOPE_V0_1.md#source-support), [OTLP profile](docs/OTLP_ADAPTER.md) and [OrcaReplay adapter](docs/ORCAREPLAY_ADAPTER.md). AgentStoryline itself is source-neutral. Source labels describe declared provenance, not authenticated origin. Explicit `manifest.source.adapter` controls adapter selection; a legacy agent-name fallback applies only when that field is absent. An unknown explicit adapter uses the generic profile.

The common bundle remains schema `0.1` and the portable recording envelope remains version `1`. OTLP support is a pinned, offline protobuf-JSON profile with conservative GenAI mapping; it is not a live collector or a claim of universal OpenTelemetry compatibility. OrcaReplay native `.orca`/`.orca.zip` files are ZIP archives; plain tar is an additional import convenience. Imports retain manifest, event and referenced blob evidence, including recorded snapshot metadata and diffs; they do not restore a filesystem or Git state. LiteLLM and JEV-specific import or interpretation remain future work.

Procedural execution is outside v0.3. Existing replay and generated-workflow modules remain experimental development references, with their explicit authorization and local scope controls. See [replay contract](docs/REPLAY.md) and [generated workflow](docs/GENERATED_WORKFLOW.md). A recording format does not establish execution portability.

## Development and repository relationship

```bash
python3 -m unittest discover -s tests -v
```

`contracts/` describes recordings; `core/` validates them; `adapters/` translates source formats; `analysis/` handles interpretations; `web/` presents evidence and derivative sharing. Experimental `replay/` remains a separate execution boundary.

Original AgentStoryline code is licensed under Apache-2.0; see [LICENSE](LICENSE) and [third-party notices](THIRD_PARTY_NOTICES.md). Imported recordings and third-party assets retain their own rights. Preserve source notices and licenses. Real recordings, credentials and private research do not belong in Git or release artifacts. The explicitly authorized [sanitized OrcaTest 1 demo](examples/orcatest-1/README.md), captured against a local synthetic fixture, is a documented exception; its retained credentials are synthetic. See [release validation](docs/RELEASE_VALIDATION.md) and the [public source audit](docs/PUBLIC_SOURCE_AUDIT.md) for readiness and packaging boundaries.
