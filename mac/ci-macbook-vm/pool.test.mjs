import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";

import {
  acquireLock,
  agentLabel,
  launchAgentPlist,
  lockOwner,
  main,
  processStart,
  stageFirewall,
} from "./cli.mjs";
import { buildGolden, goldenName, provisionInput } from "./golden.mjs";
import {
  MacosGuestPlaces,
  NO_MACOS_GUEST_PLACE,
} from "./macos-guest-places.mjs";
import { heartbeatValue, loadConfig, VmPool } from "./pool.mjs";
import { CommandError, GitHub, Tart } from "./tart.mjs";

const BASE = JSON.parse(
  fs.readFileSync(new URL("./pool.example.json", import.meta.url), "utf8"),
);
const LINUX = JSON.parse(
  fs.readFileSync(
    new URL("./pool-linux.example.json", import.meta.url),
    "utf8",
  ),
);
const PINS = JSON.parse(
  fs.readFileSync(new URL("./pins.json", import.meta.url), "utf8"),
).profiles.macos;
const CLONE_PREFIX = loadConfig(BASE).profile.prefix;
const flush = () => new Promise((resolve) => setImmediate(resolve));
const deferred = () => {
  let resolve;
  const promise = new Promise((r) => (resolve = r));
  return { promise, resolve };
};
const healthy = (running) => ({
  at: 1,
  load5: 4,
  available_gib: 96,
  pressure: "normal",
  swap_used_gib: 0,
  running_guests: running,
  native_busy: false,
});

function world(t, overrides = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-test-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const clock = { now: 1_800_000_000_000 };
  const vms = new Map([["cpvm-golden-x", { state: "stopped" }]]);
  const runners = new Map();
  const calls = [];
  const heartbeats = [];
  const runnerExits = [];
  let nextId = 100;
  const late = [];
  const tart = {
    list: async () => [...vms].map(([name, vm]) => ({ name, ...vm })),
    exists: async (name) => vms.has(name),
    clone: async (from, name) => {
      calls.push(["clone", from, name]);
      if (overrides.cloneFails) throw new CommandError("tart_clone_failed");
      vms.set(name, { state: "stopped" });
    },
    configure: async (name, spec) => calls.push(["configure", name, spec]),
    boot: (name, options) => {
      calls.push(["boot", name, options.network]);
      if (overrides.bootExit !== undefined)
        return { pid: 1, exited: Promise.resolve(overrides.bootExit) };
      vms.get(name).state = "running";
      const exit = deferred();
      vms.get(name).exit = exit;
      return { pid: 1, exited: exit.promise };
    },
    exec: async (name, argv, options = {}) => {
      calls.push(["exec", name, argv, options.input]);
      if (overrides.bootExit !== undefined) return { code: 1 };
      if (argv[0].endsWith("/ci/start-runner")) {
        const exit = deferred();
        runnerExits.push(exit);
        return exit.promise;
      }
      return { code: 0, stdout: "", stderr: "" };
    },
    stop: async (name) => {
      calls.push(["stop", name]);
      vms.get(name)?.exit?.resolve(0);
    },
    delete: async (name) => {
      calls.push(["delete", name]);
      if (overrides.deleteFails) throw new CommandError("tart_delete_failed");
      vms.delete(name);
    },
  };
  const github = {
    jitConfig: async ({ name, labels }) => {
      const id = nextId++;
      runners.set(id, { name, labels, busy: false });
      if (overrides.jitLate) {
        runners.delete(id);
        late.push({ id, name }); // GitHub registers it after the client gave up
        throw new CommandError("github_api_failed");
      }
      if (overrides.jitLost) {
        runners.get(id).status = "offline";
        throw new CommandError("github_api_failed"); // reply lost, runner exists
      }
      if (overrides.jitInvalid) {
        const error = new CommandError("jit_config_invalid");
        error.runnerId = id;
        throw error;
      }
      return { id, config: `SklUY29uZmln${id}` };
    },
    runner: async (id) => runners.get(id) ?? null,
    runners: async () => {
      const listed = [...runners].map(([id, r]) => ({
        id,
        name: r.name,
        status: r.status ?? "online",
      }));
      if (overrides.jitLateLands)
        for (const { id, name } of late.splice(0))
          runners.set(id, { name, status: "offline" });
      return listed;
    },
    deleteRunner: async (id) => {
      calls.push(["deleteRunner", id]);
      if (overrides.deleteRunnerRefusals > 0) {
        overrides.deleteRunnerRefusals -= 1;
        throw new CommandError("github_api_failed", "HTTP 422");
      }
      runners.delete(id);
    },
    publish: async (variable, value) => heartbeats.push({ variable, value }),
  };
  let n = 0;
  const pool = new VmPool({
    root,
    config: loadConfig({ ...(overrides.base ?? BASE), ...overrides.config }),
    golden: "cpvm-golden-x",
    tart,
    github,
    sample: overrides.sample ?? (async (running) => healthy(running)),
    diskFree: overrides.diskFree ?? (() => 100),
    firewallAge: overrides.firewallAge ?? (() => 10),
    now: () => clock.now,
    wait: async (ms) => {
      clock.now += ms;
      await flush();
    },
    macosPlaces: overrides.macosPlaces,
    uuid: () => `0000000${++n}-aaaa-bbbb-cccc-dddddddddddd`,
    once: overrides.once ?? false,
  });
  const settle = async () => {
    for (let i = 0; i < 20; i += 1) await flush();
  };
  return {
    root,
    clock,
    vms,
    runners,
    calls,
    heartbeats,
    runnerExits,
    pool,
    settle,
  };
}

test("a job gets a fresh clone that is destroyed with its registration", async (t) => {
  const w = world(t);
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  assert.match(slot.name, new RegExp(`^${CLONE_PREFIX}[0-9a-f]{16}$`));
  assert.equal(slot.phase, "ready");
  assert.deepEqual(
    w.calls.filter(([verb]) => ["clone", "configure", "boot"].includes(verb)),
    [
      ["clone", "cpvm-golden-x", slot.name],
      ["configure", slot.name, { cpu: 6, memoryGib: 16 }],
      ["boot", slot.name, "nat"],
    ],
  );
  // The JIT config reaches the guest only on the agent's stdin.
  const start = w.calls.find(
    ([verb, , argv]) => verb === "exec" && argv[0].endsWith("start-runner"),
  );
  assert.deepEqual(start[2], ["/Users/admin/ci/start-runner"]);
  assert.equal(start[3], `SklUY29uZmln${slot.runnerId}`);
  const record = JSON.parse(
    fs.readFileSync(path.join(w.root, "active", `${slot.name}.json`), "utf8"),
  );
  assert.equal(record.runnerId, slot.runnerId);

  w.runnerExits[0].resolve({ code: 0, stdout: "", stderr: "" });
  await slot.done;
  assert.equal(w.vms.has(slot.name), false);
  assert.deepEqual(
    w.calls.slice(-3).map(([verb]) => verb),
    ["stop", "delete", "deleteRunner"],
  );
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
  const metrics = fs.readFileSync(
    path.join(w.root, "metrics", "2027-01-15.jsonl"),
    "utf8",
  );
  assert.match(
    metrics,
    /"type":"job","name":"ci-vm-c-[0-9a-f]{16}","outcome":"completed"/,
  );
});

test("back-to-back jobs use different clones; capacity caps admission", async (t) => {
  const w = world(t);
  await w.pool.tick();
  await w.settle();
  await w.pool.tick();
  await w.settle();
  assert.equal(w.pool.slots.size, 1, "one macOS slot");
  const [first] = w.pool.slots.values();
  w.runnerExits[0].resolve({ code: 0 });
  await first.done;
  await w.pool.tick();
  await w.settle();
  const [second] = w.pool.slots.values();
  assert.notEqual(second.name, first.name);
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 2);
});

test("heartbeat writes the configured variable at the configured cadence", async (t) => {
  const w = world(t);
  await w.pool.tick(); // admits; the guest is still cloning, so nothing is idle yet
  await w.settle();
  w.clock.now += 30_000;
  await w.pool.tick(); // inside the 60 s cadence: no write
  w.clock.now += 30_000;
  await w.pool.tick();
  assert.deepEqual(w.heartbeats, [
    {
      variable: "CI_MAC_VM_POOL",
      value: {
        v: 1,
        at: 1_800_000_000,
        free: 1,
        max: 1,
        labels: ["self-hosted", "macOS", "ARM64", "mac-vm"],
      },
    },
    {
      variable: "CI_MAC_VM_POOL",
      value: {
        v: 1,
        at: 1_800_000_060,
        free: 1,
        max: 1,
        labels: ["self-hosted", "macOS", "ARM64", "mac-vm"],
      },
    },
  ]);
  const [slot] = w.pool.slots.values();
  w.runners.get(slot.runnerId).busy = true;
  w.clock.now += 60_000;
  await w.pool.tick();
  assert.equal(w.heartbeats.at(-1).value.free, 0, "a busy guest is not free");
});

test("the pool reads the count its Tart takes places from before it offers room", async (t) => {
  const w = world(t, { config: { max_guests: 2 } });
  w.pool.tart.places = { free: async () => 0 };
  await w.pool.tick();
  assert.equal(w.heartbeats.at(-1).value.free, 0);
  assert.equal(w.pool.slots.size, 0);
  w.pool.tart.places = { free: async () => 1 };
  w.clock.now += 60_000;
  await w.pool.tick();
  assert.equal(w.pool.slots.size, 1);
});

test("another program's guest leaves this pool one macOS slot and its running job", async (t) => {
  let places = 1; // the other program holds the second one
  const w = world(t, {
    config: { max_guests: 2 },
    macosPlaces: async () => places,
  });
  await w.pool.tick();
  await w.settle();
  assert.equal(w.heartbeats.at(-1).value.free, 1);
  const [slot] = w.pool.slots.values();
  w.runners.get(slot.runnerId).busy = true;
  places = 0; // and this pool's guest holds the first
  w.clock.now += 60_000;
  await w.pool.tick();
  await w.settle();
  assert.equal(w.heartbeats.at(-1).value.free, 0);
  assert.deepEqual([...w.pool.slots.values()], [slot]);
  assert.equal(slot.outcome, undefined);
});

test("with no other holder the pool runs as many macOS guests as before", async (t) => {
  const w = world(t, {
    config: { max_guests: 2 },
    macosPlaces: async () => 2 - w.pool.slots.size,
  });
  for (let guest = 0; guest < 3; guest += 1) {
    await w.pool.tick();
    await w.settle();
  }
  assert.equal(w.pool.slots.size, 2);
});

test("a guest that is still cloning counts as a place already", async (t) => {
  const w = world(t, {
    config: { max_guests: 2 },
    macosPlaces: async () => 1,
  });
  w.pool.slots.set("cloning", { phase: "cloning" });
  await w.pool.tick();
  assert.equal(w.heartbeats.at(-1).value.free, 0);
  assert.equal(w.pool.slots.size, 1);
});

test("losing the race for the last place is no failed job and no backoff", async (t) => {
  const w = world(t, { bootExit: 75 });
  await w.pool.tick();
  const [slot] = w.pool.slots.values();
  await slot.done;
  assert.equal(slot.outcome, "no_capacity");
  assert.equal(w.runners.size, 0, "no runner was registered");
  assert.equal(w.vms.has(slot.name), false);
  await w.pool.tick();
  assert.equal(w.pool.slots.size, 1, "the next tick tries again");
});

test("an idle guest is replaced after the idle timeout", async (t) => {
  const w = world(t, { config: { idle_timeout_seconds: 600 } });
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  w.clock.now += 601_000;
  await w.pool.tick();
  await slot.done;
  assert.equal(w.vms.has(slot.name), false);
  assert.match(
    fs.readFileSync(path.join(w.root, "metrics", "2027-01-15.jsonl"), "utf8"),
    /"outcome":"idle_timeout"/,
  );
});

test("stop drains: idle guests retire, zero is published, run returns", async (t) => {
  const w = world(t);
  const running = w.pool.run();
  await w.settle();
  assert.equal(w.pool.slots.size, 1);
  fs.writeFileSync(path.join(w.root, "stop"), "");
  await running;
  assert.equal(w.pool.slots.size, 0);
  assert.equal(
    [...w.vms.keys()].some((name) => name.startsWith(CLONE_PREFIX)),
    false,
  );
  assert.equal(w.heartbeats.at(-1).value.free, 0);
});

test("once mode runs one job and exits", async (t) => {
  const w = world(t, { once: true });
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  // Later ticks leave the idle guest waiting for its job.
  for (const step of [60_000, 60_000]) {
    w.clock.now += step;
    await w.pool.tick();
  }
  assert.equal(slot.outcome, undefined);
  assert.equal(w.pool.slots.size, 1);
  assert.equal(
    w.heartbeats.at(-1).value.free,
    0,
    "once never advertises a second guest",
  );
  w.runnerExits[0].resolve({ code: 0 });
  await slot.done;
  assert.equal(slot.outcome, "completed");
  assert.equal(w.pool.slots.size, 0);
  await w.pool.tick();
  assert.equal(
    w.calls.filter(([verb]) => verb === "clone").length,
    1,
    "no second guest",
  );
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 1);
});

test("recover retires only recorded clones", async (t) => {
  const w = world(t);
  w.vms.set("ci-vm-c-0123456789abcdef", { state: "running" });
  w.vms.set("someone-elses-vm", { state: "running" });
  w.runners.set(7, { busy: false });
  fs.writeFileSync(
    path.join(w.root, "active", "ci-vm-c-0123456789abcdef.json"),
    JSON.stringify({ name: "ci-vm-c-0123456789abcdef", runnerId: 7 }),
  );
  await w.pool.recover();
  assert.deepEqual([...w.vms.keys()].sort(), [
    "cpvm-golden-x",
    "someone-elses-vm",
  ]);
  assert.equal(w.runners.has(7), false);
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
});

test("a cleanup failure keeps the record and halts admission", async (t) => {
  const w = world(t, { deleteFails: true });
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  w.runnerExits[0].resolve({ code: 0 });
  await slot.done;
  assert.equal(w.pool.halted, true);
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), [
    `${slot.name}.json`,
  ]);
  await w.pool.tick();
  assert.equal(w.pool.slots.size, 0);
  assert.equal(w.heartbeats.at(-1).value.free, 0);
});

test("config refuses more than two macOS guests and unknown keys", () => {
  assert.throws(
    () => loadConfig({ ...BASE, max_guests: 3 }),
    /two-guest macOS license/,
  );
  assert.throws(
    () => loadConfig({ ...BASE, guest_dirs: [] }),
    /Unknown pool configuration/,
  );
  assert.equal(loadConfig(BASE).governor.native_busy_slots, 0);
  assert.deepEqual(heartbeatValue(loadConfig(BASE), 0, 61_999), {
    v: 1,
    at: 61,
    free: 0,
    max: 1,
    labels: ["self-hosted", "macOS", "ARM64", "mac-vm"],
  });
});

test("Tart and gh argv: no host shares, scrubbed env, bodies on stdin", async () => {
  const seen = [];
  const run = async (file, args, options) => {
    seen.push({ file, args, options });
    if (
      args.includes("actions/runners/generate-jitconfig") ||
      args.some((a) => a.endsWith("generate-jitconfig"))
    )
      return {
        code: 0,
        stdout: JSON.stringify({
          runner: { id: 5, name: "ci-vm-c-1" },
          encoded_jit_config: "QUJD",
        }),
        stderr: "",
      };
    return { code: 0, stdout: "", stderr: "" };
  };
  const started = [];
  const tart = new Tart({
    binary: "/t/tart",
    home: "/t/home",
    run,
    start: (file, args) => started.push(args),
  });
  tart.boot("ci-vm-c-1", { log: "/dev/null" });
  assert.deepEqual(started[0], [
    "run",
    "ci-vm-c-1",
    "--no-graphics",
    "--no-audio",
    "--no-clipboard",
    "--no-usb-accessories",
  ]);
  tart.boot("ci-vm-c-1", { network: "softnet", log: "/dev/null" });
  assert.equal(started[1].at(-1), "--net-softnet");
  // A pool of macOS guests starts them through the shared count.
  let launched;
  new Tart({
    binary: "/t/tart",
    home: "/t/home",
    start: (file, args) => (launched = [file, ...args]),
    places: { launch: (file, args) => ({ file: "/bin/sh", args: [file, ...args] }) },
  }).boot("ci-vm-c-1", { log: "/dev/null" });
  assert.deepEqual(launched.slice(0, 4), [
    "/bin/sh",
    "/t/tart",
    "run",
    "ci-vm-c-1",
  ]);
  await tart.exec("ci-vm-c-1", ["/x"], { input: "secret" });
  assert.deepEqual(seen[0].args, ["exec", "-i", "ci-vm-c-1", "/x"]);
  assert.deepEqual(Object.keys(seen[0].options.env).sort(), [
    "HOME",
    "LANG",
    "PATH",
    "TART_HOME",
  ]);

  const github = new GitHub({ gh: "/g/gh", repo: "o/r", run });
  assert.deepEqual(
    await github.jitConfig({
      name: "ci-vm-c-1",
      labels: ["self-hosted"],
      runnerGroupId: 1,
    }),
    { id: 5, config: "QUJD" },
  );
  const post = seen.at(-1);
  assert.equal(post.args.includes("--input"), true);
  assert.deepEqual(JSON.parse(post.options.input), {
    name: "ci-vm-c-1",
    runner_group_id: 1,
    labels: ["self-hosted"],
    work_folder: "_work",
  });
  await assert.rejects(
    new GitHub({
      gh: "/g/gh",
      repo: "o/r",
      run: async () => ({
        code: 0,
        stdout:
          '{"runner":{"id":5,"name":"other"},"encoded_jit_config":"QUJD"}',
      }),
    }).jitConfig({ name: "ci-vm-c-1", labels: [], runnerGroupId: 1 }),
    /jit_config_invalid/,
  );
});

test("golden name tracks every pin; provisioning exports are quoted literals", () => {
  const name = goldenName(PINS, "script");
  assert.match(name, /^ci-vm-golden-[0-9a-f]{12}$/);
  const bumped = structuredClone(PINS);
  bumped.guest.node.version = "26.12.2";
  assert.notEqual(goldenName(bumped, "script"), name);
  // A bigger guest disk is a new golden; the one in use keeps its name.
  assert.notEqual(goldenName(PINS, "script", 100), name);
  assert.notEqual(
    goldenName(PINS, "script", 100),
    goldenName(PINS, "script", 120),
  );
  assert.equal(goldenName(PINS, "script", undefined), name);
  assert.match(
    provisionInput(PINS, "body"),
    /^export PIN_NODE_VERSION='26\.15\.1'$/m,
  );
  const hostile = structuredClone(PINS);
  hostile.guest.node.url = "https://x/$(id)";
  assert.throws(() => provisionInput(hostile, "body"), /pin_invalid/);
});

test("Linux golden bakes the git and curl download stall guards", (t) => {
  const script = fs.readFileSync(
    new URL("./guest-provision-linux.sh", import.meta.url),
    "utf8",
  );
  const fn = script.match(/^bake_network_guards\(\) \{\n[\s\S]*?^\}\n/m)?.[0];
  assert.ok(fn, "bake_network_guards is defined");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-guards-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const gitconfig = path.join(dir, "gitconfig");
  execFileSync("/bin/bash", [
    "-c",
    `set -euo pipefail\n${fn}bake_network_guards "$1" "$2"`,
    "guards",
    dir,
    gitconfig,
  ]);
  const value = (key) =>
    execFileSync("git", ["config", "--file", gitconfig, key], {
      encoding: "utf8",
    }).trim();
  assert.deepEqual(
    [value("http.lowSpeedLimit"), value("http.lowSpeedTime")],
    ["1000", "60"],
  );
  assert.deepEqual(
    fs
      .readFileSync(path.join(dir, ".curlrc"), "utf8")
      .split("\n")
      .filter((line) => line && !line.startsWith("#")),
    ["connect-timeout = 30", "speed-limit = 1000", "speed-time = 60"],
  );
});

test("LaunchAgent runs the installed copy and restarts only after a crash", () => {
  const plist = launchAgentPlist("/r/a b", {
    node: "/n/node",
    label: agentLabel(loadConfig(BASE)),
  });
  assert.match(plist, /<string>local\.ci-runners\.mac-pool<\/string>/);
  assert.match(plist, /<string>\/n\/node<\/string>/);
  assert.equal(
    agentLabel(loadConfig({ ...LINUX, launch_agent_prefix: "com.example.ci" })),
    "com.example.ci.linux",
  );
  assert.match(
    launchAgentPlist("/r", {
      node: "/n/node",
      label: agentLabel(loadConfig(LINUX)),
    }),
    /<string>local\.ci-runners\.mac-pool\.linux<\/string>/,
  );
  assert.throws(
    () => launchAgentPlist("/r", { node: "node", label: "x.y" }),
    /launch_agent_node_path/,
  );
  assert.match(
    plist,
    /<string>\/r\/a b\/source\/ci-macbook-vm\/cli\.mjs<\/string>\n {4}<string>run<\/string>/,
  );
  assert.match(plist, /<key>SuccessfulExit<\/key>\n {4}<false\/>/);
});

test("Linux guests keep the heartbeat contract and their own prepare steps", async (t) => {
  const config = loadConfig(LINUX);
  assert.equal(config.variable, "CI_MAC_LINUX_POOL");
  assert.deepEqual(heartbeatValue(config, 2, 1_000), {
    v: 1,
    at: 1,
    free: 2,
    max: 2,
    labels: ["self-hosted", "Linux", "ARM64", "mac-linux-vm"],
  });
  assert.throws(
    () => loadConfig({ ...LINUX, max_guests: 5 }),
    /Linux guest limit/,
  );
  assert.throws(() => loadConfig({ ...LINUX, os: "windows" }), /os/);

  const w = world(t, { base: LINUX });
  for (let i = 0; i < 3; i += 1) {
    await w.pool.tick();
    await w.settle();
  }
  const names = [...w.pool.slots.keys()];
  assert.equal(names.length, 2, "two Linux slots, no third");
  for (const name of names) assert.match(name, /^ci-vm-l-[0-9a-f]{16}$/);
  const prepare = w.calls.find(
    ([verb, , argv]) => verb === "exec" && argv[0] === "/bin/bash",
  );
  assert.match(prepare[3], /sudo -n hostnamectl set-hostname ci-vm-l-/);
  assert.match(prepare[3], /then exit 65; fi/);
  assert.match(prepare[3], /test -x \/home\/admin\/ci\/start-runner/);
  const starts = w.calls.filter(
    ([verb, , argv]) => verb === "exec" && argv[0].endsWith("start-runner"),
  );
  assert.deepEqual(
    starts.map(([, , argv]) => argv),
    [["/home/admin/ci/start-runner"], ["/home/admin/ci/start-runner"]],
  );
  assert.deepEqual(w.calls.find(([verb]) => verb === "configure")[2], {
    cpu: 4,
    memoryGib: 12,
  });
});

test("a failed slot pauses admission for the failure backoff", async (t) => {
  const w = world(t, { cloneFails: true });
  const clones = () => w.calls.filter(([verb]) => verb === "clone").length;
  await w.pool.tick();
  await w.settle();
  assert.equal(clones(), 1);
  assert.equal(w.pool.slots.size, 0, "the failed slot retired");
  w.clock.now += 119_000;
  await w.pool.tick();
  assert.equal(clones(), 1, "no new clone inside the 120 s backoff");
  assert.match(
    fs.readFileSync(path.join(w.root, "metrics", "2027-01-15.jsonl"), "utf8"),
    /"reason":"retry"/,
  );
  w.clock.now += 1_000;
  await w.pool.tick();
  await w.settle();
  assert.equal(clones(), 2);
});

test("a runner DELETE refused while it deregisters is retried, not a cleanup failure", async (t) => {
  const w = world(t, { deleteRunnerRefusals: 2 });
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  w.runnerExits[0].resolve({ code: 0 });
  await slot.done;
  assert.equal(w.pool.halted, false);
  assert.equal(w.calls.filter(([verb]) => verb === "deleteRunner").length, 3);
  assert.equal(w.runners.has(slot.runnerId), false);
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
});

test("a runner that is already gone counts as retired", async (t) => {
  const w = world(t, { deleteRunnerRefusals: 9 });
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  w.runners.delete(slot.runnerId); // GitHub removed the ephemeral runner itself
  w.runnerExits[0].resolve({ code: 0 });
  await slot.done;
  assert.equal(w.pool.halted, false);
  assert.equal(w.calls.filter(([verb]) => verb === "deleteRunner").length, 1);
});

test("losing the last free slot is published at once, inside the cadence", async (t) => {
  const w = world(t);
  await w.pool.tick(); // free: 1 published; the guest starts cloning
  await w.settle();
  w.clock.now += 15_000;
  await w.pool.tick(); // the guest is ready and idle: still free 1, cadence not due
  assert.equal(w.heartbeats.length, 1);
  const [slot] = w.pool.slots.values();
  w.runners.get(slot.runnerId).busy = true;
  w.clock.now += 15_000;
  await w.pool.tick(); // 30 s after the last write, well inside 45 s
  assert.equal(w.heartbeats.length, 2);
  assert.equal(w.heartbeats[1].value.free, 0);
});

test("a halted run publishes zero, throws, and recover finishes the cleanup", async (t) => {
  const w = world(t, { deleteFails: true });
  const running = w.pool.run();
  await w.settle();
  w.runnerExits[0].resolve({ code: 0 });
  await assert.rejects(running, /cleanup_failed/);
  assert.equal(w.heartbeats.at(-1).value.free, 0);
  const [record] = fs.readdirSync(path.join(w.root, "active"));
  assert.match(record, /^ci-vm-c-/);
});

test("a JIT registration that fails validation is still deleted", async (t) => {
  const w = world(t, { jitInvalid: true });
  await w.pool.tick();
  await w.settle();
  assert.equal(w.pool.slots.size, 0);
  assert.equal(
    w.runners.size,
    0,
    "the registered-but-invalid runner was deleted",
  );
  assert.equal(w.pool.halted, false);
});

test("a runner DELETE that keeps failing leaves a pending record, not a halt", async (t) => {
  const w = world(t, { deleteRunnerRefusals: 5 });
  await w.pool.tick();
  await w.settle();
  const [slot] = w.pool.slots.values();
  w.runnerExits[0].resolve({ code: 0 });
  await slot.done;
  assert.equal(w.pool.halted, false);
  assert.equal(w.vms.has(slot.name), false);
  const file = path.join(w.root, "active", `${slot.name}.json`);
  assert.equal(
    JSON.parse(fs.readFileSync(file, "utf8")).phase,
    "runner_pending",
  );
  await w.pool.tick(); // the refusals are spent: the next tick retires it
  assert.equal(fs.existsSync(file), false);
  assert.equal(w.runners.has(slot.runnerId), false);
});

test("recover continues past a failing record and sweeps offline orphans", async (t) => {
  const w = world(t);
  const dir = path.join(w.root, "active");
  w.runners.set(7, { name: "ci-vm-c-00000000000000aa", status: "offline" });
  w.runners.set(8, { name: "ci-vm-c-00000000000000bb", status: "online" });
  w.runners.set(9, { name: "macbook-ci-pool-c-x", status: "offline" });
  w.vms.set("ci-vm-c-00000000000000cc", { state: "running" });
  fs.writeFileSync(
    path.join(dir, "ci-vm-c-00000000000000cc.json"),
    JSON.stringify({ name: "ci-vm-c-00000000000000cc" }),
  );
  w.vms.set("ci-vm-c-00000000000000dd", { state: "running" });
  fs.writeFileSync(
    path.join(dir, "ci-vm-c-00000000000000dd.json"),
    JSON.stringify({ name: "ci-vm-c-00000000000000dd" }),
  );
  const realDelete = w.pool.tart.delete;
  w.pool.tart.delete = async (name) => {
    if (name.endsWith("cc")) throw new CommandError("tart_delete_failed");
    return realDelete(name);
  };
  await assert.rejects(w.pool.recover(), /tart_delete_failed/);
  assert.equal(
    w.vms.has("ci-vm-c-00000000000000dd"),
    false,
    "later record still recovered",
  );
  assert.deepEqual(fs.readdirSync(dir), ["ci-vm-c-00000000000000cc.json"]);
  assert.deepEqual(
    [...w.runners.keys()].sort(),
    [8, 9],
    "only the offline ci-vm-c orphan is deleted",
  );
});

test("F1: recover retires a runner whose record lost its ID mid-registration", async (t) => {
  const w = world(t);
  const name = "ci-vm-c-00000000000000ee";
  w.runners.set(41, { name, status: "offline" });
  fs.writeFileSync(
    path.join(w.root, "active", `${name}.json`),
    JSON.stringify({ name, phase: "registering", runnerId: null }),
  );
  await w.pool.recover();
  assert.equal(w.runners.has(41), false);
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
});

test("F2: a failed registration's ID is kept on disk when the VM delete fails", async (t) => {
  const w = world(t, { jitInvalid: true, deleteFails: true });
  await w.pool.tick();
  await w.settle();
  assert.equal(w.pool.halted, true);
  const [file] = fs.readdirSync(path.join(w.root, "active"));
  const record = JSON.parse(
    fs.readFileSync(path.join(w.root, "active", file), "utf8"),
  );
  assert.equal(record.runnerId, 100);
});

test("F3: a lost JIT reply still retires the registered runner by name", async (t) => {
  const w = world(t, { jitLost: true });
  await w.pool.tick();
  await w.settle();
  assert.equal(w.pool.slots.size, 0);
  assert.equal(w.runners.size, 0, "found by name and deleted");
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
});

test("F4: a stop during a tick's awaits admits nothing and advertises nothing", async (t) => {
  const gate = deferred();
  const w = world(t, {
    sample: async (running) => {
      await gate.promise;
      return healthy(running);
    },
  });
  const ticking = w.pool.tick();
  await w.settle();
  w.pool.signalled = true; // SIGTERM lands while the sample is in flight
  gate.resolve();
  await ticking;
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 0);
  assert.equal(
    w.heartbeats.every(({ value }) => value.free === 0),
    true,
  );
});

test("F5: an unreadable record is retired by its file name", async (t) => {
  const w = world(t);
  const name = "ci-vm-c-00000000000000ff";
  w.vms.set(name, { state: "running" });
  w.runners.set(51, { name, status: "offline" });
  fs.writeFileSync(path.join(w.root, "active", `${name}.json`), "");
  await w.pool.recover();
  assert.equal(w.vms.has(name), false);
  assert.equal(w.runners.has(51), false);
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
});

test("a tick landing just before the cadence still writes the heartbeat", async (t) => {
  const w = world(t);
  await w.pool.tick();
  await w.settle();
  const writes = w.heartbeats.length;
  w.clock.now += 44_900; // the 45 s tick, 100 ms early
  await w.pool.tick();
  assert.equal(w.heartbeats.length, writes + 1);
});

test("N2: a JIT POST that lands after the first lookup is retired on a later tick", async (t) => {
  const w = world(t, { jitLate: true, jitLateLands: true });
  await w.pool.tick();
  await w.settle();
  assert.equal(w.pool.slots.size, 0);
  const [file] = fs.readdirSync(path.join(w.root, "active"));
  const record = JSON.parse(
    fs.readFileSync(path.join(w.root, "active", file), "utf8"),
  );
  assert.equal(record.phase, "runner_pending");
  assert.equal(
    w.runners.size,
    1,
    "the late registration appeared after the lookup",
  );
  w.clock.now += 15_000;
  await w.pool.tick();
  assert.equal(w.runners.size, 0);
  assert.deepEqual(fs.readdirSync(path.join(w.root, "active")), []);
});

test("N2: an uncertain registration that never appears is dropped after the grace", async (t) => {
  const w = world(t, { jitLate: true });
  await w.pool.tick();
  await w.settle();
  const [first] = fs.readdirSync(path.join(w.root, "active"));
  const file = path.join(w.root, "active", first);
  w.clock.now += 300_000;
  await w.pool.retryPendingRunners();
  assert.equal(fs.existsSync(file), true, "inside the 600 s grace");
  w.clock.now += 301_000;
  await w.pool.retryPendingRunners();
  assert.equal(fs.existsSync(file), false);
});

test("N3: a crash at the booting phase leaves its runner to the orphan sweep", async (t) => {
  const w = world(t);
  const name = "ci-vm-c-0000000000000aaa";
  w.runners.set(61, { name, status: "offline" });
  fs.writeFileSync(
    path.join(w.root, "active", `${name}.json`),
    JSON.stringify({ name, phase: "booting", runnerId: null }),
  );
  await w.pool.recover();
  assert.equal(w.runners.has(61), false);
});

test("the registering phase is on disk before the JIT POST", async (t) => {
  const w = world(t);
  const phases = [];
  const jit = w.pool.github.jitConfig;
  w.pool.github.jitConfig = async (args) => {
    phases.push(
      JSON.parse(
        fs.readFileSync(
          path.join(w.root, "active", `${args.name}.json`),
          "utf8",
        ),
      ).phase,
    );
    return jit(args);
  };
  await w.pool.tick();
  await w.settle();
  assert.deepEqual(phases, ["registering"]);
});

test("N6: a golden build that fails after cloning deletes its build VM", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-golden-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const vms = new Set([PINS.base.ref]);
  const tart = {
    exists: async (name) => vms.has(name),
    clone: async (from, name) => vms.add(name),
    configure: async () => {
      throw new CommandError("tart_set_failed");
    },
    stop: async () => {},
    delete: async (name) => vms.delete(name),
  };
  await assert.rejects(
    buildGolden({
      root,
      tart,
      pins: PINS,
      script: "true",
      wait: async () => {},
    }),
    /tart_set_failed/,
  );
  assert.deepEqual([...vms], [PINS.base.ref]);
});

test("a golden build without a place says so and deletes its build VM", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-golden-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const vms = new Set([PINS.base.ref]);
  const tart = {
    exists: async (name) => vms.has(name),
    clone: async (from, name) => vms.add(name),
    configure: async () => {},
    boot: () => ({
      exited: Promise.resolve(NO_MACOS_GUEST_PLACE),
      kill: () => {},
    }),
    exec: async () => ({ code: 1, stdout: "", stderr: "" }),
    stop: async () => {},
    delete: async (name) => vms.delete(name),
  };
  await assert.rejects(
    buildGolden({
      root,
      tart,
      pins: PINS,
      script: "true",
      wait: async () => {},
    }),
    /no_capacity/,
  );
  assert.deepEqual([...vms], [PINS.base.ref]);
});

test("a failed golden build ends its own guest when Tart cannot, and no other", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-golden-"));
  fs.mkdirSync(path.join(root, "logs"));
  const binary = path.join(root, "tart");
  fs.writeFileSync(binary, "#!/bin/sh\nexec /usr/bin/tail -f /dev/null\n", {
    mode: 0o755,
  });
  const vms = new Set([PINS.base.ref]);
  const answers = {
    list: () => [...vms].map((Name) => ({ Name })),
    clone: (from, name) => vms.add(name),
    delete: (name) => vms.delete(name),
  };
  const tart = new Tart({
    binary,
    home: root,
    toolsBin: root,
    run: async (file, [command, ...rest]) => ({
      // The guest answers, then its provisioning fails, and so does its stop.
      code: command === "stop" || rest.includes("-i") ? 1 : 0,
      stdout: JSON.stringify(answers[command]?.(...rest) ?? null),
      stderr: "",
    }),
  });
  const other = tart.boot("ci-vm-job", { log: path.join(root, "job.log") });
  const guests = [other];
  t.after(() => {
    for (const guest of guests) guest.kill();
    fs.rmSync(root, { recursive: true, force: true });
  });
  const killed = [];
  const boot = tart.boot.bind(tart);
  tart.boot = (...args) => {
    const guest = boot(...args);
    guests.push(guest);
    return { ...guest, kill: () => (killed.push(guest.pid), guest.kill()) };
  };
  await assert.rejects(
    buildGolden({
      root,
      tart,
      pins: PINS,
      script: "true",
      wait: async () => {},
    }),
    /golden_provision_failed/,
  );
  assert.deepEqual(killed, [guests[1].pid]);
  await guests[1].exited;
  assert.throws(() => process.kill(guests[1].pid, 0), /ESRCH/);
  // A killed child that is not reaped yet still answers a signal; ps shows Z.
  const state = execFileSync("ps", ["-o", "stat=", "-p", String(other.pid)]);
  assert.match(String(state), /^[^Z]/, "the other guest still runs");
});

test("the golden command takes a place for a macOS guest and none for Linux", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-golden-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  // Stopped short of this machine's own folder.
  const launch = t.mock.method(
    MacosGuestPlaces.prototype,
    "launch",
    (file, args) => ({ file, args }),
  );
  const version = JSON.parse(
    fs.readFileSync(new URL("./pins.json", import.meta.url), "utf8"),
  ).tart.version;
  const taken = [];
  for (const name of ["pool.example.json", "pool-linux.example.json"]) {
    const dir = path.join(root, name);
    const bin = path.join(dir, `tools/tart-${version}/tart.app/Contents/MacOS`);
    fs.mkdirSync(bin, { recursive: true });
    execFileSync("mkfifo", [path.join(dir, "up")]);
    // `exec` waits on the pipe until the guest is up; `stop` ends the guest.
    fs.writeFileSync(
      path.join(bin, "tart"),
      `#!/bin/sh
case "$1 $3" in
  "list "*) echo "[]" ;;
  "run "*) echo $$ >"${dir}/up"; exec /usr/bin/tail -f /dev/null ;;
  "exec /usr/bin/true") read -r pid <"${dir}/up"; echo "$pid" >"${dir}/pid" ;;
  "stop "*) read -r pid <"${dir}/pid"; kill "$pid" ;;
esac
`,
      { mode: 0o755 },
    );
    const config = new URL(`./${name}`, import.meta.url);
    await main(["golden", "--config", config.pathname, "--root", dir], {
      out: { write: () => {} },
    });
    taken.push(launch.mock.calls.map((call) => call.arguments[1][0]));
  }
  assert.deepEqual(taken, [["run"], ["run"]]);
});

test("the controller lock: stale and empty locks are taken, a live one is refused", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-lock-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const file = path.join(root, "lock");
  fs.writeFileSync(
    file,
    JSON.stringify({ pid: process.pid, start: "Thu Jan  1 00:00:00 1970" }),
  );
  const release = acquireLock(root); // same PID, different start: PID reuse
  assert.throws(() => acquireLock(root), /already running/);
  release();
  assert.equal(fs.existsSync(file), false);
  fs.writeFileSync(file, "");
  acquireLock(root)();
  assert.deepEqual(fs.readdirSync(root), []);
});

test("N8: the lock fails closed when ps cannot read a live owner's start", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-lock-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const failing = () => {
    throw new Error("ps: fork failed");
  };
  const release = acquireLock(root);
  // A second starter whose ps fails must not judge the live lock stale.
  assert.equal(
    lockOwner(path.join(root, "lock"), { start: failing }).alive,
    true,
  );
  assert.throws(
    () => acquireLock(root, { start: failing }),
    /fork failed|already running/,
  );
  release();
  // Without its own start time a controller refuses to start at all.
  assert.throws(() => acquireLock(root, { start: failing }), /fork failed/);
  assert.equal(fs.existsSync(path.join(root, "lock")), false);
});

test("L1: the lock's start time does not depend on the prober's zone or locale", () => {
  const seen = [];
  processStart(42, (file, args, options) => {
    seen.push(options.env);
    return " Mon Nov  2 22:00:00 2026\n";
  });
  assert.deepEqual(seen, [{ PATH: "/usr/bin:/bin", LC_ALL: "C", TZ: "UTC" }]);
  const before = process.env.TZ;
  try {
    process.env.TZ = "Asia/Tokyo";
    const tokyo = processStart(process.pid);
    process.env.TZ = "UTC";
    assert.equal(processStart(process.pid), tokyo);
  } finally {
    if (before === undefined) delete process.env.TZ;
    else process.env.TZ = before;
  }
});

test("admission refuses a new guest below the free-disk floor", async (t) => {
  let free = 29.5;
  const w = world(t, { diskFree: () => free });
  await w.pool.tick();
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 0);
  assert.equal(w.heartbeats.at(-1).value.free, 0);
  assert.match(
    fs.readFileSync(path.join(w.root, "metrics", "2027-01-15.jsonl"), "utf8"),
    /"reason":"disk"/,
  );
  free = 30;
  w.clock.now += 15_000;
  await w.pool.tick();
  await w.settle();
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 1);
});

test("an unreadable disk sample refuses admission", async (t) => {
  const w = world(t, {
    diskFree: () => {
      throw new Error("statfs failed");
    },
  });
  await w.pool.tick();
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 0);
});

test("the staged guest firewall matches the hashes its sudo command checks", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-fw-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { dir, command } = stageFirewall(root, loadConfig(BASE));
  const names = fs.readdirSync(dir).sort();
  assert.deepEqual(names, [
    "apply.sh",
    "install.sh",
    "local.ci-runners.guest-firewall.plist",
    "tart-guests.pf.conf",
    "uninstall.sh",
  ]);
  for (const name of names) {
    const digest = createHash("sha256")
      .update(fs.readFileSync(path.join(dir, name)))
      .digest("hex");
    assert.ok(command.includes(`${digest}  ${name}`), name);
  }
  // Root takes over first; verification runs on a root-only copy.
  assert.match(
    command,
    /^sudo \/bin\/bash -c 'export PATH=\/usr\/bin:\/bin:\/usr\/sbin:\/sbin; /,
  );
  assert.match(
    command,
    /mktemp -d.*\| \/usr\/bin\/shasum -a 256 -c; \/bin\/bash "\$t\/install\.sh"'$/,
  );
});

test("with the firewall gate on, admission needs a freshly applied anchor", async (t) => {
  let age = 2_000;
  const w = world(t, {
    config: { guest_firewall_max_age_seconds: 900 },
    firewallAge: () => age,
  });
  await w.pool.tick();
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 0);
  assert.match(
    fs.readFileSync(path.join(w.root, "metrics", "2027-01-15.jsonl"), "utf8"),
    /"reason":"firewall"/,
  );
  age = 60;
  w.clock.now += 15_000;
  await w.pool.tick();
  await w.settle();
  assert.equal(w.calls.filter(([verb]) => verb === "clone").length, 1);
});

test("the guest firewall keys every rule on the vmnet bridges", () => {
  const conf = fs.readFileSync(
    new URL("./guest-firewall/tart-guests.pf.conf", import.meta.url),
    "utf8",
  );
  const rules = conf.split("\n").filter((line) => /^(pass|block)\b/.test(line));
  assert.ok(rules.length >= 5);
  for (const rule of rules)
    assert.match(rule, /^(pass|block drop) in quick on \$vm_bridges /, rule);
  const blocks = rules.filter((rule) => rule.startsWith("block"));
  assert.ok(blocks.some((rule) => / to self$/.test(rule)));
  assert.ok(blocks.some((rule) => / to \$no_guest$/.test(rule)));
  assert.ok(blocks.some((rule) => / inet6 all$/.test(rule)));
  // Passes are DHCP and DNS only, scoped to the gateway or broadcast.
  for (const rule of rules.filter((r) => r.startsWith("pass")))
    assert.match(rule, /port (67|53)$/, rule);
});

test("the root script ignores the caller's PATH and stops on a tampered file", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-fw-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { dir, command } = stageFirewall(root, loadConfig(BASE));
  fs.appendFileSync(path.join(dir, "apply.sh"), "# tampered\n");
  // A poisoned PATH whose shasum would wave anything through.
  const poison = path.join(root, "poison");
  const marker = path.join(root, "poisoned");
  fs.mkdirSync(poison);
  fs.writeFileSync(
    path.join(poison, "shasum"),
    `#!/bin/sh\ntouch '${marker}'\nexit 0\n`,
    { mode: 0o755 },
  );
  const script = command.replace(/^sudo \/bin\/bash -c /, "");
  let status = 0;
  try {
    execFileSync("/bin/bash", ["-c", `/bin/bash -c ${script}`], {
      env: { PATH: `${poison}:/usr/bin:/bin`, HOME: root },
      stdio: "ignore",
    });
  } catch (error) {
    status = error.status;
  }
  assert.notEqual(status, 0, "the hash mismatch must stop the script");
  assert.equal(fs.existsSync(marker), false, "the caller's shasum never ran");
});

test("every root-run firewall script pins PATH before its first command", () => {
  for (const name of ["install.sh", "apply.sh", "uninstall.sh"]) {
    const lines = fs
      .readFileSync(
        new URL(`./guest-firewall/${name}`, import.meta.url),
        "utf8",
      )
      .split("\n")
      .filter((line) => line.trim() && !line.startsWith("#"));
    const first = lines.findIndex((line) => !/^set /.test(line));
    assert.equal(
      lines[first],
      "export PATH=/usr/bin:/bin:/usr/sbin:/sbin",
      name,
    );
  }
});
