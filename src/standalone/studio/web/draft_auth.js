/* Standalone Studio draft plan & authorization state module (T16-B, zero external dependencies) */
(function () {
  "use strict";

  const DAILY_CHILD_TASKS = {
    sim_main: "sim",
    dig_normal: "dig",
    activity: "activity",
    enhance: "enhance",
  };

  function stripAuthorization(plan) {
    if (!plan || typeof plan !== "object") return plan;
    const copy = JSON.parse(JSON.stringify(plan));
    delete copy.authorization;
    return copy;
  }

  function createDraftAuth(options) {
    const opts = options || {};
    const state = opts.state || {};
    const isLocked = typeof opts.isLocked === "function" ? opts.isLocked : function () { return false; };

    function buildRawPlan(withAuth) {
      const plan = {
        schema: 1,
        mode: state.mode,
        case: state.mode === "replay" ? (state.caseName || "studio_replay") : "",
        recovery: {
          mode: (state.settings && state.settings.recovery_mode) || "wait",
          max_retries: Number((state.settings && state.settings.recovery_max_retries) ?? 2),
          timeout_s: Number((state.settings && state.settings.recovery_timeout_s) || 180),
        },
        queue: (state.queue || []).map((q) => ({ item_id: q.item_id, task: q.task, params: q.params })),
      };
      // Replay fixtures carry their own simulated device identity.
      if (state.mode !== "replay" && state.deviceSerial) {
        plan.device = {
          serial: state.deviceSerial,
          adb_path: (state.settings && state.settings.adb_path) || "",
          label: "",
        };
      }
      if (withAuth && state.mode === "live") {
        const allowed = Array.from(new Set((state.queue || []).map((q) => q.task)));
        if (state.settings && state.settings.auto_insert_launch && !allowed.includes("launch")) {
          allowed.push("launch");
        }
        const children = (state.queue || [])
          .filter((q) => q.task === "daily")
          .flatMap((q) => (q.params && q.params.allow_children) || []);
        for (const key of children) {
          const task = DAILY_CHILD_TASKS[key];
          if (task && !allowed.includes(task)) allowed.push(task);
        }
        plan.authorization = {
          confirmed: true,
          account_confirmed: true,
          allowed_tasks: allowed,
          allowed_capabilities: children.length ? ["daily.allow_children"] : [],
        };
      }
      return plan;
    }

    function setPendingConfirmation(plan, digest) {
      state.pendingConfirmPlan = plan || null;
      state.pendingConfirmDigest = digest || "";
    }

    function invalidatePendingConfirmation(options2) {
      if (!(options2 && options2.preserveResults) && !isLocked()) {
        state.results = {};
      }
      state.pendingConfirmDigest = "";
      state.pendingConfirmPlan = null;
    }

    function getPendingConfirmation() {
      return {
        plan: state.pendingConfirmPlan || null,
        digest: state.pendingConfirmDigest || "",
      };
    }

    return {
      buildRawPlan,
      setPendingConfirmation,
      invalidatePendingConfirmation,
      getPendingConfirmation,
      stripAuthorization,
    };
  }

  window.MuvDraftAuth = { createDraftAuth, stripAuthorization };
})();
