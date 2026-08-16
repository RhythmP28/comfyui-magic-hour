import { app } from "../../scripts/app.js";

/**
 * Narrows the duration dropdown to the clip lengths the selected model
 * actually accepts.
 *
 * ComfyUI builds widget options once, on the server, so a plain Python node
 * can't make one dropdown depend on another. Without this, a user on wan-2.2
 * (3-15s) can still pick 60s, and only finds out it was silently changed by
 * reading the console. Filtering here means the UI never offers an invalid
 * combination in the first place.
 *
 * The Python side still snaps out-of-range values, so if this file fails to
 * load the node degrades to "works, but lets you pick wrong" rather than
 * breaking.
 */

const DURATIONS = {
  "wan-2.2": [3, 4, 5, 6, 7, 8, 9, 10, 15],
  "ltx-2.3": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20, 25, 30],
  "minimax-h3": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20, 25, 30],
  "seedance-1.5": [4, 5, 6, 7, 8, 9, 10, 11, 12],
  "kling-2.6": [5, 10],
  "kling-3.0": [3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
  "veo3.1-lite": [4, 6, 8, 16, 24, 32, 40, 48, 56],
  "seedance-2.0-mini": [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
  "veo3.1": [4, 6, 8, 16, 24, 32, 40, 48, 56],
  "veo3.1-audio": [4, 6, 8, 16, 24, 32, 40, 48, 56],
  "sora-2": [4, 8, 12, 24, 36, 48, 60],
  "seedance-2.0": [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
  "seedance-2.5": Array.from({ length: 27 }, (_, i) => i + 4),
};

// Models that can't reach the top of the resolution list, regardless of plan.
const MAX_RESOLUTION = {
  "minimax-h3": "1080p",
  "seedance-2.0-mini": "720p",
  "sora-2": "720p",
  "seedance-2.0": "720p",
  "seedance-2.5": "720p",
};

const RESOLUTIONS = [
  "480p (free)",
  "720p (creator+)",
  "1080p (pro+)",
  "4k (business)",
];

const VIDEO_NODES = ["MagicHourTextToVideo", "MagicHourImageToVideo"];

/** "wan-2.2 · free · physics & camera motion" -> "wan-2.2" */
const modelId = (label) => String(label ?? "").split(" ·")[0].trim();

app.registerExtension({
  name: "magichour.constrainOptions",

  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (!VIDEO_NODES.includes(nodeData.name)) return;

    const onCreated = nodeType.prototype.onNodeCreated;

    nodeType.prototype.onNodeCreated = function () {
      onCreated?.apply(this, arguments);

      const model = this.widgets?.find((w) => w.name === "model");
      const duration = this.widgets?.find((w) => w.name === "end_seconds");
      const resolution = this.widgets?.find((w) => w.name === "resolution");
      if (!model || !duration) return;

      const applyConstraints = () => {
        const id = modelId(model.value);

        // --- durations -------------------------------------------------
        const allowed = DURATIONS[id];
        if (allowed) {
          duration.options.values = allowed.map(String);

          // Keep the current pick if it's still legal, otherwise move to the
          // nearest one so the value never silently becomes nonsense.
          const current = parseFloat(duration.value);
          if (!allowed.includes(current)) {
            const nearest = allowed.reduce((best, d) =>
              Math.abs(d - current) < Math.abs(best - current) ? d : best
            );
            duration.value = String(nearest);
          }
        }

        // --- resolution ------------------------------------------------
        if (resolution) {
          const cap = MAX_RESOLUTION[id];
          const limit = cap
            ? RESOLUTIONS.findIndex((r) => r.startsWith(cap))
            : RESOLUTIONS.length - 1;

          resolution.options.values = RESOLUTIONS.slice(0, limit + 1);

          if (!resolution.options.values.includes(resolution.value)) {
            resolution.value = resolution.options.values[limit];
          }
        }

        app.graph?.setDirtyCanvas(true, true);
      };

      // Chain onto any existing callback rather than clobbering it.
      const previous = model.callback;
      model.callback = function () {
        const result = previous?.apply(this, arguments);
        applyConstraints();
        return result;
      };

      applyConstraints();
    };
  },
});
