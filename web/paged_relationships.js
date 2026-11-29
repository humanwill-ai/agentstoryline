(function () {
  'use strict';

  const svgNamespace = 'http://www.w3.org/2000/svg';
  const kinds = ['task_structure', 'evidence_binding'];

  function relationshipLabel(item) {
    return item.kind === 'evidence_binding' ? 'Recorded evidence binding' : 'Recorded task structure';
  }

  function eventIds(item) {
    return [...new Set([item.source_event_id, item.target_event_id, ...(item.evidence_event_ids || []),
      item.display_source_event_id, item.display_target_event_id].filter(Boolean))];
  }

  function mountPagedRelationships({root, summary, node, button, section, open, selectEvent, clearSelection}) {
    const items = new Map((summary.artex_relationships || []).map(item => [item.id, item]));
    if (!items.size) return null;
    const edges = (summary.artex_edges || []).filter(edge => items.has(edge.relationship_id));
    const byEvent = new Map();
    const chips = new Map();
    const enabled = new Set(kinds);
    let selected = null, layout = null, overlay = null;

    function select(id) {
      if (selected === id) return;
      chips.get(selected)?.setAttribute('aria-pressed', 'false');
      selected = id;
      chips.get(selected)?.setAttribute('aria-pressed', 'true');
      draw();
    }

    function inspect(item) {
      clearSelection();
      select(item.id);
      const box = open(relationshipLabel(item));
      box.append(node('p', 'This source-recorded Artex relationship describes task structure or evidence binding.', 'f-source'),
        section('Recorded relationship and basis', item));
      if (item.display_source_event_id || item.display_target_event_id) {
        box.append(node('p', 'Arrows use recorded report or proof activity anchors. The native relationship endpoints remain authoritative.', 'f-source'),
          section('Display anchors', {source_event_id: item.display_source_event_id,
            target_event_id: item.display_target_event_id, basis: item.display_anchor_basis}));
      }
      for (const id of eventIds(item)) {
        box.append(button('Inspect relationship evidence → ' + id, () => selectEvent(id), 'f-reference'));
      }
    }

    function draw() {
      if (!layout) return;
      const {timeline, clips, fraction} = layout;
      if (overlay?.parentElement !== timeline) {
        overlay = document.createElementNS(svgNamespace, 'svg');
        overlay.setAttribute('class', 'f-dependency-overlay');
        overlay.setAttribute('aria-label', 'Artex recorded relationship arrows');
        timeline.append(overlay);
      }
      overlay.replaceChildren();
      const rect = timeline.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      overlay.setAttribute('viewBox', '0 0 ' + rect.width + ' ' + rect.height);
      overlay.style.height = rect.height + 'px';

      const eventAnchors = new Map(), activityAnchors = new Map();
      for (const {element, activity} of clips) {
        element.classList.remove('f-correlation-selected');
        for (const id of activity.event_ids || []) eventAnchors.set(id, element);
        for (const id of [activity.id, ...(activity.source_activity_ids || [])]) activityAnchors.set(id, element);
      }
      function anchor(edge, side) {
        return eventAnchors.get(edge[side + '_event_id']) || activityAnchors.get(edge[side + '_activity_id']);
      }
      function coordinates(element, time) {
        const clip = element.getBoundingClientRect();
        const track = element.parentElement.getBoundingClientRect();
        return [track.left - rect.left + fraction(time) * track.width, clip.top - rect.top + clip.height / 2];
      }
      for (const edge of edges) {
        const item = items.get(edge.relationship_id);
        if (!enabled.has(item.kind)) continue;
        const source = anchor(edge, 'source'), target = anchor(edge, 'target');
        if (item.id === selected) {
          source?.classList.add('f-correlation-selected');
          target?.classList.add('f-correlation-selected');
        }
        if (!source || !target || source === target ||
            !Number.isFinite(edge.source_ms) || !Number.isFinite(edge.target_ms)) continue;
        const [x1, y1] = coordinates(source, edge.source_ms);
        const [x2, y2] = coordinates(target, edge.target_ms);
        const path = document.createElementNS(svgNamespace, 'path');
        path.setAttribute('d', `M ${x1} ${y1} C ${x1+24} ${y1-20}, ${x2-24} ${y2-20}, ${x2} ${y2}`);
        path.setAttribute('class', 'f-dependency-path artex ' + item.kind + (item.id === selected ? ' selected' : ''));
        path.setAttribute('tabindex', '0');
        path.setAttribute('role', 'button');
        const label = relationshipLabel(item) + ' · ' + (item.label || item.id) + ' · source recorded';
        path.setAttribute('aria-label', label);
        const title = document.createElementNS(svgNamespace, 'title');
        title.textContent = label;
        path.append(title);
        path.onclick = () => inspect(item);
        path.onkeydown = event => {
          if (event.key !== 'Enter' && event.key !== ' ') return;
          event.preventDefault();
          inspect(item);
        };
        const arrow = document.createElementNS(svgNamespace, 'path');
        arrow.setAttribute('d', `M ${x2} ${y2} l-6 -5 v10 z`);
        arrow.setAttribute('class', 'f-dependency-head artex ' + item.kind);
        overlay.append(path, arrow);
      }
    }

    root.classList.add('f-artex-relationships');
    const strip = node('section', undefined, 'f-artex-relationship-strip');
    const header = node('div', undefined, 'f-artex-relationship-header');
    const total = summary.artex_relationship_count ?? items.size;
    const heading = node('strong', 'Artex recorded relationships · ' + total);
    heading.title = 'Source-recorded task structure and evidence bindings';
    header.append(heading);
    if (items.size < total) header.append(node('span', 'Showing ' + items.size + ' of ' + total, 'f-source'));
    for (const kind of kinds) {
      const label = node('label'), check = node('input');
      check.type = 'checkbox';
      check.checked = true;
      check.onchange = () => {
        if (check.checked) enabled.add(kind);
        else enabled.delete(kind);
        draw();
      };
      label.append(check, document.createTextNode(kind === 'task_structure' ? ' Task arrows' : ' Evidence arrows'));
      label.title = relationshipLabel({kind});
      header.append(label);
    }
    const list = node('div', undefined, 'f-artex-relationship-list');
    const bounded = value => value.length > 52 ? value.slice(0, 51) + '…' : value;
    for (const item of items.values()) {
      const chip = button('', () => inspect(item), 'f-artex-relationship-chip');
      chip.dataset.relationshipKind = item.kind;
      chip.setAttribute('aria-pressed', 'false');
      const source = String(item.source_label || item.source_event_id);
      const target = String(item.target_label || item.target_event_id);
      chip.title = relationshipLabel(item) + ' · ' + source + ' → ' + target;
      chip.append(node('strong', (item.kind === 'task_structure' ? 'Task' : 'Evidence') +
        (item.label ? ' · ' + item.label.replace(/^evidence: /, '') : '')),
      node('span', bounded(source) + ' → ' + bounded(target)));
      list.append(chip);
      chips.set(item.id, chip);
      for (const id of eventIds(item)) {
        if (!byEvent.has(id)) byEvent.set(id, []);
        byEvent.get(id).push(item);
      }
    }
    strip.append(header, list);
    root.querySelector('.f-storyline').before(strip);
    return {
      appendEventLinks(box, id) {
        for (const item of byEvent.get(id) || []) {
          box.append(button(relationshipLabel(item) + ' → ' + (item.label || item.id),
            () => inspect(item), 'f-reference'));
        }
      },
      clearSelection() { select(null); },
      onLayout(geometry) {
        layout = geometry;
        draw();
      },
      dispose() {
        overlay?.remove();
        strip.remove();
        root.classList.remove('f-artex-relationships');
      },
    };
  }

  window.mountPagedRelationships = mountPagedRelationships;
})();
