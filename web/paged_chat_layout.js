(function () {
  'use strict';

  function mountPagedChatLayout({root, board, avatar, nameOf, roleOf, onChange, preferences}) {
    const controls = [...root.querySelectorAll('[data-layout]')];
    const group = controls[0]?.parentElement;
    const panels = new Map();
    const make = (tag, className, label) => {
      const element = document.createElement(tag);
      element.className = className;
      if (label !== undefined) element.textContent = label;
      return element;
    };
    let multi = preferences?.layout === 'multi';
    let hidden = false;

    function sync() {
      for (const control of controls) {
        const selected = control.dataset.layout === (multi ? 'multi' : 'single');
        control.setAttribute('aria-pressed', String(selected));
      }
      root.classList.toggle('f-single', !multi || hidden);
      root.classList.toggle('f-paged-multi', multi && !hidden);
      if (group) group.hidden = hidden;
      for (const {panel, count} of panels.values()) panel.hidden = hidden || !multi || !count;
    }

    function createPanel(entity) {
      const panel = make('section', 'f-panel f-page-conversation');
      const head = make('div', 'f-panel-head');
      const heading = make('div', '');
      const name = nameOf(entity);
      const stream = make('div', 'f-stream f-page-chat-stream');
      const items = make('div', '');
      const latest = make('button', 'f-latest', '↓ Latest');
      const data = {panel, stream, items, count: 0, follow: true, scrollTop: 0};
      panel.dataset.entity = entity.id;
      heading.append(make('h2', '', name), make('small', '', entity.detail || roleOf(entity)));
      latest.type = 'button';
      latest.onclick = () => {
        data.follow = true;
        stream.scrollTop = stream.scrollHeight;
      };
      head.append(avatar(entity), heading, latest);
      stream.setAttribute('role', 'region');
      stream.setAttribute('aria-label', name + ' conversation playback');
      stream.tabIndex = 0;
      stream.onscroll = () => {
        if (panel.hidden) return;
        data.scrollTop = stream.scrollTop;
        data.follow = stream.scrollHeight - stream.clientHeight - data.scrollTop < 45;
      };
      stream.append(items);
      panel.append(head, stream);
      board.append(panel);
      panels.set(entity.id, data);
      return data;
    }

    function finish() {
      sync();
      for (const [id, data] of panels) {
        if (!data.count) {
          data.panel.remove();
          panels.delete(id);
        } else if (!data.panel.hidden) {
          data.stream.scrollTop = data.follow ? data.stream.scrollHeight : data.scrollTop;
        }
      }
    }

    for (const control of controls) {
      control.onclick = () => {
        const next = control.dataset.layout === 'multi';
        if (multi === next) return;
        multi = next;
        sync();
        onChange();
      };
    }
    sync();
    return {
      get multi() { return multi; },
      setHidden(value) {
        hidden = value;
        finish();
      },
      reset() {
        for (const data of panels.values()) {
          data.items.replaceChildren();
          data.count = 0;
        }
      },
      append(entity, element) {
        const identity = entity || {id: 'unattributed', display_name: 'Recorded source'};
        const data = panels.get(identity.id) || createPanel(identity);
        data.items.append(element);
        data.count++;
      },
      finish,
    };
  }

  function mountPagedChatAudio({button, enabled, wav}) {
    let context, buffer, setup, previous = -Infinity;
    let disposed = false;
    const active = new Set();
    const Context = window.AudioContext || window.webkitAudioContext;

    function stop() {
      for (const source of active) {
        try { source.stop(); } catch {}
      }
      active.clear();
      previous = -Infinity;
    }

    function start() {
      if (!enabled || !Context || disposed) return;
      try {
        context ||= new Context();
        if (context.state === 'suspended') context.resume().catch(() => {});
        if (!setup && wav?.startsWith('data:audio/wav;base64,')) {
          const bytes = Uint8Array.from(atob(wav.split(',')[1]), char => char.charCodeAt(0));
          setup = context.decodeAudioData(bytes.buffer).then(decoded => { buffer = decoded; }).catch(() => {});
        }
      } catch {}
    }

    function sync() {
      button.hidden = false;
      button.disabled = !Context;
      button.textContent = enabled ? 'Sound on' : 'Sound off';
      button.setAttribute('aria-pressed', String(enabled));
    }

    button.onclick = () => {
      enabled = !enabled;
      if (enabled) start();
      else stop();
      sync();
    };
    sync();
    return {
      start, stop,
      play() {
        if (!enabled || context?.state !== 'running') return;
        const now = context.currentTime;
        if (now - previous < 0.1) return;
        previous = now;
        const gain = context.createGain();
        gain.connect(context.destination);
        const source = buffer ? context.createBufferSource() : context.createOscillator();
        if (buffer) {
          source.buffer = buffer;
          gain.gain.value = 0.25;
        } else {
          source.frequency.setValueAtTime(720, now);
          source.frequency.exponentialRampToValueAtTime(350, now + 0.07);
          gain.gain.value = 0.045;
          gain.gain.exponentialRampToValueAtTime(0.001, now + 0.09);
        }
        source.connect(gain);
        active.add(source);
        source.onended = () => {
          active.delete(source);
          source.disconnect();
          gain.disconnect();
        };
        source.start(now);
        if (!buffer) source.stop(now + 0.1);
      },
      dispose() {
        disposed = true;
        stop();
        context?.close().catch(() => {});
      },
    };
  }

  window.mountPagedChatLayout = mountPagedChatLayout;
  window.mountPagedChatAudio = mountPagedChatAudio;
})();
