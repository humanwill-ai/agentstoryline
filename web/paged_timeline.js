(function () {
  'use strict';

  function mountPagedTimeline({host, overview, initialPage, loadPage, loadStoryPage, showEvent, seek,
    findSeekPage, loadSeekPage, onSeekPreview, highlightEvent, onPosition, markClip,
    onRelationshipLayout, audio, preferences = {}, isConversationEvent, displayClock, onClockModeChange}) {
    const control = id => document.getElementById(id);
    const make = (tag, className, text) => {
      const element = document.createElement(tag);
      element.className = className;
      if (text !== undefined) element.textContent = text;
      return element;
    };
    const duration = Number.isFinite(overview.duration_ms) ? Math.max(0, overview.duration_ms) : 0;
    const ranges = new Map((overview.page_ranges || []).map(range => [range.page, range]));
    const timed = duration > 0 || Boolean(overview.origin_timestamp);
    const condensed = overview.story_axis;
    const segments = Array.isArray(condensed?.segments) ? condensed.segments : [];
    const idleBreaks = segments.filter(segment => segment.kind === 'idle_break');
    let axisMode = segments.length && condensed.display_duration_ms > 0 &&
      preferences.storyAxisMode !== 'recorded' ? 'condensed' : 'recorded';
    let laneMode = overview.source_lanes?.length && preferences.storyLaneMode === 'source' ? 'source' : 'logical';
    const displayDuration = () => axisMode === 'condensed' ? condensed.display_duration_ms : duration;
    function convertTime(value, from, to) {
      if (axisMode === 'recorded') return value;
      const toEnd = to + '_end_ms', toStart = to + '_start_ms';
      const fromEnd = from + '_end_ms', fromStart = from + '_start_ms';
      let low = 0, high = segments.length - 1;
      while (low < high) {
        const middle = Math.floor((low + high) / 2);
        if (value <= segments[middle][fromEnd]) high = middle;
        else low = middle + 1;
      }
      const segment = segments[low];
      const span = Math.max(1, segment[fromEnd] - segment[fromStart]);
      const progress = Math.max(0, Math.min(1, (value - segment[fromStart]) / span));
      return segment[toStart] + (segment[toEnd] - segment[toStart]) * progress;
    }
    const fraction = value => Math.max(0, Math.min(1, convertTime(value, 'recorded', 'display') / (displayDuration() || 1)));
    const recordedAt = value => convertTime(value, 'display', 'recorded');
    const clock = value => {
      const seconds = Math.floor(Math.max(0, value) / 1000);
      return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
        .map(part => String(part).padStart(2, '0')).join(':');
    };
    const activityWindow = overview.activity_window;
    const activityClock = () => axisMode === 'condensed' && activityWindow && displayClock;
    const insideActivity = time => time >= activityWindow.start_ms && time <= activityWindow.end_ms;
    const tickClock = time => activityClock() ? displayClock(activityWindow, time, clock) : clock(time);
    function positionLabel(time) {
      if (activityClock()) return (insideActivity(time) ? 'Activity elapsed ' : '') + tickClock(time);
      return activityWindow ? 'Evidence elapsed ' + clock(time) : clock(time) + ' elapsed';
    }
    const changes = [];
    const listen = (element, name, action) => {
      element.addEventListener(name, action);
      changes.push(() => element.removeEventListener(name, action));
    };
    const lanes = control('lanes') || make('div', '');
    const timeline = make('div', 'f-paged-timeline');
    const axis = make('div', 'f-story-axis');
    const ruler = make('div', 'f-story-handle-track f-paged-ruler');
    const handle = make('div', 'f-story-cursor f-story-handle');
    handle.hidden = !timed;
    handle.tabIndex = duration > 0 ? 0 : -1;
    handle.setAttribute('role', 'slider');
    handle.setAttribute('aria-label', 'Storyline recorded time');
    handle.setAttribute('aria-valuemin', '0');
    handle.setAttribute('aria-valuemax', String(duration));
    handle.title = 'Drag to scrub recorded time; arrow keys move 1 second, Shift moves 10 seconds';
    if (duration === 0) handle.setAttribute('aria-disabled', 'true');
    const ticks = make('div', 'f-story-ticks f-paged-ticks');
    const markers = make('div', 'f-paged-markers');
    const activities = make('div', 'f-paged-activities');
    const cursorTrack = make('div', 'f-story-playhead-track f-paged-playhead');
    const cursor = make('div', 'f-story-cursor f-story-body-cursor');
    cursorTrack.append(cursor);
    cursor.setAttribute('aria-hidden', 'true');
    if (!timed) cursor.hidden = true;
    const label = text => make('strong', 'f-paged-lane-label', text);
    const row = (text, track) => {
      const element = make('div', 'f-paged-timeline-row');
      element.append(label(text), track);
      return element;
    };
    ruler.append(handle);
    if (duration > 0) timeline.classList.add('f-paged-seekable');
    axis.append(make('span', '', timed ? 'Elapsed' : 'Timing unknown'), ticks, ruler);
    timeline.append(axis, activities, markers, cursorTrack);
    lanes.dataset.laneMode = laneMode;
    lanes.dataset.axisMode = axisMode;
    lanes.dataset.zoom = '1';
    lanes.replaceChildren(timeline);
    if (lanes.parentNode !== host) host.replaceChildren(lanes);

    const play = control('play');
    const next = control('next');
    const skipIdle = make('button', 'f-paged-skip-idle', 'Skip idle →');
    skipIdle.type = 'button';
    next.after(skipIdle);
    changes.push(() => skipIdle.remove());
    const restart = control('restart');
    const scrub = control('scrub');
    const speed = control('speed');
    const status = control('status');
    const pace = control('pacing');
    const zoomLevel = control('story-zoom-level');
    const zoomIn = control('story-zoom-in');
    const zoomOut = control('story-zoom-out');
    const zoomReset = control('story-zoom-reset');
    const followButton = control('story-follow');
    const root = host.closest?.('#tf-flow');

    let current, events, eventIndex, position = 0, frame = 0, previous = null, generation = 0;
    let playing = false, busy = false, disposed = false, complete = false, error = '', zoom = 1, follow = preferences.storyFollow !== false;

    let selection = null, renderedSelection = null;
    let beforeStart = true, visitedUntimed = new Set(), reported = null;
    let displayedPage, reportedUntimedCount = 0, retryTarget = 0;
    let drag = null, previewPosition = null, conversationPreview = null;
    let lastScrollLeft = host.scrollLeft;
    const retainedSessionDetails = new Set();
    if (scrub) {
      scrub.min = '0';
      scrub.max = String(duration);
      scrub.step = 'any';
      scrub.disabled = duration === 0;
    }
    const pacing = window.createPagedPlaybackPacing?.();
    if (pace) {
      pace.disabled = !timed;
      listen(pace, 'change', () => {
        pacing?.reset();
        previous = null;
        update();
      });
      changes.push(() => { pace.disabled = false; });
    }

    function addMarker(track, text, id, time, className) {
      const marker = make('button', className, text);
      marker.type = 'button';
      marker.dataset.eventId = id;
      marker.title = text + ' · ' + (Number.isFinite(time) ? positionLabel(time) : 'Timestamp unavailable');
      marker.setAttribute('aria-label', marker.title);
      marker.setAttribute('aria-pressed', String(id === selection));
      if (Number.isFinite(time)) marker.style.left = fraction(time) * 100 + '%';
      marker.onclick = () => openEvent(id, time);
      track.append(marker);
      return marker;
    }
    function markerRows(label, rows, className) {
      if (!rows.length) return [];
      const result = [];
      const timed = rows.filter(item => Number.isFinite(item.elapsed_ms))
        .sort((first, second) => first.elapsed_ms - second.elapsed_ms);
      const untimed = rows.filter(item => !Number.isFinite(item.elapsed_ms));
      function buildMarkers(items, track) {
        const lastByLane = [];
        for (const item of items) {
          const marker = addMarker(track, item.title, item.event_id, item.elapsed_ms, className);
          if (item.method) marker.title += ' · ' + item.method;
          marker.setAttribute('aria-label', marker.title);
          if (!Number.isFinite(item.elapsed_ms)) continue;
          const at = fraction(item.elapsed_ms);
          const alignRight = at >= 0.78;
          const start = alignRight ? at - 0.21 : at;
          const end = alignRight ? at : at + 0.21;
          let lane = lastByLane.findIndex(placed => placed.every(([left, right]) => right <= start || left >= end));
          if (lane < 0) lane = lastByLane.length;
          (lastByLane[lane] ||= []).push([start, end]);
          marker.style.top = (lane * 31 + 2) + 'px';
          marker.classList.toggle('f-paged-align-right', alignRight);
        }
        if (lastByLane.length) track.style.minHeight = (lastByLane.length * 31 + 3) + 'px';
      }
      if (timed.length) {
        const track = make('div', 'f-paged-findings');
        buildMarkers(timed, track);
        result.push(row(label, track));
      }
      if (untimed.length) {
        const track = make('div', 'f-paged-untimed');
        buildMarkers(untimed, track);
        result.push(row(label + ' · untimed', track));
      }
      return result;
    }

    const findingRows = overview.findings || [];
    const findingIds = new Set(findingRows.map(finding => finding.id));
    const milestones = overview.milestones || [];
    let suggestedRows = [], textMode = 'original';
    function renderMarkers() {
      const recordedRows = markerRows('Recorded findings', findingRows.map(finding => ({
        ...finding, event_id: finding.id, title: finding.title || 'Recorded finding',
      })), 'f-paged-finding');
      const sourceRows = markerRows('Source-reported milestones', milestones
        .filter(item => item.provenance === 'source_reported' && !findingIds.has(item.event_id)),
        'f-paged-source-milestone');
      suggestedRows = markerRows('Suggested milestones', milestones
        .filter(item => item.provenance === 'suggested')
        .map(item => ({
          ...item,
          method: item.local_rules ? 'Local rules' : {
            'offline-development-worker': 'Offline review',
            'provider-api': 'AI-generated',
          }[item.method] || item.method,
        })), 'f-paged-suggested-milestone');
      for (const section of suggestedRows) section.hidden = textMode !== 'explained';
      markers.replaceChildren(...recordedRows, ...sourceRows, ...suggestedRows);
    }

    function renderAxis() {
      ticks.replaceChildren();
      if (!timed) return;
      axis.firstElementChild.textContent = activityClock() ? 'Activity elapsed' : activityWindow ? 'Evidence elapsed' : 'Elapsed';
      const width = ruler.clientWidth || 700;
      const tickCount = duration > 0 ? Math.max(4, Math.min(300, Math.floor(width / 120))) : 0;
      const appendTick = (recorded, share, boundaryEdge) => {
        const tick = make('span', 'f-story-tick', tickClock(recorded));
        if (boundaryEdge) {
          tick.dataset.edge = boundaryEdge;
          tick.style.marginLeft = boundaryEdge === 'start' ? '9px' : '-9px';
        } else if (share === 0) tick.dataset.edge = 'start';
        else if (share === 1) tick.dataset.edge = 'end';
        tick.style.left = share * 100 + '%';
        if (activityClock()) tick.title = 'Evidence elapsed ' + clock(recorded);
        ticks.append(tick);
      };
      const boundaries = activityClock() ? [activityWindow.start_ms, activityWindow.end_ms] : [];
      const boundaryPositions = boundaries.map(fraction);
      for (let index = 0; index <= tickCount; index++) {
        const share = index / (tickCount || 1);
        const recorded = recordedAt(displayDuration() * share);
        if (axisMode === 'condensed' && idleBreaks.some(gap =>
          recorded > gap.recorded_start_ms && recorded < gap.recorded_end_ms)) continue;
        if (activityClock() && !insideActivity(recorded)) continue;
        if (boundaryPositions.some(boundary => Math.abs(share - boundary) * width < 98)) continue;
        appendTick(recorded, share);
      }
      for (const [index, boundary] of boundaries.entries()) {
        if (!index || (boundaryPositions[index] - boundaryPositions[0]) * width >= 140) {
          appendTick(boundary, boundaryPositions[index], index ? 'end' : 'start');
        }
      }
      if (axisMode !== 'condensed') return;
      const positions = idleBreaks.map(gap =>
        (gap.display_start_ms + gap.display_end_ms) / (displayDuration() * 2));
      for (const [index, gap] of idleBreaks.entries()) {
        const seconds = Math.floor((gap.recorded_end_ms - gap.recorded_start_ms) / 1000);
        const idleLabel = (seconds >= 60 ? Math.floor(seconds / 60) + 'm ' : '') + (seconds % 60) + 's · no recorded activity';
        const label = activityClock() && gap.recorded_end_ms <= activityWindow.start_ms ? 'Before activity' :
          activityClock() && gap.recorded_start_ms >= activityWindow.end_ms ? 'After activity' : idleLabel;
        const marker = make('button', 'f-story-break', label);
        marker.type = 'button';
        const at = positions[index];
        marker.style.left = at * 100 + '%';
        const previous = positions[index - 1] ?? 0;
        const following = positions[index + 1] ?? 1;
        if (Math.min(at - previous, following - at) * width < 105 ||
            boundaryPositions.some(boundary => Math.abs(at - boundary) * width < 105)) marker.dataset.compact = 'true';
        marker.style.setProperty('--f-story-break-height', Math.max(27, timeline.clientHeight - 24 || 27) + 'px');
        marker.title = 'Evidence elapsed ' + clock(gap.recorded_start_ms) + '–' + clock(gap.recorded_end_ms) + ' · ' + idleLabel;
        marker.setAttribute('aria-label', 'Skip to end of collapsed interval · ' + positionLabel(gap.recorded_end_ms));
        marker.onclick = () => seekTo(gap.recorded_end_ms);
        ticks.append(marker);
      }
    }

    let activityClips = [], clipsByLane = new Map();
    let paintedClips, paintedPosition, paintedBeforeStart;
    const plotPages = new Set();
    const coverage = createCoverage();

    function createCoverage() {
      const {total_pages: totalPages, page_size: pageSize, total_events: totalEvents} = initialPage.paging;
      if (!loadStoryPage || totalPages < 2 || !pageSize || !totalEvents) return null;
      const band = make('section', 'f-page-coverage');
      band.setAttribute('aria-label', 'Storyline page coverage');
      const label = make('span', 'f-coverage-caption', 'Page coverage');
      const count = make('output', 'f-coverage-count');
      count.setAttribute('aria-live', 'polite');
      const track = make('div', 'f-coverage-track');
      const hint = make('span', 'f-coverage-hint');
      const buttons = new Map();
      const number = new Intl.NumberFormat();
      const size = page => Math.min(pageSize, totalEvents - (page - 1) * pageSize);
      let focusedPage = null, hoveredPage = null, loadedEvents = 0;
      const details = make('div', 'f-coverage-details');
      details.append(count, hint);
      band.append(label, track, details);
      timeline.insertBefore(band, activities);

      function updateHint() {
        const active = buttons.get(hoveredPage ?? focusedPage);
        const failed = [...buttons.values()].find(button => button.dataset.state === 'error');
        hint.textContent = active?.title || failed?.title ||
          (plotPages.size === totalPages ? 'All pages loaded.' : 'Select a hatched page to load it.');
      }
      function setState(page, state) {
        const button = buttons.get(page);
        const events = size(page);
        const action = {loaded: 'Loaded', unloaded: 'Click to load', loading: 'Loading…', error: 'Could not load. Click to retry'}[state];
        button.dataset.state = state;
        button.title = 'Page ' + page + ' · ' + number.format(events) + (events === 1 ? ' event' : ' events') + ' · ' + action;
        button.setAttribute('aria-label', button.title);
        button.setAttribute('aria-disabled', String(state === 'loaded' || state === 'loading'));
        updateHint();
      }
      for (let page = 1; page <= totalPages; page++) {
        const button = make('button', 'f-coverage-segment', String(page));
        button.type = 'button';
        button.dataset.coveragePage = String(page);
        buttons.set(page, button);
        track.append(button);
        setState(page, 'unloaded');
        button.onfocus = () => { focusedPage = page; updateHint(); };
        button.onblur = () => { focusedPage = null; updateHint(); };
        button.onmouseenter = () => { hoveredPage = page; updateHint(); };
        button.onmouseleave = () => { hoveredPage = null; updateHint(); };
        button.onclick = async () => {
          if (disposed || plotPages.has(page) || button.dataset.state === 'loading') return;
          setState(page, 'loading');
          try {
            const pkg = await loadStoryPage(page);
            if (disposed) return;
            if (pkg?.paging?.page !== page) throw new Error('Page unavailable');
            if (addStoryPage(pkg)) update({scroll: false});
          } catch {
            if (!disposed && !plotPages.has(page)) setState(page, 'error');
          }
        };
      }
      return {
        loaded(page) {
          loadedEvents += size(page);
          count.textContent = plotPages.size + ' of ' + totalPages + ' pages loaded · ' +
            number.format(loadedEvents) + ' of ' + number.format(totalEvents) + ' events';
          setState(page, 'loaded');
        },
        layout() {
          // Use the ruler where every page can be selected. Equal ordered segments
          // also let users open narrow, coincident, and untimed pages.
          const width = ruler.clientWidth;
          const spans = [...buttons.keys()].map(page => {
            const range = ranges.get(page);
            if (!Number.isFinite(range?.start_ms) || !Number.isFinite(range.end_ms)) return null;
            const left = fraction(range.start_ms);
            return {left, width: fraction(range.end_ms) - left};
          });
          const onAxis = spans.every(span => span && span.width * width >= 44);
          track.dataset.scale = onAxis ? 'time' : 'pages';
          label.textContent = onAxis ? 'Page coverage' : 'Pages in order';
          for (const [page, button] of buttons) {
            button.style.left = onAxis ? spans[page - 1].left * 100 + '%' : '';
            button.style.width = onAxis ? spans[page - 1].width * 100 + '%' : '';
          }
        },
      };
    }
    const plotActivities = new Map();
    const plotGroups = new Map();
    const plotLanes = new Map();
    const omittedActivities = new Set();
    const sessionToggles = new Map();
    const sessionRows = new Map();
    for (const session of overview.intent_sessions || []) {
      if (!sessionRows.has(session.lane_id)) sessionRows.set(session.lane_id, []);
      sessionRows.get(session.lane_id).push(session);
    }

    function buildActivityRow(lane, entries, sessions, priorClips) {
      const line = make('div', 'f-story-row');
      const track = make('div', 'f-story-track');
      const laneLabel = make('span', 'f-source f-story-lane-label');
      laneLabel.append(make('strong', '', lane.label || lane.id));
      laneLabel.title = lane.detail || lane.label || lane.id;
      if (lane.detail) laneLabel.append(make('small', '', lane.detail));
      line.dataset.laneId = lane.id;
      line.dataset.laneKind = lane.kind || 'source';
      if (/^#[0-9a-f]{6}$/i.test(lane.accent || '')) line.style.setProperty('--lane-accent', lane.accent);
      if (sessions.length) {
        const expanded = retainedSessionDetails.has(lane.id);
        const toggle = make('button', 'f-reference', expanded ? 'Collapse sessions' : 'Expand sessions');
        toggle.type = 'button';
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.onclick = () => {
          if (expanded) retainedSessionDetails.delete(lane.id);
          else retainedSessionDetails.add(lane.id);
          renderActivities();
          update();
          sessionToggles.get(lane.id)?.focus();
        };
        laneLabel.append(toggle);
        sessionToggles.set(lane.id, toggle);
      }
      const tierLimit = laneMode === 'logical' ? 1 : 3;
      const tiers = [];
      const reusable = priorClips.get(lane.id);
      const laneClips = new Map();
      clipsByLane.set(lane.id, laneClips);
      for (const entry of entries) {
        const {activity, start, contact} = entry;
        const end = Number.isFinite(activity.end_ms) ? Math.max(start, activity.end_ms) : start;
        const interval = !contact && ['interval', 'presentation_span'].includes(activity.timing);
        const key = entry.sourceEntry || entry;
        const previous = reusable?.get(key);
        const rendered = previous && previous.laneKind === lane.kind ? previous :
          buildActivityClip(track, lane, entry, end, interval);
        const {clip} = rendered;
        if (rendered === previous) track.append(clip);
        const availableTier = tiers.findIndex(lastEnd => lastEnd <= start);
        const level = availableTier < 0 ? Math.min(tiers.length, tierLimit - 1) : availableTier;
        tiers[level] = Math.max(tiers[level] ?? start, interval ? Math.max(start + 1, end) : start + 1);
        if (clip.dataset.level !== String(level)) {
          clip.dataset.level = String(level);
          clip.style.top = (27 * level) + 'px';
        }
        laneClips.set(key, rendered);
        activityClips.push(rendered);
      }
      track.dataset.tiers = String(tiers.length || 1);
      track.style.height = (27 * (tiers.length || 1)) + 'px';
      line.append(laneLabel, track);
      activities.append(line);
    }

    function buildActivityClip(track, lane, entry, end, interval) {
      const {activity, source, start, annotation, contact} = entry;
      const title = entry.label || (laneMode === 'logical' && annotation) || activity.label || activity.kind || 'Recorded activity';
      const clip = addMarker(track, title, source, start, 'f-story-clip');
      clip.onclick = () => openEvent(source);
      clip.dataset.id = activity.id;
      clip.dataset.kind = activity.category || '';
      clip.dataset.label = title;
      clip.dataset.sourceActivityIds = JSON.stringify(activity.source_activity_ids || [activity.id]);
      if (contact) {
        clip.dataset.contact = 'true';
        clip.dataset.anchor = String(start);
        clip.classList.add('f-story-contact');
      }
      if (lane.kind === 'annotation') clip.dataset.annotation = 'true';
      const category = activity.category === 'model' ? 'prompt' : activity.category === 'tool' ? 'tool' : 'param';
      clip.style.background = 'var(--f-' + category + ')';
      clip.style.color = 'var(--f-' + category + '-ink)';
      clip.title = title + ' · ' + (contact ? 'Recorded target contact; no target execution duration' :
        (activity.category || 'activity') + ' · ' + (activity.timing || 'unknown')) + ' · ' + positionLabel(start);
      clip.setAttribute('aria-label', clip.title);
      const displayFraction = fraction(start);
      const share = fraction(end) - displayFraction;
      clip.style.width = Math.max(.8, share * 100) + '%';
      let caption;
      if (lane.kind === 'annotation' || !interval || share < .035) {
        clip.classList.add('f-story-point');
        if (displayFraction > .8) clip.classList.add('f-point-end');
        clip.textContent = ['clock_conflict', 'incomplete'].includes(activity.timing) ? '◇' : '◆';
        caption = make('span', 'f-point-caption', title);
        clip.append(caption);
      }
      if (markClip && entry.messages.some(message => message.semantic_tags?.length)) {
        const activityId = activity.source_activity_ids?.[0] || activity.id;
        markClip(clip, activity, entry.messages.map(message => ({...message, activity_id: activityId})));
      }
      return {clip, element: clip, activity, start, end, interval, displayFraction, caption, laneKind: lane.kind};
    }

    function addStoryPage(pkg) {
      const page = pkg.paging.page;
      if (disposed || plotPages.has(page)) return false;
      plotPages.add(page);
      coverage?.loaded(page);
      const payload = pkg.payload;
      const logical = payload.flow?.logical_storyline;
      let changed = false;
      const visible = new Set((payload.bundle?.events || []).map(event => event.id));
      const annotations = new Map((logical?.annotations || []).map(item => [item.activity_id, item.label]));
      const messages = new Map();
      for (const message of payload.flow?.messages || []) {
        if (!message.semantic_tags?.length) continue;
        const semantic_tags = message.semantic_tags.map(({kind, label}) => ({kind, label}));
        const marker = {semantic_tags};
        for (const id of message.event_ids || []) messages.set(id, marker);
      }
      function activityEntry(raw) {
        const {id, label, kind, category, lane_id, timing, start_ms, end_ms} = raw;
        const event_ids = (raw.event_ids || []).filter(id => visible.has(id));
        if (!event_ids.length) return null;
        const activity = {id, label, kind, category, lane_id, timing, start_ms, end_ms, event_ids};
        if (raw.source_activity_ids) activity.source_activity_ids = [...raw.source_activity_ids];
        const start = Number.isFinite(start_ms) ? start_ms : end_ms;
        const relatedMessages = [...new Set(event_ids.map(id => messages.get(id)).filter(Boolean))];
        return {activity, source: event_ids[0], start, messages: relatedMessages};
      }
      for (const lane of logical?.lanes || []) {
        const {id, label, detail, kind, accent} = lane;
        if (!plotLanes.has(id)) {
          plotLanes.set(id, {id, assignments: new Map()});
          changed = true;
        }
        const projectedLane = plotLanes.get(id);
        for (const [key, value] of Object.entries({label, detail, kind, accent})) {
          if (value !== undefined && projectedLane[key] !== value) {
            projectedLane[key] = value;
            changed = true;
          }
        }
        const {assignments} = projectedLane;
        for (const [session, ids] of Object.entries(lane.worker_sessions || {})) {
          for (const activityId of ids) {
            if (assignments.get(activityId) === session) continue;
            assignments.set(activityId, session);
            changed = true;
          }
        }
      }
      for (const id of logical?.omitted_activity_ids || []) {
        if (omittedActivities.has(id)) continue;
        omittedActivities.add(id);
        changed = true;
      }
      for (const group of logical?.activity_groups || []) {
        const entry = activityEntry(group);
        if (entry && Number.isFinite(entry.start) && !plotGroups.has(group.id)) {
          plotGroups.set(group.id, {...entry, lane: group.entity_id || group.lane_id});
          changed = true;
        }
      }
      for (const activity of payload.storyline?.activities || []) {
        const entry = activityEntry(activity);
        if (!entry || plotActivities.has(activity.id)) continue;
        const annotation = annotations.get(activity.id);
        const association = logical?.activity_entities?.[activity.id];
        plotActivities.set(activity.id, {...entry, annotation,
          lane: (annotations.has(activity.id) ? null : logical?.activity_lanes?.[activity.id]) || 'story:annotations',
          target: association?.target_entity_id,
          targetTime: association?.target_ms});
        changed = true;
      }
      if (changed || plotPages.size === 1) renderActivities();
      return true;
    }

    function renderActivities(reproject = false) {
      const focused = document.activeElement;
      const focusedClip = activityClips.find(({clip}) => clip === focused)?.clip;
      const focusedLane = focusedClip?.parentNode.parentNode.dataset.laneId;
      const focusedToggle = [...sessionToggles].find(([, toggle]) => toggle === focused)?.[0];
      const priorClips = reproject ? new Map() : clipsByLane;
      activities.replaceChildren();
      activityClips = [];
      clipsByLane = new Map();
      sessionToggles.clear();
      const sourceMode = laneMode === 'source';
      const allLanes = sourceMode ? overview.source_lanes : overview.logical_lanes;
      const lanes = new Map((allLanes || []).map(lane => [lane.id, lane]));
      if (!sourceMode) {
        for (const lane of plotLanes.values()) lanes.set(lane.id, {...lanes.get(lane.id), ...lane});
        for (const [id, sessions] of sessionRows) {
          if (!lanes.has(id)) lanes.set(id, {id, kind: 'worker', label: sessions[0].lane_label});
        }
      }
      const entries = new Map();
      const groups = new Map();
      const contacts = new Map();
      const covered = new Set(omittedActivities);
      const append = (map, lane, entry) => {
        if (!map.has(lane)) map.set(lane, []);
        map.get(lane).push(entry);
      };
      if (!sourceMode) {
        for (const entry of plotGroups.values()) {
          append(groups, entry.lane, entry);
          for (const id of entry.activity.source_activity_ids || []) covered.add(id);
        }
      }
      let untimed = 0;
      for (const entry of plotActivities.values()) {
        if (!Number.isFinite(entry.start)) {
          untimed++;
          continue;
        }
        const {activity, target, targetTime} = entry;
        const lane = sourceMode ? activity.lane_id || 'source:unknown' : entry.lane;
        if (!lanes.has(lane)) lanes.set(lane, {id: lane, label: sourceMode ? lane : 'Run annotations',
          kind: sourceMode ? 'source' : 'annotation'});
        append(entries, lane, entry);
        if (!sourceMode && target && target !== lane) {
          const anchor = targetTime ?? activity.end_ms ?? entry.start;
          append(contacts, target, {...entry, contact: true, start: anchor, sourceEntry: entry,
            label: 'Contact · ' + (activity.label || activity.kind || 'Recorded activity')});
        }
      }
      const byTime = (first, second) => first.start - second.start;
      for (const [id, lane] of lanes) {
        const items = entries.get(id) || [];
        const laneContacts = contacts.get(id) || [];
        const assigned = lane.assignments || new Map();
        const sessions = sourceMode ? [] : sessionRows.get(id) || [...new Set(assigned.values())].map(id => ({id}));
        if (sourceMode && !items.length) continue;
        if (sessions.length && retainedSessionDetails.has(id)) {
          buildActivityRow(lane, [...items.filter(item => !assigned.has(item.activity.id)), ...laneContacts]
            .sort(byTime), sessions, priorClips);
          for (const session of sessions) {
            buildActivityRow({id: id + '/' + session.id, label: session.label || session.id,
              kind: 'session', accent: lane.accent}, items.filter(item => assigned.get(item.activity.id) === session.id)
              .sort(byTime), [], priorClips);
          }
        } else {
          const rendered = [...items.filter(item => !covered.has(item.activity.id)),
            ...(groups.get(id) || []), ...laneContacts];
          buildActivityRow(lane, rendered.sort(byTime), sessions, priorClips);
        }
      }
      if (untimed) activities.append(make('p', 'f-source', untimed + ' activities have unknown timing.'));
      layoutActivities();
      if (focusedToggle !== undefined) sessionToggles.get(focusedToggle)?.focus({preventScroll: true});
      if (focusedClip) {
        const sameClip = ({clip}) => clip.dataset.id === focusedClip.dataset.id &&
          clip.dataset.contact === focusedClip.dataset.contact &&
          clip.parentNode.parentNode.dataset.laneId === focusedLane;
        activityClips.find(sameClip)?.clip.focus({preventScroll: true});
      }
    }

    function setPage(pkg, after = null) {
      const {page, total_pages, event_elapsed_ms = {}} = pkg.paging;
      current = {paging: {page, total_pages}};
      displayedPage = page;
      events = (pkg.payload.bundle?.events || []).map(({id}) => ({id, time: event_elapsed_ms[id]}));
      eventIndex = after ? events.findIndex(event => event.id === after) + 1 : 0;
      addStoryPage(pkg);
    }

    function upcomingTime() {
      return events[eventIndex] ? events[eventIndex].time : ranges.get(current.paging.page + 1)?.start_ms;
    }

    function paintPlayhead() {
      const value = previewPosition ?? position;
      const elapsed = positionLabel(value);
      let progress = activityWindow ? 'Evidence elapsed ' : 'Recorded ';
      progress += clock(value) + ' / ' + clock(duration);
      if (activityClock()) {
        const span = clock(activityWindow.end_ms - activityWindow.start_ms);
        progress = elapsed + (insideActivity(value) ? ' / ' + span : ' · ' + span + ' observed');
      }
      control('clock').textContent = timed ? progress : 'Recorded time unavailable';
      handle.setAttribute('aria-valuenow', String(value));
      handle.setAttribute('aria-valuetext', activityWindow ? elapsed : clock(value));
      if (scrub) {
        scrub.value = String(value);
        scrub.setAttribute('aria-valuetext', elapsed);
      }
      const percentage = (fraction(value) * 100) + '%';
      cursor.style.left = percentage;
      handle.style.left = percentage;
    }

    function paintPlaybackStatus() {
      status.textContent = error || (busy ? 'Loading recorded evidence…' : drag?.status ||
        (complete ? 'End of recorded flow' : playing ? 'Reviewing recorded flow' : 'Review paused'));
    }

    function update({scroll = true} = {}) {
      paintPlayhead();
      control('review-clock').textContent = 'Page ' + displayedPage + ' / ' + current.paging.total_pages;
      control('time-mode').textContent = (timed ? (axisMode === 'condensed' ? 'Condensed axis' :
        'Recorded axis · linear elapsed time') : 'Source event order') + ' · ' +
        (laneMode === 'logical' ? 'Logical entities' : 'Source identities');
      control('pacing-note').textContent = timed
        ? (pace?.value === 'smart' ? 'Smart viewing pace · shorter recorded waits and reading holds' : 'Recorded clock') +
          ' · activity clips show loaded evidence'
        : 'Source event order · recorded timestamps unavailable';
      paintPlaybackStatus();
      play.textContent = playing ? 'Ⅱ Pause' : '▶ Recorded playback';
      next.disabled = busy || complete;
      const nextTime = upcomingTime();
      skipIdle.hidden = !Number.isFinite(nextTime) || nextTime - position < 30000;
      skipIdle.disabled = busy;
      if (!skipIdle.hidden) skipIdle.title = 'Jump to the next event · ' + positionLabel(nextTime);
      if (paintedClips !== activityClips || paintedPosition !== position || paintedBeforeStart !== beforeStart) {
        for (const entry of activityClips) {
          const {clip, start, end, interval} = entry;
          const future = beforeStart || position < start;
          const now = !beforeStart && interval && position >= start && position < end;
          if (entry.future !== future) clip.classList.toggle('f-future', future);
          if (entry.now !== now) clip.classList.toggle('f-now', now);
          entry.future = future;
          entry.now = now;
        }
        paintedClips = activityClips;
        paintedPosition = position;
        paintedBeforeStart = beforeStart;
      }
      root?.classList.toggle('f-playing', playing);
      if (selection !== renderedSelection) {
        for (const marker of timeline.querySelectorAll('[data-event-id]')) {
          marker.setAttribute('aria-pressed', String(marker.dataset.eventId === selection));
        }
        renderedSelection = selection;
      }
      if (!reported || reported.elapsedMs !== position || reported.beforeStart !== beforeStart ||
          reported.visitedUntimed !== visitedUntimed || reportedUntimedCount !== visitedUntimed.size ||
          reported.page !== current.paging.page || reported.eventIndex !== eventIndex ||
          reported.playing !== playing) {
        reportedUntimedCount = visitedUntimed.size;
        reported = {elapsedMs: position, beforeStart, visitedUntimed, page: current.paging.page,
          eventIndex, playing};
        onPosition?.(reported);
      }
      if (scroll) followPlayhead();
    }

    function pause() {
      playing = false;
      previous = null;
      cancelAnimationFrame(frame);
      audio?.stop();
    }

    function seekCursor(pkg, value) {
      const id = pkg.paging.target_event_id;
      const time = pkg.paging.event_elapsed_ms?.[id];
      const index = Number.isFinite(time) && time <= value
        ? (pkg.payload.bundle?.events || []).findIndex(event => event.id === id) + 1 : 0;
      return {page: pkg.paging.page, eventIndex: index, package: pkg};
    }

    function showSeekPreview(cursor) {
      if (conversationPreview?.page === cursor?.page &&
          conversationPreview?.eventIndex === cursor?.eventIndex) return;
      conversationPreview = cursor;
      onSeekPreview?.(cursor);
    }

    function navigate(operation, done, preview = null) {
      releaseDrag();
      if (preview === null) showSeekPreview(null);
      pause();
      previewPosition = preview;
      const request = ++generation;
      retryTarget = 0;
      pacing?.reset();
      busy = true;
      error = '';
      update();
      return Promise.resolve().then(operation).then(pkg => {
        if (disposed || request !== generation) return false;
        if (!pkg?.paging) throw new Error('Recording page unavailable.');
        done(pkg);
        complete = false;
        return true;
      }).catch(problem => {
        if (!disposed && request === generation) error = problem.message || 'Unable to load recorded evidence.';
        return false;
      }).finally(() => {
        if (!disposed && request === generation) {
          busy = false;
          previewPosition = null;
          update();
          showSeekPreview(null);
        }
      });
    }

    function openEvent(id, elapsed) {
      return navigate(() => showEvent(id), pkg => {
        setPage(pkg, id);
        const timestamp = elapsed ?? pkg.paging.event_elapsed_ms?.[id];
        beforeStart = false;
        visitedUntimed = new Set(Number.isFinite(timestamp) ? [] : [id]);
        position = Number.isFinite(timestamp) ? Math.max(0, Math.min(duration, timestamp)) : duration;
        selection = id;
      });
    }

    async function seekTo(value, resume = false, scrub = null) {
      value = Math.max(0, Math.min(duration, value));
      const request = generation + 1;
      const succeeded = await navigate(async () => {
        const target = findSeekPage?.(value, scrub?.loaded);
        let prepared = target?.package;
        const pending = scrub?.inFlight;
        if (!prepared && pending && target?.page === pending.page) {
          const fetched = await pending.promise;
          if (disposed || request !== generation) return null;
          prepared = findSeekPage(value, fetched)?.package;
        }
        return seek(value, prepared);
      }, pkg => {
        const id = pkg.paging.target_event_id;
        const timestamp = pkg.paging.event_elapsed_ms?.[id];
        setPage(pkg, Number.isFinite(timestamp) && timestamp <= value ? id : null);
        position = value;
        beforeStart = false;
        visitedUntimed = new Set();
        selection = id;
      }, value);
      if (succeeded && resume && !disposed && request === generation) {
        playing = true;
        frame = requestAnimationFrame(step);
        update();
      }
      return succeeded;
    }

    function rewind() {
      return navigate(() => current.paging.page === initialPage.paging.page ? initialPage :
        loadPage(initialPage.paging.page), pkg => {
        setPage(pkg);
        selection = null;
        position = 0;
        beforeStart = true;
        visitedUntimed = new Set();
      });
    }

    function present(event) {
      eventIndex++;
      beforeStart = false;
      if (!Number.isFinite(event.time)) visitedUntimed.add(event.id);
      selection = event.id;
      highlightEvent?.(event.id);
    }

    async function advance(target, single, request, smart) {
      while (!disposed && request === generation) {
        const event = events[eventIndex];
        if (event) {
          const timestamp = Number.isFinite(event.time) ? event.time : position;
          if (!single && timestamp > target) {
            position = target;
            return;
          }
          position = Math.max(position, timestamp);
          present(event);
          if (single) return;
          if (smart && isConversationEvent?.(event.id)) {
            pacing.holdForReading();
            return;
          }
          continue;
        }
        const page = current.paging.page + 1;
        if (page > current.paging.total_pages) {
          if (single || target >= duration) {
            complete = true;
            pause();
          }
          position = single ? position : target;
          return;
        }
        const start = ranges.get(page)?.start_ms;
        if (!single && Number.isFinite(start) && start > target) {
          position = target;
          return;
        }
        busy = true;
        update();
        const pkg = await loadPage(page);
        if (disposed || request !== generation) return;
        if (pkg?.paging?.page !== page) throw new Error('Recording page unavailable.');
        setPage(pkg);
        previous = null;
        busy = false;
        if (!playing && !single) return;
      }
    }

    async function step(now, single = false) {
      const request = generation;
      const elapsed = previous === null ? 0 : Math.max(0, now - previous);
      previous = now;
      const rate = Number(speed?.value) || 1;
      const smart = Boolean(pacing && pace?.value === 'smart');
      const travel = smart && !single ? pacing.elapsedAfterReading(elapsed) : elapsed;
      if (travel === null) {
        if (playing) frame = requestAnimationFrame(step);
        return;
      }
      const target = Math.max(retryTarget, pacing?.target({position, duration, nextTime: upcomingTime(),
        elapsed: travel, speed: rate, smart}) ?? Math.min(duration, position + travel * rate));
      try {
        await advance(target, single, request, smart);
        if (!disposed && request === generation) retryTarget = 0;
      } catch (problem) {
        if (disposed || request !== generation) return;
        retryTarget = target;
        error = (problem.message || 'Unable to load recorded evidence.') + ' Use Play or Next event to retry.';
        pause();
      }
      if (disposed || request !== generation) return;
      busy = false;
      update();
      if (playing && !single) frame = requestAnimationFrame(step);
    }

    function layoutCaptions() {
      const tracks = new Map();
      for (const entry of activityClips) {
        const track = entry.clip.parentNode;
        if (!tracks.has(track)) tracks.set(track, []);
        tracks.get(track).push(entry);
      }
      for (const [track, entries] of tracks) {
        const width = track.clientWidth;
        if (!width) continue;
        const levels = new Map();
        for (const entry of entries) {
          const level = entry.clip.dataset.level;
          if (!levels.has(level)) levels.set(level, []);
          levels.get(level).push(entry);
        }
        for (const level of levels.values()) {
          const xs = level.map(({displayFraction}) => displayFraction * width);
          for (const [index, {clip, displayFraction, caption}] of level.entries()) {
            if (!caption) continue;
            const atEnd = displayFraction > .8;
            const x = xs[index];
            const gap = atEnd ? x - (xs[index - 1] ?? 0) : (xs[index + 1] ?? width) - x;
            const marked = clip.classList.contains('f-story-marked');
            const available = marked ? (atEnd ? x : width - x) - 42 : gap - 18;
            caption.style.maxWidth = Math.max(0, Math.min(marked ? 260 : 120, available)) + 'px';
            clip.dataset.captionCrowded = String(gap < 56);
          }
        }
      }
    }

    function layoutActivities() {
      layoutCaptions();
      onRelationshipLayout?.({timeline, clips: activityClips, fraction});
    }

    function layoutTimeline() {
      renderAxis();
      if (coverage) {
        coverage.layout();
        cursorTrack.style.top = activities.offsetTop + 'px';
      }
      layoutActivities();
    }

    function setHorizontalScroll(left) {
      host.scrollLeft = left;
      lastScrollLeft = host.scrollLeft;
    }

    function setFollow(value) {
      follow = value;
      followButton.setAttribute('aria-pressed', String(follow));
    }

    function followPlayhead(force = false) {
      if (!follow || previewPosition !== null || zoom === 1 || !host.clientWidth ||
          (!playing && !force)) return;
      const track = ruler.getBoundingClientRect();
      const viewport = host.getBoundingClientRect();
      const offset = track.left - viewport.left + track.width * fraction(position);
      if (force || offset < 24 || offset > viewport.width * .8) {
        setHorizontalScroll(host.scrollLeft + offset - viewport.width * .45);
      }
    }

    function setZoom(value) {
      const view = host.clientWidth ? host.getBoundingClientRect() : null;
      const previousTrack = view && ruler.getBoundingClientRect();
      const center = previousTrack && Math.max(0, Math.min(1,
        (view.left + view.width / 2 - previousTrack.left) / (previousTrack.width || 1)));
      zoom = value;
      timeline.style.width = (zoom * 100) + '%';
      if (zoom === 1) setHorizontalScroll(0);
      else if (previousTrack) {
        const anchorPlayhead = playing && follow && timed;
        const anchor = anchorPlayhead ? fraction(position) : center;
        const offset = anchorPlayhead ? previousTrack.left + previousTrack.width * anchor - view.left : view.width / 2;
        const track = ruler.getBoundingClientRect();
        setHorizontalScroll(host.scrollLeft + track.left + track.width * anchor - view.left - offset);
      }
      lanes.dataset.zoom = String(zoom);
      zoomLevel.textContent = zoom === 1 ? 'Fit' : zoom + '×';
      zoomOut.disabled = zoom <= 1;
      zoomIn.disabled = zoom >= 32;
      layoutTimeline();
      update();
    }

    function previewPointer(event) {
      const track = ruler.getBoundingClientRect();
      const share = Math.max(0, Math.min(1, (event.clientX - track.left) / Math.max(1, track.width)));
      previewPosition = recordedAt(share * displayDuration());
      paintPlayhead();
    }

    function updateDragConversation(session) {
      if (!findSeekPage || !onSeekPreview) return;
      const target = findSeekPage(previewPosition, session.loaded);
      if (target?.package) {
        clearTimeout(session.timer);
        session.timer = null;
        session.status = '';
        paintPlaybackStatus();
        showSeekPreview(seekCursor(target.package, previewPosition));
        return;
      }
      const failed = session.failedPages.has(target?.page);
      session.status = failed ? 'Conversation preview unavailable · release to retry' :
        target?.page && loadSeekPage ? 'Loading conversation preview…' : '';
      paintPlaybackStatus();
      if (failed) showSeekPreview(null);
      if (!target?.page || !loadSeekPage || session.timer !== null ||
          session.inFlight || failed) return;
      // Coalesce rapid moves and keep one speculative request in flight.
      session.timer = setTimeout(() => {
        session.timer = null;
        if (drag !== session) return;
        const value = previewPosition;
        const latest = findSeekPage(value, session.loaded);
        if (latest?.package || !latest?.page || session.failedPages.has(latest.page)) {
          updateDragConversation(session);
          return;
        }
        const promise = Promise.resolve().then(() => loadSeekPage(value)).catch(() => null);
        session.inFlight = {page: latest.page, promise};
        void promise.then(pkg => {
          if (drag !== session) return;
          session.inFlight = null;
          if (pkg?.paging?.page === latest.page) session.loaded = pkg;
          else session.failedPages.add(latest.page);
          queueDragConversation(session);
        });
      }, 60);
    }

    function queueDragConversation(session) {
      if (!findSeekPage || !onSeekPreview || session.frame) return;
      session.frame = requestAnimationFrame(() => {
        session.frame = 0;
        if (drag === session) updateDragConversation(session);
      });
    }

    function releaseDrag() {
      if (!drag) return;
      const {pointerId} = drag;
      clearTimeout(drag.timer);
      if (drag.frame) cancelAnimationFrame(drag.frame);
      drag = null;
      root?.classList.toggle('f-story-dragging', false);
      if (host.hasPointerCapture(pointerId)) host.releasePointerCapture(pointerId);
    }

    function finishDrag(event) {
      if (drag?.pointerId !== event.pointerId) return;
      if (event.type === 'pointerup') previewPointer(event);
      return seekTo(previewPosition, drag.resume, drag);
    }

    listen(host, 'pointerdown', event => {
      if (duration === 0 || busy || drag || event.button !== 0 ||
          ![ruler, handle, cursor].includes(event.target)) return;
      event.preventDefault();
      error = '';
      drag = {pointerId: event.pointerId, resume: playing, frame: 0, timer: null, status: '',
        inFlight: null, loaded: null, failedPages: new Set()};
      pause();
      root?.classList.toggle('f-story-dragging', true);
      host.setPointerCapture(event.pointerId);
      handle.focus({preventScroll: true});
      previewPointer(event);
      update();
      queueDragConversation(drag);
    });
    listen(host, 'pointermove', event => {
      if (drag?.pointerId !== event.pointerId) return;
      event.preventDefault();
      previewPointer(event);
      queueDragConversation(drag);
    });
    for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) listen(host, name, finishDrag);
    listen(handle, 'keydown', event => {
      if (duration === 0 || drag) return;
      const value = previewPosition ?? position;
      const step = event.shiftKey ? 10000 : 1000;
      const next = {ArrowLeft: value - step, ArrowDown: value - step,
        ArrowRight: value + step, ArrowUp: value + step, Home: 0, End: duration}[event.key];
      if (next === undefined) return;
      event.preventDefault();
      event.stopPropagation();
      return seekTo(next, playing);
    });
    if (scrub) {
      listen(scrub, 'pointerdown', () => {
        pause();
        update();
      });
      listen(scrub, 'input', () => {
        previewPosition = Number(scrub.value);
        paintPlayhead();
      });
      listen(scrub, 'change', () => seekTo(Number(scrub.value)));
    }
    listen(play, 'click', async () => {
      if (playing) {
        pause();
        update();
        return;
      }
      if (busy || drag) return;
      audio?.start();
      if (complete && !await rewind()) return;
      if (disposed) return;
      error = '';
      setFollow(true);
      playing = true;
      previous = null;
      frame = requestAnimationFrame(step);
      update();
    });
    listen(next, 'click', () => {
      if (busy || drag) return;
      pause();
      pacing?.reset();
      audio?.start();
      error = '';
      step(null, true);
    });
    listen(skipIdle, 'click', async () => {
      if (busy || drag) return;
      const resume = playing;
      pacing?.reset();
      const request = generation;
      pause();
      audio?.start();
      error = '';
      await step(null, true);
      if (resume && generation === request && !disposed && !complete && !error) {
        playing = true;
        previous = null;
        frame = requestAnimationFrame(step);
        update();
      }
    });
    listen(restart, 'click', rewind);
    listen(zoomIn, 'click', () => setZoom(Math.min(32, zoom * 2)));
    listen(zoomOut, 'click', () => setZoom(Math.max(1, zoom / 2)));
    listen(zoomReset, 'click', () => setZoom(1));
    listen(host, 'wheel', event => {
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault();
        setZoom(event.deltaY < 0 ? Math.min(32, zoom * 2) : Math.max(1, zoom / 2));
      } else if (event.deltaX || event.shiftKey) setFollow(false);
    });
    listen(host, 'keydown', event => {
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') setFollow(false);
    });
    listen(host, 'scroll', () => {
      if (Math.abs(host.scrollLeft - lastScrollLeft) < .5) return;
      lastScrollLeft = host.scrollLeft;
      setFollow(false);
    });
    listen(followButton, 'click', () => {
      setFollow(!follow);
      followPlayhead(true);
    });
    const heading = host.closest?.('#tf-flow')?.querySelector('.f-story-heading');
    function addModes(name, choices, enabled, getMode, setMode, label) {
      if (!heading) return;
      const group = make('div', 'f-story-' + name + '-modes');
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', label);
      const buttons = [];
      for (const [mode, title] of choices) {
        const button = make('button', '', title);
        button.id = 'story-' + (name === 'lane' ? 'lanes' : name) + '-' + mode;
        button.type = 'button';
        button.disabled = !enabled(mode);
        button.setAttribute('aria-controls', 'story-viewport');
        button.setAttribute('aria-pressed', String(getMode() === mode));
        listen(button, 'click', () => {
          if (getMode() === mode) return;
          setMode(mode);
          for (const [value, choice] of buttons) choice.setAttribute('aria-pressed', String(value === mode));
          renderMarkers();
          renderActivities(true);
          layoutTimeline();
          update();
        });
        buttons.push([mode, button]);
        group.append(button);
      }
      heading.append(group);
      changes.push(() => group.remove());
    }
    addModes('lane', [['logical', 'Logical entities'], ['source', 'Source identities']],
      mode => mode === 'logical' || Boolean(overview.source_lanes?.length), () => laneMode, mode => {
        laneMode = mode;
        lanes.dataset.laneMode = mode;
      }, 'Storyline lane grouping');
    addModes('axis', [['condensed', 'Condensed'], ['recorded', 'Recorded']],
      mode => mode === 'recorded' || Boolean(segments.length && condensed.display_duration_ms > 0), () => axisMode, mode => {
        axisMode = mode;
        lanes.dataset.axisMode = mode;
        onClockModeChange?.(mode);
      }, 'Storyline time axis');
    setFollow(follow);
    setPage(initialPage);
    initialPage = {paging: {...current.paging,
      event_elapsed_ms: Object.fromEntries(events.map(({id, time}) => [id, time]))},
      payload: {bundle: {events: events.map(({id}) => ({id}))}}};
    renderMarkers();
    setZoom(Math.max(1, Math.min(32, Number(preferences.storyZoom) || 1)));
    if (typeof ResizeObserver !== 'undefined') {
      const observer = new ResizeObserver(layoutTimeline);
      observer.observe(timeline);
      changes.push(() => observer.disconnect());
    }
    return {
      selectEvent: openEvent,
      setTextMode(mode) {
        textMode = mode;
        for (const section of suggestedRows) section.hidden = mode !== 'explained';
      },
      addStoryPage(pkg) {
        if (addStoryPage(pkg)) update({scroll: false});
      },
      showPage(pkg) {
        if (disposed) return;
        displayedPage = pkg.paging.page;
        addStoryPage(pkg);
        update({scroll: false});
      },
      dispose() {
        disposed = true;
        generation++;
        releaseDrag();
        showSeekPreview(null);
        pause();
        changes.forEach(restore => restore());
      }
    };
  }

  window.mountPagedTimeline = mountPagedTimeline;
}());
