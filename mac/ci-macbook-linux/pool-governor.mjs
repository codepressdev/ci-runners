export const POOL_DEFAULTS = Object.freeze({
  max_guests: 4,
  max_load5: 12,
  memory_reserve_gib: 32,
  load_hysteresis: 2,
  native_busy_slots: 1,
  max_swap_growth_gib: 1,
  swap_window_seconds: 300,
  sample_seconds: 15,
  heartbeat_seconds: 60,
  metrics_retention_days: 14,
  guest_memory_gib: 12,
  slot_retry_limit: 3,
  slot_retry_window_seconds: 300,
  slot_retry_backoff_seconds: 300,
});

const nonnegative = (value) => Number.isFinite(value) && value >= 0;
const count = (value) => Number.isSafeInteger(value) && value >= 0;

/** Merge root-owned numeric tuning with defaults; no implicit coercion. */
export function validatePoolConfig(input = {}) {
  if (input === null || typeof input !== "object" || Array.isArray(input))
    throw new TypeError("Invalid pool configuration");
  for (const key of Object.keys(input)) {
    if (!Object.hasOwn(POOL_DEFAULTS, key))
      throw new TypeError(`Unknown pool configuration: ${key}`);
  }
  const config = { ...POOL_DEFAULTS, ...input };
  for (const [key, value] of Object.entries(config)) {
    if (!nonnegative(value))
      throw new TypeError(`Invalid pool configuration: ${key}`);
  }
  for (const key of [
    "max_guests",
    "max_load5",
    "swap_window_seconds",
    "sample_seconds",
    "heartbeat_seconds",
    "metrics_retention_days",
    "guest_memory_gib",
    "slot_retry_limit",
    "slot_retry_window_seconds",
    "slot_retry_backoff_seconds",
  ]) {
    if (config[key] === 0)
      throw new TypeError(`Invalid pool configuration: ${key}`);
  }
  if (
    !count(config.max_guests) ||
    !count(config.native_busy_slots) ||
    !count(config.slot_retry_limit)
  )
    throw new TypeError("Pool slot counts must be integers");
  if (config.native_busy_slots > config.max_guests)
    throw new TypeError("Pool native slots exceed guest capacity");
  if (config.load_hysteresis >= config.max_load5)
    throw new TypeError("Pool load hysteresis must be below the load limit");
  return config;
}

function validSample(sample) {
  return (
    sample !== null &&
    typeof sample === "object" &&
    ["at", "load5", "available_gib", "swap_used_gib"].every((key) =>
      nonnegative(sample[key]),
    ) &&
    count(sample.running_guests) &&
    typeof sample.native_busy === "boolean" &&
    ["normal", "warn", "critical"].includes(sample.pressure)
  );
}

/** Pure admission decision. Caller samples once per configured cadence. */
export function evaluateAdmission(sample, input = {}, state = {}) {
  const config = validatePoolConfig(input);
  const history = state?.swap_samples ?? [];
  const previous = {
    load_blocked: state?.load_blocked === true,
    swap_samples: Array.isArray(history)
      ? history.map((entry) => ({ ...entry }))
      : [],
  };
  const refuse = (reason, nextState = previous) => ({
    admit: false,
    reason,
    free: 0,
    state: nextState,
  });
  if (
    !validSample(sample) ||
    !Array.isArray(history) ||
    history.some(
      (entry, index) =>
        !nonnegative(entry?.at) ||
        !nonnegative(entry?.swap_used_gib) ||
        (index > 0 && entry.at <= history[index - 1].at),
    ) ||
    (history.length > 0 && sample.at < history.at(-1).at)
  )
    return refuse("sample");

  // Retain the latest predecessor as the boundary baseline. With the host's
  // cadence this is at most ceil(window / sample_seconds) + 2 observations.
  const observations = history.filter((entry) => entry.at < sample.at);
  observations.push({ at: sample.at, swap_used_gib: sample.swap_used_gib });
  const cutoff = sample.at - config.swap_window_seconds;
  const first = observations.findIndex((entry) => entry.at >= cutoff);
  const swap_samples = observations.slice(Math.max(0, first - 1));
  const load_blocked = previous.load_blocked
    ? sample.load5 >= config.max_load5 - config.load_hysteresis
    : sample.load5 >= config.max_load5;
  const nextState = { load_blocked, swap_samples };

  if (sample.pressure !== "normal") return refuse("pressure", nextState);
  if (load_blocked) return refuse("load", nextState);
  const baseline = Math.min(
    ...swap_samples.map((entry) => entry.swap_used_gib),
  );
  if (sample.swap_used_gib - baseline > config.max_swap_growth_gib)
    return refuse("swap", nextState);
  const memorySlots = Math.max(
    0,
    Math.floor(
      (sample.available_gib - config.memory_reserve_gib) /
        config.guest_memory_gib,
    ),
  );
  if (memorySlots === 0) return refuse("memory", nextState);
  const capacity =
    config.max_guests - (sample.native_busy ? config.native_busy_slots : 0);
  const capacitySlots = Math.max(0, capacity - sample.running_guests);
  if (capacitySlots === 0) return refuse("capacity", nextState);
  return {
    admit: true,
    reason: "healthy",
    free: Math.min(capacitySlots, memorySlots),
    state: nextState,
  };
}

/** Parse read-only Darwin command output; malformed readings fail admission. */
export function parseHostSample(raw, context) {
  const load =
    /^(?:vm\.loadavg:\s*)?\{\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s*\}\s*$/.exec(
      raw?.loadavg ?? "",
    );
  const vm = raw?.vm_stat ?? "";
  const pageSize = Number(/page size of (\d+) bytes/.exec(vm)?.[1]);
  const pages = ["free", "inactive", "purgeable"].map((name) =>
    Number(new RegExp(`^Pages ${name}:\\s+(\\d+)\\.\\s*$`, "m").exec(vm)?.[1]),
  );
  const level =
    /^(?:kern\.memorystatus_vm_pressure_level:\s*)?([124])\s*$/.exec(
      raw?.pressure ?? "",
    )?.[1];
  const swap = /\bused\s*=\s*(\d+(?:\.\d+)?)([BKMGTP])\b/.exec(
    raw?.swapusage ?? "",
  );
  const swapBytes = swap
    ? Number(swap[1]) * 1024 ** "BKMGTP".indexOf(swap[2])
    : NaN;
  return {
    at: context?.at,
    load5: load ? Number(load[2]) : NaN,
    available_gib:
      pageSize > 0
        ? (pages.reduce((sum, value) => sum + value, 0) * pageSize) / 1024 ** 3
        : NaN,
    pressure: { 1: "normal", 2: "warn", 4: "critical" }[level],
    swap_used_gib: swapBytes / 1024 ** 3,
    running_guests: context?.running_guests,
    native_busy: context?.native_busy,
  };
}
