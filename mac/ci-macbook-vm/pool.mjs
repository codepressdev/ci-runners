import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import {
  evaluateAdmission,
  parseHostSample,
  validatePoolConfig,
} from "../ci-macbook-linux/pool-governor.mjs";
import { NO_MACOS_GUEST_PLACE } from "./macos-guest-places.mjs";
import { CommandError, runProcess } from "./tart.mjs";

/**
 * Guest OS profiles. Every single-use clone is named
 * `<runner_name_prefix>-<letter>-<16 hex>`, and its runner registers under the
 * same name; the golden is not. Both images log the Tart guest agent in as
 * `admin`.
 */
export const PROFILES = {
  macos: {
    letter: "c",
    home: "/Users/admin",
    // Apple's macOS license allows at most two concurrent macOS guests per host.
    maxGuests: 2,
    prepare: (name) => [
      `for key in HostName LocalHostName ComputerName; do sudo -n scutil --set "$key" ${name}; done`,
      'test ! -e "/Volumes/My Shared Files"',
    ],
  },
  linux: {
    letter: "l",
    home: "/home/admin",
    maxGuests: 4,
    prepare: (name) => [
      `echo "127.0.1.1 ${name}" | sudo -n tee -a /etc/hosts >/dev/null`,
      `sudo -n hostnamectl set-hostname ${name}`,
      // Clones share the golden's VM identity, from which systemd derives the
      // machine-id; give each guest its own.
      "cat /proc/sys/kernel/random/uuid | tr -d - | sudo -n tee /etc/machine-id >/dev/null",
      "if grep -qE ' (virtiofs|9p) ' /proc/mounts; then exit 65; fi",
    ],
  },
};

/**
 * Names and paths an adopter may set. None has a default tied to one
 * organization: the repository, its variable and the labels are required, and
 * the rest default to neutral `ci-runners` names.
 */
export const NAME_DEFAULTS = Object.freeze({
  runner_group_id: 1,
  runner_name_prefix: "ci-vm",
  launch_agent_prefix: "local.ci-runners.mac-pool",
  app_support_folder: "ci-runners-mac-pool",
  guest_firewall_label: "local.ci-runners.guest-firewall",
});
const REQUIRED_KEYS = ["os", "repo", "variable", "labels"];
const REVERSE_DNS = /^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$/;
// Absolute, and nothing a plist, a shell double quote or argv would mangle.
const TOOL_PATH = /^\/[\w ./+@-]*[\w+@-]$/;

/**
 * Where the guest firewall lives once installed, from its LaunchDaemon label.
 * `apply.sh` touches `stamp` each time the pf anchor loads.
 */
export function firewallNames(label) {
  const dir = `/Library/Application Support/${label}`;
  return {
    label,
    dir,
    stamp: `${dir}/applied`,
    // Under com.apple/ so the stock /etc/pf.conf evaluates it.
    anchor: `com.apple/${label.replaceAll(".", "-")}`,
    log: `/var/log/${label}.log`,
    plist: `${label}.plist`,
  };
}

const GOVERNOR_KEYS = [
  "max_guests",
  "max_load5",
  "load_hysteresis",
  "memory_reserve_gib",
  "max_swap_growth_gib",
  "swap_window_seconds",
  "sample_seconds",
  "heartbeat_seconds",
  "metrics_retention_days",
  "guest_memory_gib",
];
const POSITIVE_KEYS = [
  "guest_cpu",
  "boot_timeout_seconds",
  "idle_timeout_seconds",
  "job_deadline_seconds",
  "runner_group_id",
  "failure_backoff_seconds",
  "registration_grace_seconds",
  "min_free_disk_gib",
];

/** Validate pool.json; numeric governor knobs reuse the Linux pool's checks. */
export function loadConfig(raw) {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw))
    throw new TypeError("Invalid pool configuration");
  for (const key of REQUIRED_KEYS)
    if (raw[key] === undefined || raw[key] === null || raw[key] === "")
      throw new TypeError(`Missing pool configuration: ${key}`);
  // Keys added after a root copied its pool.json default here.
  const input = {
    network: "nat",
    failure_backoff_seconds: 120,
    registration_grace_seconds: 600,
    min_free_disk_gib: 30,
    ...NAME_DEFAULTS,
    ...raw,
  };
  const known = new Set([
    ...GOVERNOR_KEYS,
    ...POSITIVE_KEYS,
    ...Object.keys(NAME_DEFAULTS),
    "repo",
    "variable",
    "labels",
    "network",
    "os",
    "guest_disk_gib",
    "guest_firewall_max_age_seconds",
    "gh_path",
    "node_path",
  ]);
  for (const key of Object.keys(input))
    if (!known.has(key))
      throw new TypeError(`Unknown pool configuration: ${key}`);
  const { repo, variable, labels, network, os } = input;
  const base = PROFILES[os];
  if (!base) throw new TypeError("Invalid pool configuration: os");
  for (const key of ["guest_disk_gib", "guest_firewall_max_age_seconds"])
    if (
      input[key] !== undefined &&
      (!Number.isSafeInteger(input[key]) || input[key] <= 0)
    )
      throw new TypeError(`Invalid pool configuration: ${key}`);
  if (typeof repo !== "string" || !/^[\w.-]+\/[\w.-]+$/.test(repo))
    throw new TypeError("Invalid pool configuration: repo");
  if (typeof variable !== "string" || !/^[A-Z][A-Z0-9_]*$/.test(variable))
    throw new TypeError("Invalid pool configuration: variable");
  if (
    !Array.isArray(labels) ||
    labels[0] !== "self-hosted" ||
    labels.length < 2 ||
    !labels.every(
      (label) => typeof label === "string" && /^[\w.-]+$/.test(label),
    )
  )
    throw new TypeError("Invalid pool configuration: labels");
  if (!["nat", "softnet"].includes(network))
    throw new TypeError("Invalid pool configuration: network");
  for (const key of POSITIVE_KEYS)
    if (!Number.isSafeInteger(input[key]) || input[key] <= 0)
      throw new TypeError(`Invalid pool configuration: ${key}`);
  // Clone names are also runner names and guest hostnames: short, lower case.
  if (!/^[a-z][a-z0-9-]{0,23}$/.test(String(input.runner_name_prefix)))
    throw new TypeError("Invalid pool configuration: runner_name_prefix");
  for (const key of ["launch_agent_prefix", "guest_firewall_label"])
    if (!REVERSE_DNS.test(String(input[key])))
      throw new TypeError(`Invalid pool configuration: ${key}`);
  if (
    !/^[\w.-]+$/.test(String(input.app_support_folder)) ||
    /^\.+$/.test(input.app_support_folder)
  )
    throw new TypeError("Invalid pool configuration: app_support_folder");
  for (const key of ["gh_path", "node_path"])
    if (input[key] !== undefined && !TOOL_PATH.test(String(input[key])))
      throw new TypeError(`Invalid pool configuration: ${key}`);
  const governor = validatePoolConfig({
    ...Object.fromEntries(GOVERNOR_KEYS.map((key) => [key, input[key]])),
    native_busy_slots: 0,
  });
  if (governor.max_guests > base.maxGuests)
    throw new TypeError(
      os === "macos"
        ? "Pool exceeds the two-guest macOS license limit"
        : "Pool exceeds the Linux guest limit",
    );
  const profile = {
    ...base,
    prefix: `${input.runner_name_prefix}-${base.letter}-`,
  };
  return {
    ...input,
    governor,
    profile,
    firewall: firewallNames(input.guest_firewall_label),
  };
}

/** Read-only Darwin host sample, parsed by the shared governor parser. */
export async function hostSample({
  run = runProcess,
  now = Date.now,
  running,
}) {
  const env = { PATH: "/usr/bin:/bin:/usr/sbin:/sbin", LANG: "C" };
  const read = async (file, args) => {
    const result = await run(file, args, { env, timeoutMs: 10_000 });
    if (result.code !== 0) throw new CommandError("sample_failed");
    return result.stdout;
  };
  const [loadavg, vm_stat, pressure, swapusage] = await Promise.all([
    read("/usr/sbin/sysctl", ["-n", "vm.loadavg"]),
    read("/usr/bin/vm_stat", []),
    read("/usr/sbin/sysctl", ["-n", "kern.memorystatus_vm_pressure_level"]),
    read("/usr/sbin/sysctl", ["-n", "vm.swapusage"]),
  ]);
  return parseHostSample(
    { loadavg, vm_stat, pressure, swapusage },
    {
      at: Math.floor(now() / 1000),
      running_guests: running,
      native_busy: false,
    },
  );
}

export function heartbeatValue(config, free, at) {
  return {
    v: 1,
    at: Math.floor(at / 1000),
    free,
    max: config.governor.max_guests,
    labels: [...config.labels],
  };
}

/**
 * Single-use VM pool: clone the golden per job, boot it headless,
 * register one JIT runner, hand it the config over the guest agent, and
 * destroy the VM and registration when the runner exits.
 */
export class VmPool {
  constructor({
    root,
    config,
    golden,
    tart,
    github,
    sample = (running) => hostSample({ running }),
    now = Date.now,
    wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
    uuid = randomUUID,
    log = () => {},
    once = false,
    // Seconds since the root-run guest firewall last applied its anchor.
    firewallAge = () =>
      (Date.now() - fs.statSync(config.firewall.stamp).mtimeMs) / 1000,
    // Free space on the volume holding the clones, in GiB.
    diskFree = () => {
      const stats = fs.statfsSync(root);
      return (stats.bavail * stats.bsize) / 1024 ** 3;
    },
    // Free places in the machine's shared count of macOS guests, or null.
    // Tart holds that count only for macOS guests.
    macosPlaces = async () => tart.places?.free() ?? null,
  }) {
    Object.assign(this, {
      root,
      config,
      golden,
      tart,
      github,
      now,
      wait,
      uuid,
      log,
    });
    this.sampleHost = sample;
    this.diskFree = diskFree;
    this.firewallAge = firewallAge;
    this.macosPlaces = macosPlaces;
    this.once = once;
    this.slots = new Map();
    this.launched = 0;
    this.signalled = false;
    this.halted = false;
    this.admission = {};
    this.lastHeartbeat = -Infinity;
    for (const dir of ["active", "logs", "metrics"])
      fs.mkdirSync(path.join(root, dir), { recursive: true, mode: 0o700 });
  }

  /** Stop requested: idle guests retire now, busy ones finish their job. */
  stopping() {
    return (
      this.signalled ||
      this.halted ||
      fs.existsSync(path.join(this.root, "stop"))
    );
  }

  /** No new guests; `once` drains after its first guest without retiring it. */
  draining() {
    return this.stopping() || (this.once && this.launched > 0);
  }

  /** Atomic (temp + rename), so a crash never leaves a torn record. */
  record(slot) {
    const file = path.join(this.root, "active", `${slot.name}.json`);
    const { name, phase, runnerId, startedAt, pendingUntil } = slot;
    const temp = `${file}.tmp`;
    const body = { name, phase, runnerId, startedAt, pendingUntil };
    fs.writeFileSync(temp, JSON.stringify(body), { mode: 0o600 });
    fs.renameSync(temp, file);
  }

  /** Metrics are best-effort: a full disk must not take the pool down. */
  metric(entry) {
    try {
      const at = this.now();
      const day = new Date(at).toISOString().slice(0, 10);
      fs.appendFileSync(
        path.join(this.root, "metrics", `${day}.jsonl`),
        `${JSON.stringify({ ...entry, at: Math.floor(at / 1000) })}\n`,
        { mode: 0o600 },
      );
    } catch {
      // Dropped sample; the next tick tries again.
    }
  }

  pruneMetrics() {
    const day = Math.floor(this.now() / 86_400_000);
    if (this.prunedDay === day) return;
    this.prunedDay = day;
    const cutoff =
      this.now() - this.config.governor.metrics_retention_days * 86_400_000;
    for (const file of fs.readdirSync(path.join(this.root, "metrics"))) {
      const day = /^(\d{4}-\d{2}-\d{2})\.jsonl$/.exec(file)?.[1];
      if (day && Date.parse(`${day}T00:00:00Z`) < cutoff)
        fs.rmSync(path.join(this.root, "metrics", file));
    }
  }

  records() {
    const dir = path.join(this.root, "active");
    return fs
      .readdirSync(dir)
      .filter((file) => file.endsWith(".json"))
      .map((file) => {
        // An unreadable record still names its clone: retire it by name.
        const name = file.slice(0, -".json".length);
        let body = {};
        try {
          body = JSON.parse(fs.readFileSync(path.join(dir, file), "utf8"));
        } catch {
          body = { phase: "unknown" };
        }
        return { runnerId: null, ...body, name, file: path.join(dir, file) };
      })
      .filter((record) => record.name?.startsWith(this.config.profile.prefix));
  }

  /**
   * Retire every clone and registration a previous controller left behind.
   * Runs before any slot exists, so an offline runner with this pool's prefix
   * and no record is an orphan (for example a JIT POST whose reply was lost).
   * Continues past a failed record and reports the first failure at the end.
   */
  async recover() {
    let failure = null;
    for (const record of this.records()) {
      try {
        await this.destroyVm(record.name);
        if (await this.retireRecordRunner(record)) {
          fs.rmSync(record.file, { force: true });
          this.metric({ type: "recovered", name: record.name });
        }
      } catch (error) {
        failure ??= error;
      }
    }
    // Only records still on disk (their cleanup failed) protect a runner name.
    const kept = new Set(this.records().map((record) => record.name));
    try {
      for (const runner of await this.github.runners()) {
        if (
          runner.name?.startsWith(this.config.profile.prefix) &&
          runner.status === "offline" &&
          !kept.has(runner.name)
        ) {
          await this.retireRunner(runner.id);
          this.metric({ type: "recovered", name: runner.name, orphan: true });
        }
      }
    } catch (error) {
      failure ??= error;
    }
    if (failure) throw failure;
  }

  /**
   * Retire a record's registration. Without an ID (a JIT reply lost after
   * GitHub registered the runner, or a crash before the ID was saved), find
   * it by its unique clone name.
   */
  /**
   * Returns true once the registration is settled. A JIT POST whose reply was
   * lost may still land after this lookup, so until `pendingUntil` passes an
   * empty lookup is not proof and the record stays.
   */
  async retireRecordRunner({ name, runnerId, phase, pendingUntil }) {
    if (runnerId) {
      await this.retireRunner(runnerId);
      return true;
    }
    if (phase === "cloning" || phase === "booting") return true; // never registered
    const match = (await this.github.runners()).find((r) => r.name === name);
    if (match) {
      await this.retireRunner(match.id);
      return true;
    }
    return !(pendingUntil > this.now());
  }

  async destroyVm(name) {
    if (await this.tart.exists(name)) {
      await this.tart.stop(name).catch(() => {});
      await this.tart.delete(name);
    }
  }

  /** Records whose VM is gone but whose runner DELETE kept failing. */
  async retryPendingRunners() {
    for (const record of this.records()) {
      if (record.phase !== "runner_pending" || this.slots.has(record.name))
        continue;
      try {
        if (await this.retireRecordRunner(record))
          fs.rmSync(record.file, { force: true });
      } catch {
        // Still refused; try again next tick.
      }
    }
  }

  /**
   * GitHub briefly refuses to delete a JIT runner that is still deregistering
   * after its job. Retry with backoff; a runner that reads back 404 is gone.
   */
  async retireRunner(id) {
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await this.github.deleteRunner(id);
      } catch (error) {
        const current = await this.github.runner(id).catch(() => undefined);
        if (current === null) return;
        if (attempt >= 5) throw error;
        await this.wait(attempt * 5_000);
      }
    }
  }

  async waitReady(slot) {
    const deadline = this.now() + this.config.boot_timeout_seconds * 1000;
    while (this.now() < deadline) {
      if (slot.exitCode === NO_MACOS_GUEST_PLACE)
        throw new CommandError("no_capacity");
      if (slot.exitCode !== undefined) throw new CommandError("vm_exited");
      const result = await this.tart.exec(slot.name, ["/usr/bin/true"], {
        timeoutMs: 15_000,
      });
      if (result.code === 0) return;
      await this.wait(2_000);
    }
    throw new CommandError("boot_timeout");
  }

  /** Give the guest a unique hostname and confirm it has no host shares. */
  async prepareGuest(slot) {
    const script = [
      "set -eu",
      ...this.config.profile.prepare(slot.name),
      `test -x ${this.config.profile.home}/ci/start-runner`,
    ].join("\n");
    const result = await this.tart.exec(slot.name, ["/bin/bash", "-s"], {
      input: script,
      timeoutMs: 60_000,
    });
    if (result.code !== 0)
      throw new CommandError("guest_prepare_failed", result.stderr);
  }

  async runSlot(slot) {
    const t0 = this.now();
    const timing = {};
    let cause = null;
    try {
      this.record(slot);
      await this.tart.clone(this.golden, slot.name);
      await this.tart.configure(slot.name, {
        cpu: this.config.guest_cpu,
        memoryGib: this.config.governor.guest_memory_gib,
      });
      slot.phase = "booting";
      this.record(slot);
      slot.vm = this.tart.boot(slot.name, {
        network: this.config.network,
        log: path.join(this.root, "logs", `${slot.name}.log`),
      });
      slot.vm.exited.then((code) => (slot.exitCode = code));
      await this.waitReady(slot);
      await this.prepareGuest(slot);
      timing.boot_seconds = (this.now() - t0) / 1000;
      slot.phase = "registering";
      this.record(slot);
      const { id, config } = await this.github.jitConfig({
        name: slot.name,
        labels: this.config.labels,
        runnerGroupId: this.config.runner_group_id,
      });
      slot.runnerId = id;
      slot.phase = "ready";
      slot.readyAt = this.now();
      this.record(slot);
      const runner = this.tart.exec(
        slot.name,
        [`${this.config.profile.home}/ci/start-runner`],
        {
          input: config,
          timeoutMs:
            (this.config.idle_timeout_seconds +
              this.config.job_deadline_seconds) *
            1000,
        },
      );
      const result = await Promise.race([runner, slot.retired]);
      slot.outcome ??= result.code === 0 ? "completed" : "failed";
      if (slot.outcome === "failed") cause = "runner_exit";
    } catch (error) {
      // A JIT POST that registered a runner but failed validation names it.
      slot.runnerId ??= error.runnerId ?? null;
      // The POST may have registered a runner whose reply never arrived.
      if (slot.phase === "registering" && !slot.runnerId)
        slot.pendingUntil =
          this.now() + this.config.registration_grace_seconds * 1000;
      if (error instanceof CommandError && error.code === "no_capacity") {
        // Someone took the last place first. No runner was registered yet, so
        // no job is lost, and the next tick reads the places again.
        slot.outcome = "no_capacity";
        this.log(`slot ${slot.name} not started: no_capacity`);
      } else {
        slot.outcome = "failed";
        cause = error instanceof CommandError ? error.code : "slot_failed";
        // A broken golden or host would otherwise fail a fresh clone every tick.
        this.backoffUntil =
          this.now() + this.config.failure_backoff_seconds * 1000;
        this.log(`slot ${slot.name} failed: ${cause} ${error.detail ?? ""}`);
      }
    }
    const retireStart = this.now();
    const file = path.join(this.root, "active", `${slot.name}.json`);
    try {
      await this.destroyVm(slot.name);
      try {
        if (!(await this.retireRecordRunner(slot)))
          throw new CommandError("registration_unsettled");
        fs.rmSync(file, { force: true });
      } catch (error) {
        // The VM is gone, so the pool stays healthy; later ticks retry the
        // registration DELETE from the record.
        slot.phase = "runner_pending";
        this.record(slot);
        this.log(
          `slot ${slot.name} runner delete pending: ${error.code ?? "unknown"} ${error.detail ?? ""}`,
        );
      }
    } catch (error) {
      // A VM we cannot delete: keep the record (with any runner ID learned
      // from a failed registration) for `recover`, and admit nothing more.
      this.halted = true;
      try {
        this.record(slot);
      } catch {
        // The earlier record still names the clone.
      }
      slot.outcome = "cleanup_failed";
      this.log(
        `slot ${slot.name} cleanup failed: ${error.code ?? "unknown"} ${error.detail ?? ""}`,
      );
    }
    this.slots.delete(slot.name);
    this.metric({
      type: "job",
      name: slot.name,
      outcome: slot.outcome,
      ...(cause ? { failure_cause: cause } : {}),
      boot_seconds: timing.boot_seconds ?? 0,
      job_seconds: slot.readyAt ? (retireStart - slot.readyAt) / 1000 : 0,
      retire_seconds: (this.now() - retireStart) / 1000,
    });
  }

  launch() {
    let retire;
    const slot = {
      name: `${this.config.profile.prefix}${this.uuid().replaceAll("-", "").slice(0, 16)}`,
      phase: "cloning",
      runnerId: null,
      busy: false,
      startedAt: Math.floor(this.now() / 1000),
      retired: new Promise((resolve) => (retire = resolve)),
    };
    slot.retire = (outcome) => {
      slot.outcome ??= outcome;
      retire({ code: 0 });
    };
    this.slots.set(slot.name, slot);
    this.launched += 1;
    slot.done = this.runSlot(slot).catch((error) => {
      this.halted = true;
      this.slots.delete(slot.name);
      this.log(`slot ${slot.name} crashed: ${error.code ?? error.message}`);
    });
    return slot;
  }

  /** Track busy runners; retire idle or overdue guests. */
  async refresh(draining) {
    for (const slot of this.slots.values()) {
      if (slot.phase !== "ready" || slot.outcome) continue;
      const runner = await this.github
        .runner(slot.runnerId)
        .catch(() => undefined);
      if (runner?.busy && !slot.busy) slot.busyAt = this.now();
      if (runner) slot.busy = runner.busy === true;
      const now = this.now();
      if (
        !slot.busy &&
        (draining ||
          now - slot.readyAt > this.config.idle_timeout_seconds * 1000)
      )
        slot.retire(draining ? "stopped" : "idle_timeout");
      else if (
        slot.busy &&
        now - slot.busyAt > this.config.job_deadline_seconds * 1000
      )
        slot.retire("job_deadline");
    }
  }

  async heartbeat(free, force = false) {
    const now = this.now();
    // Half a tick of tolerance: a tick landing a few ms early must not slip
    // the write a whole tick.
    const due =
      (this.config.governor.heartbeat_seconds -
        this.config.governor.sample_seconds / 2) *
      1000;
    if (!force && now - this.lastHeartbeat < due) return;
    try {
      await this.github.publish(
        this.config.variable,
        heartbeatValue(this.config, free, now),
      );
      this.lastHeartbeat = now;
      this.publishedFree = free;
    } catch (error) {
      this.metric({
        type: "decision",
        admit: false,
        reason: "heartbeat_error",
        free: 0,
      });
    }
  }

  async tick() {
    this.pruneMetrics();
    await this.refresh(this.stopping());
    await this.retryPendingRunners();
    let decision;
    let sample = null;
    try {
      sample = await this.sampleHost(this.slots.size);
      decision = evaluateAdmission(
        sample,
        this.config.governor,
        this.admission,
      );
      this.admission = decision.state;
    } catch {
      decision = { admit: false, reason: "sample", free: 0 };
    }
    // A clone grows with what its job writes; keep a floor of free disk.
    let diskFree = null;
    try {
      diskFree = this.diskFree();
    } catch {
      diskFree = null;
    }
    if (decision.admit && !(diskFree >= this.config.min_free_disk_gib))
      decision = { admit: false, reason: "disk", free: 0 };
    // Once the guest firewall is installed, require it to be freshly applied.
    const maxAge = this.config.guest_firewall_max_age_seconds;
    if (decision.admit && maxAge) {
      let age = null;
      try {
        age = this.firewallAge();
      } catch {
        age = null;
      }
      if (!(age <= maxAge))
        decision = { admit: false, reason: "firewall", free: 0 };
    }
    // This pool's booted guests hold their places already; one that is still
    // cloning takes its place when it boots.
    const places = decision.admit ? await this.macosPlaces() : null;
    if (places !== null) {
      const cloning = [...this.slots.values()].filter(
        (slot) => slot.phase === "cloning",
      ).length;
      const room = Math.min(decision.free, places - cloning);
      decision =
        room > 0
          ? { ...decision, free: room }
          : { admit: false, reason: "macos_guests", free: 0 };
    }
    // Read after the awaits above: a stop or halt during them must count.
    const draining = this.draining();
    if (!draining && this.now() < (this.backoffUntil ?? 0))
      decision = { admit: false, reason: "retry", free: 0 };
    if (draining)
      decision = {
        admit: false,
        reason: this.halted ? "cleanup" : "draining",
        free: 0,
      };
    const idle = [...this.slots.values()].filter(
      (slot) => slot.phase === "ready" && !slot.busy && !slot.outcome,
    ).length;
    const free = draining
      ? 0
      : Math.min(
          this.config.governor.max_guests,
          idle + (decision.admit ? decision.free : 0),
        );
    this.metric({
      type: "sample",
      ...sample,
      disk_free_gib: diskFree,
      guests: this.slots.size,
    });
    this.metric({
      type: "decision",
      admit: decision.admit,
      reason: decision.reason,
      free,
    });
    // Losing the last free slot is published at once, not at the next cadence.
    await this.heartbeat(free, free === 0 && this.publishedFree !== 0);
    if (decision.admit && decision.free > 0 && !this.draining()) this.launch();
  }

  async run() {
    try {
      await this.recover();
      const period = this.config.governor.sample_seconds * 1000;
      while (!(this.draining() && this.slots.size === 0)) {
        // Fixed rate: the tick's own API calls do not stretch the cadence.
        const started = this.now();
        await this.tick();
        await this.wait(Math.max(0, period - (this.now() - started)));
      }
    } finally {
      // Every exit, including a crash, tells routing the pool is full.
      await this.heartbeat(0, true);
    }
    if (this.halted) throw new CommandError("cleanup_failed");
  }
}
