/* Standalone Studio cursor log poller module (T16-B, zero external dependencies) */
(function () {
  "use strict";

  function createLogPoller(options) {
    const opts = options || {};
    const state = opts.state || {};
    const t = typeof opts.t === "function" ? opts.t : function (k) { return k; };

    if (!state.seenEventSeqs) state.seenEventSeqs = new Set();
    if (typeof state.activeRunId !== "string") state.activeRunId = "";
    if (typeof state.prevPendingCount !== "number") state.prevPendingCount = 0;

    function ingestPollSnapshot(snap, expectedRunId) {
      if (!snap) return { added: 0, statusChanged: false, stalled: false };
      if (expectedRunId && snap.run_id && snap.run_id !== expectedRunId) {
        return { added: 0, statusChanged: false, stalled: false, ignored: true };
      }
      if (!state.activeRunId && snap.run_id) state.activeRunId = snap.run_id;
      const prevSeq = state.lastSeq;
      const statusChanged = state.runStatus !== snap.status;
      state.runStatus = snap.status;
      state.elapsedMs = snap.elapsed_ms;
      state.totalEvents = snap.total_events;
      state.results = snap.results || {};
      if (snap.current_page) state.currentPage = snap.current_page;
      if (snap.gap_detected) {
        const gr = Array.isArray(snap.gap_range) ? `${snap.gap_range[0]}..${snap.gap_range[1]}` : "?";
        state.logGapWarning = `${t("log.gap_warning")}: #${gr}`;
      }
      let added = 0;
      (snap.events || []).forEach((ev) => {
        const seq = Number(ev.seq);
        if (!state.seenEventSeqs.has(seq)) {
          state.seenEventSeqs.add(seq);
          state.events.push(ev);
          added += 1;
        }
        if (seq > state.lastSeq) state.lastSeq = seq;
      });
      if (typeof snap.next_seq === "number" && snap.next_seq > state.lastSeq) {
        state.lastSeq = snap.next_seq;
      }
      const stalled = Boolean(snap.has_more && state.lastSeq <= prevSeq);
      if (stalled) state.logGapWarning = t("log.cursor_stalled");
      if (state.logPaused && added > 0) state.logUnread += added;
      const limit = Number(state.settings && state.settings.max_events) || 2000;
      if (state.events.length > limit) state.events = state.events.slice(-limit);
      return { added, statusChanged, stalled, ignored: false };
    }

    async function pollUntilDrained(api, expectedRunId) {
      if (!api) return { pages: 0, stalled: false };
      let pages = 0;
      let stalled = false;
      while (pages < 50) {
        pages += 1;
        const snap = await api.poll_state(state.lastSeq);
        const info = ingestPollSnapshot(snap, expectedRunId);
        if (info.ignored) break;
        if (info.stalled) { stalled = true; break; }
        if (!snap.has_more) break;
      }
      return { pages, stalled };
    }

    function reset(runId) {
      state.activeRunId = runId || "";
      state.lastSeq = 0;
      state.seenEventSeqs = new Set();
      state.events = [];
      state.logGapWarning = "";
      state.runStatus = "running";
    }

    function getState() {
      return {
        runId: state.activeRunId,
        lastSeq: state.lastSeq,
        status: state.runStatus,
        eventCount: state.events.length,
        lastEventType: state.events.length ? state.events[state.events.length - 1].type : "",
        logGapWarning: state.logGapWarning || "",
      };
    }

    return { ingestPollSnapshot, pollUntilDrained, reset, getState };
  }

  window.MuvLogPoller = { createLogPoller };
})();
