# AgentStoryline v0.3.0 — 2026-11-29

AgentStoryline opens long recordings sooner and uses less server memory by
keeping event pages and verified evidence indexes on disk.
Playback remains local and never executes recorded commands or tools.

## What's new

**Start with the whole run, then load the detail.** Recordings with more than
1,000 events open with their full duration, participants and finding locations,
plus the first 1,000 events. Chat and terminal playback retain Smart and Recorded
pacing. Seek directly to another page, drag the playhead to preview conversation,
or use the page coverage strip to add activity without moving playback. Loaded
activity clips remain clickable after detailed rows leave the three-page browser
cache. Card text and tool parameters are built for requested pages rather than
for every event before opening.

**Verify evidence while browsing.** Eligible indexed Artex imports show the
first page before background verification completes. Playback and page seeking
work during verification. Exact-event reads, annotation jobs, full analysis and
exports wait for verified identity. The inspector's **Load exact event** retrieves
the verified full record behind a bounded preview. Verification failures are
reported. Reimporting the same source with the same state directory recovers an
interrupted verification and reclaims its abandoned preview.

**Reopen from a verified index.** Imports hash the incoming archive and bind the
cache to its digest, length, storage version and local evidence. A verified
reopen reads pages from disk instead of rebuilding the complete recording.
Saved descriptions retain validated evidence references. Full analysis and
export build the complete package only when requested. Cache files and retained
source evidence occupy local disk and remain until removed locally.

**Make findings and elapsed time easier to follow.** Recorded findings are
present in the global overview and reveal their cards at the corresponding
recorded times. Saved AI milestone suggestions appear in Explained mode.
The Condensed ruler can measure from the first observed model/tool action,
labeling surrounding setup and export evidence Before activity and After
activity. Recorded mode retains the full evidence clock. Changing the ruler
does not change timestamps or seek positions.

**Keep telemetry and description workflows connected.** Compact native
Artex/Orca attachment matching now uses canonical evidence digests rather than
truncated display text, preserving the matching map on detached portable reopen.
The full analysis view provides Story, Model telemetry and Both controls.
Offline description workflows report delivery, pickup and saved progress, can
select cited milestones across batches, and offer Copy prompt for manual Codex
handoff. AI descriptions and milestones remain labeled interpretations. Citation
validation does not prove their factual correctness. Import and playback make
no model calls.

## Measured speed and memory gains

These local measurements used macOS 15.7.9 x86_64, Python 3.14.0 and Chrome 158,
with warm operating-system file cache. Browser timings run from file selection
to a rendered, playable first page. Fresh state means a new AgentStoryline state directory, with the filesystem
cache still warm. Server peak RSS excludes Chrome. Each table names
its own baseline to keep intermediate optimization results comparable.

The first integrated optimization compared a frozen pre-optimization checkpoint
with streamed/shared evidence storage, faster timeline construction and disk
paging. Three fresh-state browser trials per case gave these medians:

| Workload | Before | After |
| --- | ---: | ---: |
| 43.85 MiB Artex, 4,733 events: first usable | 17.23 s | 5.60 s |
| Same recording: peak server memory | 871 MiB | 489 MiB |
| Same recording: retained logical state | 255.71 MiB | 216.21 MiB |
| 60 MiB synthetic, 5,001 events: first usable | 6.19 s | 3.74 s |

The later on-demand card-detail change compared two versions of the indexed
importer, again using three fresh-state browser trials per workload:

| Workload | First usable before → after | Verification observed before → after | Peak server memory before → after |
| --- | ---: | ---: | ---: |
| 12.63 MiB synthetic, 6,751 events | 4.72 → 1.50 s | 6.92 → 3.64 s | 195.1 → 139.9 MiB |
| 43.85 MiB Artex, 4,733 events | 2.45 → 2.24 s | 6.62 → 5.42 s | 202.2 → 158.2 MiB |

For the dense synthetic recording, that is about **3.1× sooner to playback and
28% less peak server memory**. Page-two painting changed from 227 to 215 ms.
A seek to 91% changed from 249 to 266 ms. The optimization improves startup,
with small navigation differences in these trials.

A final default-loader browser smoke check on the 4,733-event recording measured
**2.35 s fresh and 0.60 s on verified reopen**, one trial each in fresh services.
Both findings opened, playback advanced and all five pages loaded. These
measurements support the tested workloads and machine. Compressed inputs,
slower disks, annotations and different event shapes can behave differently.

## Larger eligible Artex archives

On supported POSIX systems with `/dev/fd`, the CLI and file picker select the
indexed loader for eligible Artex v3 plain tar archives: a streamed model table
over 8 MiB, compact-storage eligibility and more than 1,000 normalized events.
The archive and designated model stream can be up to **600 MiB**. Individual
model rows and other archive members retain 64 MiB limits. Ordinary uploads,
legacy base64 uploads, compressed files and other adapters retain their own
limits and dispatch paths.

Two newly generated near-limit synthetic archives were tested with default
settings. Each row is one fresh-state Chrome trial with warm filesystem cache.
Verification time is elapsed since file selection. Disk figures include sampled
allocated viewer state and verification scratch, excluding the source and browser.

| Archive shape | First playable | Verified | Peak server memory | Peak allocated disk |
| --- | ---: | ---: | ---: | ---: |
| 599.74 MiB model-heavy, 3,185 events | 10.03 s | 41.66 s | 130.0 MiB | 2.36 GiB |
| 599.99 MiB event/transcript-heavy, 12,064 events | 14.85 s | 41.10 s | 828.1 MiB | 2.11 GiB |

Both played and reached late findings on initially unloaded pages. Original
native downloads reproduced the source hashes. Sampled exact evidence retained
its hashes through cached reopen. Interrupted verification recovered successfully.
These two shapes qualify the tested capacity, with substantial temporary disk
and transcript-heavy memory costs. Other event and structure guards still apply.

Set `AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB=192` before starting the viewer to use
the earlier archive ceiling. Set `AGENTSTORYLINE_INDEXED_IMPORT=0` to use the
previous synchronous loader. Reuse the same state directory for verified caches.

## Compatibility, validation and limits

The common bundle stays at schema `0.1`, the portable envelope at version `1`.
Existing `.traceforge.json`, `traceforge.py` and saved description state remain
supported. Exact reconstructed evidence and exported packages were compared
against frozen earlier builds, including page order, seeks, fingerprints,
annotations and Artex/Orca attachment projections. OrcaReplay, Codex and OTLP
readers retain their existing experimental status.

The capacity qualification passed **692 recorder and viewer regression tests**.
Four replay/execution modules were excluded. Chrome exercised cold and cached
imports, playback, findings, page traversal and recovery with no reported runtime
exceptions in those trials. Cross-browser validation remains open.

The paged workspace does not provide every full-analysis control. Description
generation, telemetry controls and standalone HTML export use full analysis when
available. Standalone/full-analysis collections retain their 5,000-row limit.
Local paged collections support up to 50,000 rows subject to other guards.
Portable JSON remains limited to 128 MiB and its structure budget. Native runs
that exceed portable limits can remain locally viewable with export unavailable.
Explicit full analysis/export may consume more memory than ordinary paging.

Portable JSON and HTML do not embed original archive/workspace bytes. Compact
exports preserve event identities, timestamps and bounded previews. Exact local
evidence requires its retained state or a native reimport. Ordinary exports
retain recorded content without automatic redaction. Raw recordings and private
research remain outside the source distribution. Procedural execution remains
experimental and outside v0.3's viewer scope.

See the [README](../README.md), [milestone contract](MILESTONES.md),
[release validation](RELEASE_VALIDATION.md), and [changelog](../CHANGELOG.md).
