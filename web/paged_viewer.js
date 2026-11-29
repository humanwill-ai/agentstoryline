'use strict';
(() => {
  const pageCacheLimit = 3;
  const count = value => new Intl.NumberFormat().format(value);
  const elapsed = value => Number.isFinite(value) ? (value / 1000).toFixed(3) + 's' : 'Time unavailable';

  function durationClock(ms) {
    const seconds = Math.floor(ms / 1000);
    return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map(value => String(value).padStart(2, '0')).join(':');
  }

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function button(label, action, className) {
    const element = node('button', label, className);
    element.type = 'button';
    element.onclick = action;
    return element;
  }

  function section(label, value) {
    const group = node('section');
    group.append(node('div', label, 'f-source'));
    group.append(node('pre', typeof value === 'string' ? value : JSON.stringify(value, null, 2)));
    return group;
  }

  function mountPagedViewer({initialPage, exactEvent, downloadSource, renderAvatar, displayName, displayRole,
    listParticipants, explanationMode, formatExplanation, deriveChatEntities, compactChatVisible,
    compactChatEntries, markClip, preferences, displayClock}) {
    const byId = id => document.getElementById(id);
    const root = byId('tf-flow');
    const {paging, payload} = initialPage;
    const {summary, total_pages: totalPages, total_events: totalEvents} = paging;
    const activityWindow = summary.activity_window;
    let clockMode = preferences?.storyAxisMode === 'recorded' || !summary.story_axis?.display_duration_ms ? 'recorded' : 'condensed';
    function eventTime(time) {
      if (!Number.isFinite(time) || !activityWindow || !displayClock) return elapsed(time);
      if (clockMode === 'recorded') return 'Evidence elapsed ' + durationClock(time);
      const label = displayClock(activityWindow, time, durationClock);
      return time >= activityWindow.start_ms && time <= activityWindow.end_ms ? 'Activity elapsed ' + label : label;
    }
    const timedPages = (summary.page_ranges || []).filter(range => Number.isFinite(range.end_ms));
    const manifest = payload.bundle.manifest;
    const compact = manifest.extensions?.native_source_evidence;
    const board = byId('board');
    const detail = byId('detail');
    const detailBody = byId('detail-body');
    const controls = node('div', undefined, 'f-page-controls');
    const indicator = node('output', undefined, 'f-page-indicator');
    const pageStatus = node('span', undefined, 'f-source f-page-status');
    const stream = node('div', undefined, 'f-page-stream');
    const conversation = node('section', undefined, 'f-panel f-page-conversation');
    const chatStream = node('div', undefined, 'f-stream f-page-chat-stream');
    const chatItems = node('div');
    const chatEmpty = node('p', 'Start playback or step to the next event to reveal messages.', 'f-empty');
    const previous = button('Previous page', () => navigate(activePage - 1));
    const next = button('Load next page', () => navigate(activePage + 1, {edge: true}));
    const pages = new Map();
    const rows = new Map();
    const requests = new Map();
    const controller = new AbortController();
    let activePage = paging.page;
    let selected = null;
    const initialAnnotations = new Map((payload.explanations?.annotations || []).map(item => [item.message_id, item]));
    let textMode = explanationMode?.(preferences?.textMode, payload.flow.messages || [], initialAnnotations) || 'original';
    let chatMode = preferences?.chatMode === 'full' ? 'full' : 'compact';
    let view = 'chat';
    let chatFollow = true;
    let chatPage = activePage;
    let chatEventCount = 0;
    let playbackCursor = {page: activePage, eventIndex: 0, beforeStart: true};
    let previewing = false;
    let chatWindow = '';
    let chatHasMessages = false;
    let chatArrival = false;
    let highlighted = null;
    let pending = 0;
    let navigation = 0;
    let frame = 0;
    let timeline;
    let scrollDestination;
    let disposed = false;

    root.classList.add('f-paged');
    root.classList.toggle('f-compact', chatMode === 'compact');
    byId('title').textContent = payload.flow.title || 'Recorded flow';
    byId('identity').textContent = manifest.run_id;
    const participants = summary.participants || {};
    const nameOf = displayName || (actor => actor?.display_name || actor?.name || 'Recorded source');
    const roleOf = displayRole || (actor => actor?.display_role || actor?.role || 'Recorded message');
    const avatar = renderAvatar || (actor => {
      const badge = node('span', nameOf(actor).slice(0, 1), 'f-avatar');
      badge.dataset.avatar = actor?.avatar_kind || actor?.role || 'records';
      badge.title = nameOf(actor);
      return badge;
    });
    const identities = summary.participant_entities ?? listParticipants?.(payload.flow) ??
      [...(participants.coordinators || []), ...(participants.workers || []), ...(participants.agents || [])];
    for (const actor of identities) {
      const chip = node('span', undefined, 'f-participant');
      chip.title = roleOf(actor);
      chip.append(avatar(actor), node('span', nameOf(actor)));
      if (actor.display_model_basis === 'caller_declared_profile') chip.append(node('small', 'Declared', 'f-declared'));
      byId('participants').append(chip);
    }
    const sessions = participants.worker_intent_sessions ?? participants.session_count ??
      manifest.source?.collection?.sessions?.length;
    const workers = participants.recorded_worker_slots ?? participants.worker_count ?? participants.workers?.length ?? 0;
    const stats = [
      [totalEvents, 'event'],
      [summary.counts?.findings ?? summary.findings?.length ?? 0, 'finding'],
      [workers, participants.recorded_worker_slots === undefined ? 'worker' : 'recorded worker slot'],
      [sessions, participants.worker_intent_sessions === undefined ? 'session' : 'intent session'],
    ];
    for (const [value, label] of stats) {
      if (!Number.isFinite(value)) continue;
      byId('participants').append(node('span', count(value) + ' ' + label + (value === 1 ? '' : 's'), 'f-participant-coverage'));
    }
    byId('run-time').textContent = activityWindow
      ? 'Observed activity · ' + durationClock(activityWindow.end_ms - activityWindow.start_ms) : Number.isFinite(summary.duration_ms)
      ? 'Recorded duration · ' + durationClock(summary.duration_ms)
      : 'Recorded duration unavailable';
    byId('run-time').title = activityWindow
      ? 'First to last recorded model or tool action. Full evidence span ' + durationClock(summary.duration_ms) + '.'
      : summary.origin_timestamp || '';
    byId('counter').textContent = count(totalEvents) + ' events in recording';
    const layoutLabel = root.querySelector('.f-layoutbar > span');
    for (const element of root.querySelectorAll('#improve-descriptions, #explanation-coverage')) {
      element.hidden = true;
    }
    const audio = window.mountPagedChatAudio?.({
      button: byId('sound'),
      enabled: preferences?.sound ?? Boolean(payload.notification_sound),
      wav: payload.notification_sound,
    });
    const relationships = window.mountPagedRelationships?.({
      root, summary, node, button, section, open, selectEvent, clearSelection,
    });

    controls.setAttribute('role', 'group');
    controls.setAttribute('aria-label', 'Event pages');
    indicator.setAttribute('aria-live', 'polite');
    pageStatus.setAttribute('role', 'status');
    controls.append(indicator, previous, next, pageStatus);
    stream.setAttribute('role', 'region');
    stream.setAttribute('aria-label', 'Recorded events');
    stream.tabIndex = 0;
    const chatHead = node('div', undefined, 'f-panel-head');
    const chatHeading = node('div');
    chatHeading.append(node('h2', 'Recorded conversation'));
    const latest = button('↓ Latest', () => {
      chatFollow = true;
      chatStream.scrollTop = chatStream.scrollHeight;
    }, 'f-latest');
    chatHead.append(avatar(), chatHeading, latest);
    chatStream.setAttribute('role', 'region');
    chatStream.setAttribute('aria-label', 'Recorded conversation playback');
    chatStream.tabIndex = 0;
    chatStream.append(chatEmpty, chatItems);
    conversation.append(chatHead, chatStream);
    board.append(controls, stream, conversation);
    chatStream.onscroll = () => {
      if (conversation.hidden) return;
      chatFollow = chatStream.scrollHeight - chatStream.clientHeight - chatStream.scrollTop < 45;
    };
    const chatLayout = window.mountPagedChatLayout?.({
      root, board, avatar, nameOf, roleOf, preferences,
      onChange: () => renderConversation(true),
    });

    const viewControls = [...root.querySelectorAll('[data-view]')];
    const eventView = button('Events', () => setView('events'));
    eventView.dataset.view = 'events';
    viewControls[0]?.parentElement.append(eventView);
    viewControls.push(eventView);
    for (const control of viewControls) control.onclick = () => setView(control.dataset.view);
    for (const control of root.querySelectorAll('[data-chat-mode]')) {
      control.setAttribute('aria-pressed', String(control.dataset.chatMode === chatMode));
      control.onclick = () => {
        chatMode = control.dataset.chatMode;
        root.classList.toggle('f-compact', chatMode === 'compact');
        for (const choice of root.querySelectorAll('[data-chat-mode]')) {
          choice.setAttribute('aria-pressed', String(choice === control));
        }
        renderConversation(true);
      };
    }

    function setView(mode) {
      const wasEvents = view === 'events';
      view = mode;
      const showEvents = mode === 'events';
      controls.hidden = stream.hidden = !showEvents;
      conversation.hidden = showEvents || Boolean(chatLayout?.multi && chatHasMessages);
      chatLayout?.setHidden(showEvents);
      const detailMode = root.querySelector('.f-chat-mode');
      if (detailMode) detailMode.hidden = showEvents;
      root.classList.toggle('f-terminal', mode === 'terminal');
      if (layoutLabel) layoutLabel.textContent = showEvents ? 'Recorded events' : 'Conversation';
      for (const control of viewControls) control.setAttribute('aria-pressed', String(control.dataset.view === mode));
      if (showEvents && !wasEvents) {
        const anchor = rows.get(selected || highlighted)?.element || pages.get(activePage)?.element;
        if (anchor) scrollIntoStream(anchor);
        scrollDestination = stream.scrollTop;
      }
      if (!showEvents && wasEvents && chatFollow) chatStream.scrollTop = chatStream.scrollHeight;
    }
    setView('chat');

    function paintControls() {
      const info = pages.get(activePage)?.package.paging;
      if (!info) return;
      indicator.textContent = 'Page ' + count(activePage) + ' of ' + count(totalPages) +
        ' · Events ' + count(info.start_index) + '–' + count(info.end_index) + ' of ' + count(totalEvents);
      previous.disabled = activePage <= 1 || pending > 0;
      next.disabled = activePage >= totalPages || pending > 0;
      next.textContent = pages.has(activePage + 1) ? 'Next page' : 'Load next page';
    }

    function open(title) {
      byId('detail-title').textContent = title;
      detailBody.replaceChildren();
      detail.hidden = false;
      root.classList.add('f-has-detail');
      return detailBody;
    }

    function clearSelection() {
      if (selected) rows.get(selected)?.element.setAttribute('aria-pressed', 'false');
      if (selected) rows.get(selected)?.chatButton?.classList.remove('f-selected');
      selected = null;
    }

    byId('close').onclick = () => {
      const row = rows.get(selected);
      const eventButton = view === 'events' ? row?.element : row?.chatButton;
      detail.hidden = true;
      detailBody.replaceChildren();
      root.classList.remove('f-has-detail');
      clearSelection();
      relationships?.clearSelection();
      eventButton?.focus({preventScroll: true});
    };

    function showDetails(id) {
      const row = rows.get(id);
      if (!row) return;
      const {event, message, explanation, evidence, time, actor} = row;
      clearSelection();
      relationships?.clearSelection();
      selected = id;
      row.element.setAttribute('aria-pressed', 'true');
      row.chatButton?.classList.add('f-selected');
      const box = open(message?.title || event.kind || id);
      const content = node('div');
      box.append(content);
      if (actor) {
        const identity = node('div', undefined, 'f-detail-identity');
        identity.append(avatar(actor), node('span', nameOf(actor) + ' · ' + roleOf(actor)));
        content.append(identity);
      }
      const evidenceTime = activityWindow && event.timestamp ? event.timestamp : elapsed(time);
      content.append(node('p', [id, event.kind, evidenceTime].filter(Boolean).join(' · '), 'f-source'));
      if (message?.text) content.append(section('Recorded message', message.text));
      if (message?.parameters_text || message?.parameters != null) {
        content.append(section('Parameters', message.parameters_text || message.parameters));
      }
      if (explanation?.text) {
        const label = explanation.provenance?.method || explanation.provenance?.kind || explanation.method;
        content.append(section(label ? 'Description · ' + label : 'Description', explanation.text));
      }
      for (const entry of message?.milestones || []) content.append(section('Milestone · ' + (entry.provenance || 'recorded'), entry));
      for (const entry of explanation?.milestones || []) content.append(section('Suggested milestone', entry));
      for (const tag of message?.semantic_tags || []) content.append(section('Evidence annotation · ' + tag.kind, tag));
      const refs = new Map();
      if (event.parent_id) refs.set(event.parent_id, 'Parent');
      for (const ref of message?.event_ids || []) refs.set(ref, 'Original evidence');
      for (const ref of event.evidence_refs || []) refs.set(ref, 'Evidence');
      for (const dependency of event.dependencies || []) refs.set(dependency.event_id, 'Dependency · ' + dependency.provenance);
      for (const [ref, label] of refs) {
        if (typeof ref === 'string' && ref !== id) content.append(button(label + ' → ' + ref, () => selectEvent(ref), 'f-reference'));
      }
      relationships?.appendEventLinks(content, id);
      const otherActionEvent = row.chatAction?.find(candidate => candidate !== row);
      if (otherActionEvent) {
        const related = otherActionEvent.message.kind === 'tool.start' ? 'Invocation evidence' : 'Result evidence';
        content.append(button(related + ' → ' + otherActionEvent.event.id,
          () => showDetails(otherActionEvent.event.id), 'f-reference'));
      }
      if (!compact) {
        content.append(section('Exact original event', evidence?.event ?? event));
        return;
      }
      content.append(section('Source event preview', event));
      if (!exactEvent) return;
      const revealStatus = node('span', undefined, 'f-source');
      revealStatus.setAttribute('role', 'status');
      const reveal = button('Load exact event', async () => {
        reveal.disabled = true;
        revealStatus.textContent = 'Loading exact event…';
        try {
          const exact = await exactEvent(id);
          if (!content.isConnected) return;
          revealStatus.textContent = exact.length > 65536 ? 'First 65,536 characters shown.' : 'Exact normalized event from local evidence.';
          const exactSection = section('Exact original event', exact.slice(0, 65536));
          const download = button('Download exact event', () => {
            const link = node('a');
            const url = URL.createObjectURL(new Blob([exact], {type: 'application/json'}));
            link.href = url;
            link.download = 'event.jsonl';
            link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
          });
          content.append(exactSection, download);
        } catch (error) {
          if (!content.isConnected) return;
          revealStatus.textContent = error.message;
          reveal.disabled = false;
        }
      });
      content.append(reveal, revealStatus);
    }

    function highlightEvent(id) {
      if (highlighted) rows.get(highlighted)?.element.classList.remove('f-page-playing');
      highlighted = id;
      const row = rows.get(id);
      if (isChatMessage(row)) chatArrival = true;
      const element = row?.element;
      if (!element) return;
      element.classList.add('f-page-playing');
      if (view !== 'events' || byId('story-follow')?.getAttribute('aria-pressed') === 'false') return;
      const viewport = stream.getBoundingClientRect();
      const bounds = element.getBoundingClientRect();
      if (bounds.top < viewport.top || bounds.bottom > viewport.bottom) {
        scrollIntoStream(element, Math.min(48, stream.clientHeight / 4));
        scrollDestination = stream.scrollTop;
      }
    }

    function makeRow(event, data, offset, messages, annotations, actors) {
      const time = data.paging.event_elapsed_ms?.[event.id];
      const message = messages.get(event.id);
      const explanation = annotations.get(message?.id) || message?.description;
      const actor = actors.get(message?.actor_id);
      const label = message?.title || event.tool || event.kind || event.id;
      const element = button(undefined, () => showDetails(event.id), 'f-page-event');
      element.dataset.eventId = event.id;
      element.setAttribute('aria-pressed', 'false');
      const stamp = node('span', count(data.paging.start_index + offset), 'f-page-number');
      const heading = node('span', label, 'f-page-event-title');
      const meta = [event.kind, actor?.display_name || actor?.name, Number.isFinite(time) ? event.timestamp || elapsed(time) : 'Time unavailable'];
      const tags = message?.semantic_tags || [];
      const description = node('span', undefined, 'f-page-event-description');
      description.append(heading, node('span', meta.filter(Boolean).join(' · '), 'f-source'));
      const preview = node('span', '', 'f-page-preview');
      description.append(preview);
      if (tags.some(tag => tag.kind === 'finding')) description.append(node('span', 'Recorded finding', 'f-page-finding'));
      element.append(stamp, description);
      const row = {element, event, message, explanation, actor,
        evidence: data.payload.evidence_text?.[event.id], time, label, preview};
      rows.set(event.id, row);
      renderPreview(row);
      return element;
    }

    function renderPreview({message, explanation, label, preview}) {
      const explained = textMode === 'explained' && explanation?.text;
      const text = explained || message?.compact_text || message?.text;
      preview.hidden = typeof text !== 'string' || text === label;
      if (!preview.hidden) preview.textContent = (explained ? 'Description · ' : '') + text.slice(0, 180) +
        (text.length > 180 ? '…' : '');
    }

    function makeChatMessage(row) {
      const {message, explanation, actor, entity, event} = row;
      const speaker = chatMode === 'compact' ? entity || actor : actor;
      const kind = message.kind === 'parameters' ? 'parameters' :
        ['tool.start', 'tool'].includes(message.kind) ? 'tool' :
        ['tool.end', 'output'].includes(message.kind) ? 'output' :
        ['prompt', 'task.input', 'model.request'].includes(message.kind) || actor?.role === 'user' ? 'prompt' : 'message';
      const element = node('div', undefined, 'f-message-row');
      element.dataset.kind = kind;
      element.dataset.eventId = event.id;
      const bubble = button(undefined, () => showDetails(event.id), 'f-message');
      row.chatButton = bubble;
      bubble.dataset.kind = kind;
      bubble.title = message.title || message.kind;
      bubble.classList.toggle('f-selected', selected === event.id);
      if (kind !== 'parameters') element.append(avatar(speaker));
      const role = {
        'tool.start': 'Tool call', 'tool.end': 'Tool result', 'model.request': 'Model request',
        'model.response': 'Model response', 'task.input': 'Task input', parameters: 'Parameters',
      }[message.kind] || roleOf(speaker);
      bubble.append(node('span', nameOf(speaker) + ' · ' + role, 'f-meta'));
      const description = textMode === 'explained' &&
        (formatExplanation?.(message, row.annotations) || explanation);
      if (description?.text) {
        bubble.append(node('small', description.label || 'Description', 'f-explanation-label'));
      }
      const body = description?.text || (chatMode === 'compact' && message.compact_text) ||
        message.text || message.title || message.kind;
      const limit = chatMode === 'compact' ? 420 : 1200;
      bubble.append(node('span', body.length > limit ? body.slice(0, limit) + '… · Inspect full evidence' : body, 'f-body'));
      if (chatMode === 'full' && (message.parameters_text || message.parameters != null)) {
        const parameters = node('span', undefined, 'f-inline-parameters');
        const value = message.parameters_text || JSON.stringify(message.parameters);
        parameters.append(node('span', 'Parameters · inspect full evidence', 'f-meta'),
          node('span', value.length > 420 ? value.slice(0, 420) + '…' : value, 'f-body'));
        bubble.append(parameters);
      }
      appendChatTags(bubble, [row]);
      appendChatStamp(bubble, [row]);
      element.append(bubble);
      return element;
    }

    function appendChatTags(bubble, sourceRows) {
      const tags = node('span', undefined, 'f-semantic-tags');
      const seen = new Set();
      for (const row of sourceRows) {
        for (const tag of row.message.semantic_tags || []) {
          if (!['finding', 'danger', 'success'].includes(tag.kind)) continue;
          const key = JSON.stringify([tag.kind, tag.label, tag.basis]);
          if (seen.has(key)) continue;
          seen.add(key);
          if (tag.kind === 'danger') bubble.dataset.phase = 'exploitation';
          if (tag.kind === 'success') bubble.dataset.outcome = 'success';
          const label = {
            finding: '⚠ Recorded finding', danger: '⚠ Danger', success: '💡 Recorded outcome',
          }[tag.kind];
          const badge = node('span', [label, tag.label].filter(Boolean).join(' · '),
            'f-semantic-tag f-tag-' + tag.kind);
          badge.title = tag.basis || '';
          tags.append(badge);
        }
      }
      if (seen.size) bubble.append(tags);
    }

    function appendChatStamp(bubble, sourceRows) {
      const recorded = row => Number.isFinite(row.time) ? row.message.timestamp || row.event.timestamp : null;
      const stamp = row => {
        const original = recorded(row);
        return original?.match(/T(\d{2}:\d{2}:\d{2})/)?.[1] || original || elapsed(row.time);
      };
      const first = sourceRows[0];
      const last = sourceRows.at(-1);
      const clock = node('time', first === last ? stamp(first) : stamp(first) + ' → ' + stamp(last), 'f-message-foot');
      const exact = recorded(first);
      if (exact) clock.dateTime = exact;
      clock.title = sourceRows.map(row => recorded(row) || elapsed(row.time)).join(' → ');
      bubble.append(clock);
    }

    function makeChatAction(action) {
      const first = action[0];
      const last = action.at(-1);
      const {message} = last;
      const actor = first.owner || first.entity || first.actor;
      const proposal = first.message.execution_status === 'proposal_only_not_execution';
      const state = message.kind === 'tool.end' ? 'result' : proposal ? 'proposal' : 'invocation';
      const element = node('div', undefined, 'f-message-row f-action-row');
      element.dataset.kind = 'tool';
      const bubble = button(undefined, () => showDetails(last.event.id), 'f-message f-action');
      bubble.dataset.kind = 'tool';
      bubble.dataset.state = state;
      bubble.classList.toggle('f-selected', action.some(row => row.event.id === selected));
      for (const row of action) {
        row.chatButton = bubble;
        row.chatAction = action;
      }
      bubble.append(node('span', nameOf(actor), 'f-meta'),
        node('span', first.message.action_label || first.message.title || 'Tool action', 'f-action-label'),
        node('span', {result:'Result recorded', proposal:'Proposal recorded', invocation:'Invocation recorded'}[state], 'f-action-state'));
      if (first.target && first.target.id !== actor?.id) bubble.append(node('span', nameOf(first.target), 'f-action-target'));
      const description = textMode === 'explained' && (formatExplanation?.(message, last.annotations) || last.explanation);
      if (description?.text) bubble.append(node('small', description.label || 'Description', 'f-explanation-label'));
      const summary = description?.text || message.compact_text || message.text;
      if (summary) bubble.append(node('span', summary.length > 220 ? summary.slice(0, 220) + '…' : summary, 'f-body'));
      appendChatTags(bubble, action);
      bubble.append(node('span', 'Inspect parameters, output and evidence', 'f-action-inspect'));
      appendChatStamp(bubble, action);
      element.append(avatar(actor), bubble);
      return element;
    }

    function isChatMessage(row) {
      return Boolean(row?.message && !(textMode === 'explained' && row.message.bookkeeping === true) &&
        !(chatMode === 'compact' && compactChatVisible && !compactChatVisible(row.message)));
    }

    function renderConversation(reset = false) {
      let first = chatPage;
      while (pages.has(first - 1)) first--;
      const windowKey = first + ':' + chatPage;
      const rebuild = reset || chatWindow !== windowKey || chatEventCount < (pages.get(chatPage)?.chatCursor ?? 0);
      const wasFollowing = chatFollow;
      const previousTop = chatStream.scrollTop;
      if (rebuild) {
        chatWindow = windowKey;
        chatItems.replaceChildren();
        chatLayout?.reset();
      }
      let visible = false;
      for (let page = first; page <= chatPage; page++) {
        const entry = pages.get(page);
        if (!entry) continue;
        const count = page === chatPage ? chatEventCount : entry.rows.length;
        if (rebuild) {
          for (const row of entry.rows) {
            row.chatButton = null;
            row.chatAction = null;
          }
          entry.chat.replaceChildren();
          entry.chatCursor = 0;
          entry.chatVisibleCount = 0;
          entry.actionCards.clear();
        }
        if (rebuild && !chatLayout?.multi) chatItems.append(entry.chat);
        const fragment = document.createDocumentFragment();
        const append = (entity, element) => {
          if (chatLayout?.multi) chatLayout.append(entity, element);
          else fragment.append(element);
        };
        for (; entry.chatCursor < count; entry.chatCursor++) {
          const row = entry.rows[entry.chatCursor];
          if (!isChatMessage(row)) continue;
          const actionId = chatMode === 'compact' && entry.actionIds.get(row.message.id);
          if (actionId) {
            const card = entry.actionCards.get(actionId);
            if (card) {
              card.rows.push(row);
              const updated = makeChatAction(card.rows);
              const hadFocus = card.element.contains(document.activeElement);
              card.element.replaceWith(updated);
              if (hadFocus) row.chatButton.focus({preventScroll: true});
              card.element = updated;
              continue;
            }
            const actionRows = [row];
            const element = makeChatAction(actionRows);
            entry.actionCards.set(actionId, {element, rows: actionRows});
            append(row.owner || row.entity || row.actor, element);
          } else {
            const owner = chatMode === 'compact' && ['tool.start', 'tool.end'].includes(row.message.kind)
              ? row.owner : null;
            append(owner || row.entity || row.actor, makeChatMessage(row));
          }
          entry.chatVisibleCount++;
        }
        entry.chat.append(fragment);
        visible ||= entry.chatVisibleCount > 0;
      }
      chatHasMessages = visible;
      conversation.hidden = view === 'events' || Boolean(chatLayout?.multi && visible);
      chatLayout?.finish();
      chatEmpty.hidden = visible;
      chatEmpty.textContent = chatEventCount && !visible
        ? 'No conversation messages at this playback position.'
        : 'Start playback or step to the next event to reveal messages.';
      if (!conversation.hidden) chatStream.scrollTop = wasFollowing ? chatStream.scrollHeight : previousTop;
    }

    function scrollIntoStream(element, offset = 0) {
      const top = element.getBoundingClientRect().top - stream.getBoundingClientRect().top;
      stream.scrollTop += top - offset;
    }

    function retainPages(incoming) {
      if (pages.size <= pageCacheLimit) return;
      const anchor = view === 'events' && pages.get(activePage)?.element;
      const offset = anchor && anchor.getBoundingClientRect().top - stream.getBoundingClientRect().top;
      const removable = [...pages.keys()]
        .filter(page => page !== playbackCursor.page && page !== activePage && page !== incoming)
        .sort((left, right) => Math.abs(right - incoming) - Math.abs(left - incoming));
      for (const page of removable.slice(0, pages.size - pageCacheLimit)) {
        const entry = pages.get(page);
        for (const event of entry.package.payload.bundle.events) rows.delete(event.id);
        entry.element.remove();
        entry.chat.remove();
        pages.delete(page);
      }
      if (anchor) {
        scrollIntoStream(anchor, offset);
        scrollDestination = stream.scrollTop;
      }
    }

    function addPage(data) {
      const page = data.paging.page;
      if (pages.has(page)) return pages.get(page);
      const pageElement = node('section', undefined, 'f-event-page');
      pageElement.dataset.page = page;
      const heading = node('h3', 'Page ' + count(page) + ' · Events ' +
        count(data.paging.start_index) + '–' + count(data.paging.end_index), 'f-page-heading');
      const list = node('div', undefined, 'f-page-list');
      const messages = new Map();
      for (const message of data.payload.flow.messages || []) {
        for (const eventId of message.event_ids || []) {
          if (!messages.has(eventId)) messages.set(eventId, message);
        }
      }
      const annotations = new Map((data.payload.explanations?.annotations || []).map(item => [item.message_id, item]));
      const actors = new Map((data.payload.flow.actors || []).map(item => [item.id, item]));
      const identities = deriveChatEntities?.(data.payload.flow);
      const pageMessages = data.payload.flow.messages || [];
      const actionIds = new Map();
      if (identities && compactChatEntries) {
        const actions = compactChatEntries(pageMessages, pageMessages, identities.messageEntity, identities.messageOwner);
        for (const action of actions) {
          if (action.action) for (const message of action.messages) actionIds.set(message.id, action.id);
        }
      }
      const fragment = document.createDocumentFragment();
      const pageRows = data.payload.bundle.events.map((event, index) => {
        fragment.append(makeRow(event, data, index, messages, annotations, actors));
        const row = rows.get(event.id);
        row.annotations = annotations;
        if (row.message && identities) {
          row.entity = identities.entities.get(identities.messageEntity(row.message));
          row.owner = identities.entities.get(identities.messageOwner(row.message));
          row.target = identities.entities.get(row.message.target_entity_id);
        }
        return row;
      });
      list.append(fragment);
      pageElement.append(heading, list);
      const nextPage = [...pages.entries()].filter(([number]) => number > page)
        .sort(([left], [right]) => left - right)[0]?.[1];
      const anchor = nextPage?.element;
      const preserved = anchor && anchor.getBoundingClientRect().top <= stream.getBoundingClientRect().top
        ? anchor.getBoundingClientRect().top - stream.getBoundingClientRect().top : null;
      if (anchor) stream.insertBefore(pageElement, anchor);
      else stream.append(pageElement);
      if (preserved !== null) scrollIntoStream(anchor, preserved);
      const entry = {element: pageElement, package: data, autoFailed: false, rows: pageRows,
        chat: node('div'), chatCursor: 0, chatVisibleCount: 0, actionIds, actionCards: new Map()};
      pages.set(page, entry);
      retainPages(page);
      timeline?.addStoryPage?.(data);
      return entry;
    }

    async function requestPage(selector) {
      const [key, value] = Object.entries(selector)[0];
      if (key === 'page' && pages.has(value)) return pages.get(value).package;
      if (key === 'event_id' && rows.has(value)) {
        const number = Number(rows.get(value).element.closest('.f-event-page').dataset.page);
        return {...pages.get(number).package, paging: {...pages.get(number).package.paging, target_event_id: value}};
      }
      const query = new URLSearchParams({recording_id: paging.recording_id, [key]: value});
      const requestKey = query.toString();
      if (!requests.has(requestKey)) {
        const job = (async () => {
          const response = await fetch('/api/viewer/page?' + query, {
            credentials: 'same-origin', signal: controller.signal,
          });
          const data = await response.json();
          if (!response.ok) throw new Error(data.error || 'Could not load the requested page.');
          const info = data.paging;
          if (info?.recording_id !== paging.recording_id || info.total_events !== totalEvents ||
              !Number.isInteger(info.page) || info.page < 1 || info.page > totalPages ||
              (key === 'page' && info.page !== value)) throw new Error('The active recording changed. Reload the viewer.');
          return data;
        })();
        requests.set(requestKey, job);
      }
      const job = requests.get(requestKey);
      try { return await job; } finally {
        if (requests.get(requestKey) === job) requests.delete(requestKey);
      }
    }

    // Match the recording index: exact ties select the earliest event. In a gap,
    // select the last preceding event, even if the next event is on another page.
    function findSeekPage(time, prepared) {
      if (!timedPages.length) return {page: null, package: null};
      const next = timedPages.findIndex(range => range.end_ms >= time);
      let range;
      if (next < 0) range = timedPages.at(-1);
      else if (next > 0 && time < timedPages[next].start_ms) range = timedPages[next - 1];
      else range = timedPages[next];
      const page = range.page;
      const data = prepared?.paging.page === page ? prepared : pages.get(page)?.package;
      if (!data) return {page, package: null};
      const events = data.payload.bundle.events;
      const offsets = data.paging.event_elapsed_ms;
      let low = 0, high = events.length;
      while (low < high) {
        const middle = Math.floor((low + high) / 2);
        const offset = offsets[events[middle].id];
        if (Number.isFinite(offset) && offset < time) low = middle + 1;
        else high = middle;
      }
      const exact = low < events.length && offsets[events[low].id] === time;
      const target = events[exact ? low : Math.max(0, low - 1)].id;
      return {page, package: {...data, paging: {...data.paging, target_event_id: target}}};
    }

    async function loadSeekPage(time, prepared) {
      const target = findSeekPage(time, prepared);
      if (target.package) return target.package;
      if (target.page === null) return requestPage({elapsed_ms: time});
      const data = await requestPage({page: target.page});
      return findSeekPage(time, data).package;
    }

    async function navigate(selector, {scroll = true, notify = true, automatic = false, inspect = false, edge = false, prepared} = {}) {
      if (typeof selector === 'number') {
        if (!Number.isInteger(selector) || selector < 1 || selector > totalPages) return null;
        selector = {page: selector};
      }
      const ticket = ++navigation;
      pending++;
      pageStatus.textContent = 'Loading recorded events…';
      paintControls();
      try {
        const data = selector.elapsed_ms === undefined ? await requestPage(selector) :
          await loadSeekPage(selector.elapsed_ms, prepared);
        if (disposed) return null;
        const entry = addPage(data);
        if (ticket !== navigation) return data;
        const target = data.paging.target_event_id;
        const targetRow = rows.get(target);
        entry.autoFailed = false;
        if (scroll) {
          activePage = data.paging.page;
          if (view === 'events') {
            scrollIntoStream(targetRow?.element || entry.element);
            scrollDestination = stream.scrollTop;
          }
        }
        if (notify) timeline?.showPage(data);
        if (inspect && targetRow) showDetails(target);
        pageStatus.textContent = '';
        return data;
      } catch (error) {
        if (disposed) return null;
        if (ticket === navigation) {
          if (automatic || edge) pages.get(activePage).autoFailed = true;
          pageStatus.textContent = error.message + ' ';
          pageStatus.append(button('Retry', () => navigate(selector, {scroll, notify, inspect, edge})));
        }
        return null;
      } finally {
        pending--;
        if (!disposed) paintControls();
      }
    }

    function showEvent(eventId) {
      return navigate({event_id: eventId}, {inspect: true, notify: false});
    }

    function selectEvent(eventId) {
      return timeline?.selectEvent ? timeline.selectEvent(eventId) :
        navigate({event_id: eventId}, {inspect: true});
    }

    function seek(elapsedMs, prepared) {
      return navigate({elapsed_ms: elapsedMs}, {notify: false, prepared});
    }

    function updateVisiblePage() {
      frame = 0;
      if (disposed || view !== 'events') return;
      const reachedDestination = stream.scrollTop === scrollDestination;
      scrollDestination = undefined;
      if (reachedDestination) return;
      const viewport = stream.getBoundingClientRect();
      const sections = [...pages.values()].sort((left, right) => left.package.paging.page - right.package.paging.page);
      const active = sections.find(entry => entry.element.getBoundingClientRect().bottom > viewport.top + 3);
      if (!active) return;
      const page = active.package.paging.page;
      if (page !== activePage) {
        activePage = page;
        timeline?.showPage(active.package);
      }
      paintControls();
      if (!pending && !active.autoFailed && page < totalPages && !pages.has(page + 1) &&
          active.element.getBoundingClientRect().bottom <= viewport.bottom + 300) {
        navigate(page + 1, {scroll: false, notify: false, automatic: true});
      }
    }

    function onScroll() {
      if (!frame) frame = requestAnimationFrame(updateVisiblePage);
    }

    byId('manifest').onclick = () => {
      clearSelection();
      relationships?.clearSelection();
      open('Recording manifest').append(section('Manifest summary', manifest));
    };
    const coverage = byId('coverage');
    coverage.append(section('Recording coverage', manifest.completeness || {}));
    if (compact) coverage.append(section('Native source evidence', compact));
    if (downloadSource) {
      const status = node('span', undefined, 'f-source');
      status.setAttribute('role', 'status');
      const download = button('Download original native file', async () => {
        download.disabled = true;
        try {
          await downloadSource();
          status.textContent = 'Download prepared.';
        } catch (error) {
          status.textContent = error.message;
        } finally {
          download.disabled = false;
        }
      });
      coverage.append(download, status);
    }

    const findingList = byId('milestone-list');
    const findings = summary.findings || [];
    const milestones = summary.milestones || [];
    const markerEntries = [];
    let revealedEventIndex = 0;
    byId('milestones').querySelector('h2').textContent = milestones.length ? 'Findings and milestones' : 'Recorded findings';
    const emptyRail = node('p', '', 'f-source');
    findingList.append(emptyRail);
    const orderedMarkers = [...findings, ...milestones].sort((left, right) =>
      left.event_index - right.event_index);
    for (const item of orderedMarkers) {
      const eventId = item.event_id || item.id;
      const marker = button(item.title || item.id, () => selectEvent(eventId), 'f-page-finding-button');
      if (!item.provenance) marker.dataset.kind = 'finding';
      let provenance = {
        source_reported: 'Source reported',
        ai_inferred: 'AI-inferred suggestion',
        rules_inferred: 'Local rules suggestion',
      }[item.provenance];
      if (item.provenance === 'suggested') {
        provenance = item.local_rules ? 'Local rules suggestion' : 'AI-inferred suggestion';
      }
      const caption = node('small', undefined, 'f-source');
      const updateTime = () => {
        caption.textContent = [provenance, item.method, eventTime(item.elapsed_ms), item.page && 'Page ' + count(item.page)]
          .filter(Boolean).join(' · ');
      };
      updateTime();
      marker.append(caption);
      markerEntries.push({marker, item, updateTime});
      findingList.append(marker);
    }

    function renderMilestones() {
      let eligibleCount = 0;
      let revealedCount = 0;
      for (const {marker, item} of markerEntries) {
        const eligible = !item.provenance || item.provenance === 'source_reported' || textMode === 'explained';
        const reached = item.event_index <= revealedEventIndex;
        const hidden = !eligible || !reached;
        if (marker.hidden !== hidden) marker.hidden = hidden;
        if (eligible) eligibleCount++;
        if (!hidden) revealedCount++;
      }
      const hidePlaceholder = revealedCount > 0;
      if (emptyRail.hidden !== hidePlaceholder) emptyRail.hidden = hidePlaceholder;
      const message = eligibleCount > 0 ? 'Evidence appears here as playback reaches it.' : 'No recorded findings.';
      if (emptyRail.textContent !== message) emptyRail.textContent = message;
    }
    for (const control of root.querySelectorAll('[data-text-mode]')) {
      control.setAttribute('aria-pressed', String(control.dataset.textMode === textMode));
      control.onclick = () => {
        const anchor = view === 'events' && document.elementFromPoint(
          stream.getBoundingClientRect().left + 24, stream.getBoundingClientRect().top + 4,
        )?.closest('.f-page-event');
        const offset = anchor && anchor.getBoundingClientRect().top - stream.getBoundingClientRect().top;
        textMode = control.dataset.textMode;
        for (const choice of root.querySelectorAll('[data-text-mode]')) {
          choice.setAttribute('aria-pressed', String(choice === control));
        }
        for (const row of rows.values()) renderPreview(row);
        if (anchor) scrollIntoStream(anchor, offset);
        renderConversation(true);
        renderMilestones();
        timeline?.setTextMode?.(textMode);
      };
    }
    renderMilestones();

    function displayCursor(position) {
      const entry = pages.get(position.page);
      if ((!entry && !position.beforeStart) || !Number.isInteger(position.eventIndex)) return;
      revealedEventIndex = position.beforeStart ? 0 :
        entry.package.paging.start_index - 1 + position.eventIndex;
      renderMilestones();
      if (position.page !== chatPage || position.eventIndex !== chatEventCount) {
        chatPage = position.page;
        chatEventCount = position.eventIndex;
        renderConversation();
      }
    }

    addPage(initialPage);
    renderConversation();
    paintControls();
    stream.addEventListener('scroll', onScroll, {passive: true});
    timeline = window.mountPagedTimeline?.({
      host: byId('story-viewport'),
      overview: summary,
      displayClock,
      onClockModeChange(mode) {
        clockMode = mode;
        for (const entry of markerEntries) entry.updateTime();
      },
      initialPage,
      renderAvatar,
      markClip,
      preferences,
      audio,
      onRelationshipLayout: relationships?.onLayout,
      loadPage: (page, options) => navigate(page, {...options, notify: false}),
      async loadStoryPage(page) {
        const data = await requestPage({page});
        if (!disposed) addPage(data);
        return data;
      },
      showEvent,
      seek,
      findSeekPage,
      loadSeekPage,
      onSeekPreview(position) {
        if (disposed) return;
        previewing = Boolean(position);
        if (position?.package) addPage(position.package);
        displayCursor(position || playbackCursor);
      },
      highlightEvent,
      isConversationEvent: id => isChatMessage(rows.get(id)),
      onPosition(position) {
        playbackCursor = position;
        if (!previewing) displayCursor(playbackCursor);
        if (chatArrival) {
          chatArrival = false;
          audio?.play();
        }
      },
    });
    timeline?.setTextMode?.(textMode);
    return {
      dispose() {
        disposed = true;
        controller.abort();
        timeline?.dispose();
        audio?.dispose();
        relationships?.dispose();
        stream.removeEventListener('scroll', onScroll);
        cancelAnimationFrame(frame);
      },
    };
  }

  window.mountPagedViewer = mountPagedViewer;
})();
