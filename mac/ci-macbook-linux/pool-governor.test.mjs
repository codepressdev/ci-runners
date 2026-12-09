import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import {
  POOL_DEFAULTS,
  evaluateAdmission,
  parseHostSample,
  validatePoolConfig,
} from "./pool-governor.mjs";

const fixture = JSON.parse(
  readFileSync(
    new URL("./fixtures/pool-host-samples.json", import.meta.url),
    "utf8",
  ),
);
const sample = (changes = {}) => ({
  at: 1000,
  load5: 2,
  available_gib: 96,
  pressure: "normal",
  swap_used_gib: 0,
  running_guests: 0,
  native_busy: false,
  ...changes,
});

test("checked-in numeric pool configuration matches validated defaults", () => {
  const checkedIn = JSON.parse(
    readFileSync(new URL("./pool.json", import.meta.url), "utf8"),
  );
  assert.deepEqual(checkedIn, POOL_DEFAULTS);
  assert.deepEqual(validatePoolConfig(), POOL_DEFAULTS);
  assert.deepEqual(validatePoolConfig({ max_guests: 2 }), {
    ...POOL_DEFAULTS,
    max_guests: 2,
  });
  assert.notEqual(validatePoolConfig(), POOL_DEFAULTS);
  assert.deepEqual(
    validatePoolConfig({
      slot_retry_limit: 1,
      slot_retry_window_seconds: 0.5,
      slot_retry_backoff_seconds: 0.25,
    }),
    {
      ...POOL_DEFAULTS,
      slot_retry_limit: 1,
      slot_retry_window_seconds: 0.5,
      slot_retry_backoff_seconds: 0.25,
    },
  );
  for (const input of [
    null,
    [],
    "4",
    { unexpected: 1 },
    { max_guests: 0 },
    { max_guests: 1.5 },
    { max_load5: Infinity },
    { memory_reserve_gib: -1 },
    { guest_memory_gib: 0 },
    { native_busy_slots: 5 },
    { native_busy_slots: 0.5 },
    { load_hysteresis: 12 },
    { max_swap_growth_gib: NaN },
    { swap_window_seconds: 0 },
    { sample_seconds: "15" },
    { heartbeat_seconds: 0 },
    { metrics_retention_days: 0 },
    ...[
      "slot_retry_limit",
      "slot_retry_window_seconds",
      "slot_retry_backoff_seconds",
    ].flatMap((key) =>
      [0, -1, Infinity, NaN, "3", null].map((value) => ({ [key]: value })),
    ),
    { slot_retry_limit: 1.5 },
    { slot_retry_limit: Number.MAX_SAFE_INTEGER + 1 },
  ])
    assert.throws(() => validatePoolConfig(input), TypeError);
});

test("healthy admission is limited by guest capacity and reserve memory", () => {
  assert.deepEqual(evaluateAdmission(sample()), {
    admit: true,
    reason: "healthy",
    free: 4,
    state: {
      load_blocked: false,
      swap_samples: [{ at: 1000, swap_used_gib: 0 }],
    },
  });
  assert.equal(evaluateAdmission(sample({ running_guests: 2 })).free, 2);
  assert.equal(evaluateAdmission(sample({ available_gib: 67 })).free, 2);
  assert.equal(evaluateAdmission(sample({ available_gib: 44 })).free, 1);
  assert.equal(
    evaluateAdmission(sample({ available_gib: 44 }), { guest_memory_gib: 6 })
      .free,
    2,
  );
  assert.equal(
    evaluateAdmission(sample({ native_busy: true, running_guests: 2 })).free,
    1,
  );
});

for (const [reason, changes] of [
  ["load", { load5: 13 }],
  ["load", { load5: 12 }],
  ["memory", { available_gib: 43.99 }],
  ["memory", { available_gib: 31 }],
  ["pressure", { pressure: "warn" }],
  ["pressure", { pressure: "critical" }],
  ["capacity", { running_guests: 4 }],
  ["capacity", { native_busy: true, running_guests: 3 }],
]) {
  test(`refuse ${reason}: ${JSON.stringify(changes)}`, () => {
    const decision = evaluateAdmission(sample(changes));
    assert.equal(decision.admit, false);
    assert.equal(decision.free, 0);
    assert.equal(decision.reason, reason);
  });
}

test("load hysteresis holds 12.5 -> 10.5 and recovers at 9.9", () => {
  const high = evaluateAdmission(sample({ at: 0, load5: 12.5 }));
  const middle = evaluateAdmission(
    sample({ at: 15, load5: 10.5 }),
    {},
    high.state,
  );
  const boundary = evaluateAdmission(
    sample({ at: 30, load5: 10 }),
    {},
    middle.state,
  );
  const recovered = evaluateAdmission(
    sample({ at: 45, load5: 9.9 }),
    {},
    boundary.state,
  );
  assert.equal(high.reason, "load");
  assert.equal(middle.reason, "load");
  assert.equal(boundary.reason, "load");
  assert.equal(recovered.reason, "healthy");
  assert.equal(recovered.state.load_blocked, false);
  assert.equal(evaluateAdmission(sample({ load5: 10.5 })).admit, true);
});

test("swap growth uses the window minimum and accepts the exact limit", () => {
  let state;
  for (const [at, swap_used_gib] of [
    [0, 2],
    [15, 1],
    [30, 2],
  ])
    state = evaluateAdmission(sample({ at, swap_used_gib }), {}, state).state;
  const before = structuredClone(state);
  const grown = evaluateAdmission(
    sample({ at: 45, swap_used_gib: 2.01 }),
    {},
    state,
  );
  assert.equal(grown.reason, "swap");
  assert.equal(grown.admit, false);
  assert.equal(grown.free, 0);
  assert.deepEqual(state, before);
  assert.equal(
    evaluateAdmission(sample({ at: 45, swap_used_gib: 2 }), {}, state).admit,
    true,
  );
});

test("swap history keeps one predecessor, expires old growth, and stays bounded", () => {
  let state;
  for (let at = 0; at <= 300; at += 15)
    state = evaluateAdmission(sample({ at }), {}, state).state;
  const grown = evaluateAdmission(
    sample({ at: 315, swap_used_gib: 1.5 }),
    {},
    state,
  );
  assert.equal(grown.reason, "swap");
  assert.equal(grown.state.swap_samples[0].at, 0);
  state = grown.state;
  for (let at = 330; at <= 615; at += 15) {
    const decision = evaluateAdmission(
      sample({ at, swap_used_gib: 1.5 }),
      {},
      state,
    );
    assert.equal(decision.reason, "swap");
    state = decision.state;
    assert.ok(state.swap_samples.length <= 22);
  }
  const recovered = evaluateAdmission(
    sample({ at: 630, swap_used_gib: 1.5 }),
    {},
    state,
  );
  assert.equal(recovered.reason, "healthy");
  assert.equal(recovered.state.swap_samples[0].at, 315);
});

test("invalid samples and backwards observations safely refuse admission", () => {
  for (const invalid of [
    null,
    undefined,
    ...[
      "at",
      "load5",
      "available_gib",
      "swap_used_gib",
      "running_guests",
    ].flatMap((key) =>
      [NaN, Infinity, -1, "1", undefined].map((value) =>
        sample({ [key]: value }),
      ),
    ),
    sample({ running_guests: 0.5 }),
    sample({ pressure: "unknown" }),
    sample({ native_busy: "false" }),
  ]) {
    const decision = evaluateAdmission(invalid);
    assert.equal(decision.reason, "sample");
    assert.equal(decision.admit, false);
    assert.equal(decision.free, 0);
  }
  const { state } = evaluateAdmission(sample());
  const before = structuredClone(state);
  assert.equal(
    evaluateAdmission(sample({ at: 999 }), {}, state).reason,
    "sample",
  );
  assert.deepEqual(state, before);
  for (const invalid of [
    { swap_samples: "invalid" },
    { swap_samples: [{ at: 900, swap_used_gib: NaN }] },
    {
      swap_samples: [
        { at: 900, swap_used_gib: 0 },
        { at: 800, swap_used_gib: 0 },
      ],
    },
  ])
    assert.equal(evaluateAdmission(sample(), {}, invalid).reason, "sample");
});

test("parse recorded Darwin output with its page size and five-minute load", () => {
  const context = { at: 1000, running_guests: 2, native_busy: false };
  const parsed = parseHostSample(fixture.raw, context);
  assert.deepEqual(parsed, {
    at: 1000,
    ...fixture.expected,
    running_guests: 2,
    native_busy: false,
  });
  assert.equal(evaluateAdmission(parsed).reason, "load");
});

test("parse both Darwin pressure forms and binary swap units", () => {
  const context = { at: 0, running_guests: 0, native_busy: false };
  for (const [pressure, expected] of [
    ["1\n", "normal"],
    ["2\n", "warn"],
    ["kern.memorystatus_vm_pressure_level: 4\n", "critical"],
  ])
    assert.equal(
      parseHostSample({ ...fixture.raw, pressure }, context).pressure,
      expected,
    );
  for (const [used, expected] of [
    ["1073741824B", 1],
    ["1048576K", 1],
    ["1536.00M", 1.5],
    ["2.25G", 2.25],
  ])
    assert.equal(
      parseHostSample(
        {
          ...fixture.raw,
          swapusage: `vm.swapusage: total = 4.00G used = ${used} free = 2.00G (encrypted)\n`,
        },
        context,
      ).swap_used_gib,
      expected,
    );
  const vm_stat =
    "Mach Virtual Memory Statistics: (page size of 4096 bytes)\nPages free: 1048576.\nPages inactive: 1048576.\nPages speculative: 1048576.\nPages purgeable: 1048576.\n";
  assert.equal(
    parseHostSample({ ...fixture.raw, vm_stat }, context).available_gib,
    12,
  );
});

test("missing or malformed host readings refuse rather than becoming zero", () => {
  const context = { at: 0, running_guests: 0, native_busy: false };
  for (const field of ["loadavg", "vm_stat", "pressure", "swapusage"])
    for (const value of [undefined, "", "invalid"])
      assert.equal(
        evaluateAdmission(
          parseHostSample({ ...fixture.raw, [field]: value }, context),
        ).reason,
        "sample",
      );
});
