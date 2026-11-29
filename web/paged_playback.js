(function () {
  'use strict';

  function createPagedPlaybackPacing() {
    let gap = null;
    let readingRemaining = 0;

    function reset() {
      gap = null;
      readingRemaining = 0;
    }

    function holdForReading() {
      gap = null;
      readingRemaining = 750;
    }

    function elapsedAfterReading(elapsed) {
      const spent = Math.min(readingRemaining, elapsed);
      readingRemaining -= spent;
      return readingRemaining > 0 ? null : elapsed - spent;
    }

    function target({position, duration, nextTime, elapsed, speed, smart}) {
      const budget = elapsed * speed;
      if (!smart || !Number.isFinite(nextTime)) {
        reset();
        return Math.min(duration, position + budget);
      }
      if (nextTime <= position) {
        reset();
        return position;
      }
      if (gap?.end !== nextTime || gap.position !== position) {
        const span = nextTime - position;
        const viewingSpan = Math.min(span, 2500, Math.max(80, Math.round(Math.sqrt(span) * 16)));
        gap = {start: position, end: nextTime, position, viewingSpan, viewed: 0};
      }
      gap.viewed += budget;
      gap.position = gap.viewed >= gap.viewingSpan ? nextTime :
        gap.start + (nextTime - gap.start) * (gap.viewed / gap.viewingSpan);
      return gap.position;
    }

    return {target, reset, holdForReading, elapsedAfterReading};
  }

  window.createPagedPlaybackPacing = createPagedPlaybackPacing;
})();
