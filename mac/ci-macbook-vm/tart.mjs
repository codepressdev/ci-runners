import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

/**
 * Run a short-lived child with a scrubbed env and optional stdin.
 * Resolves `{ code, stdout, stderr }`; a timeout kills it and reports 124.
 */
export function runProcess(
  file,
  args,
  { env, input, timeoutMs = 120_000 } = {},
) {
  return new Promise((resolve, reject) => {
    const child = spawn(file, args, { env, stdio: ["pipe", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    const timer =
      timeoutMs > 0
        ? setTimeout(() => {
            timedOut = true;
            child.kill("SIGKILL");
          }, timeoutMs)
        : null;
    child.stdout.on("data", (chunk) => (stdout += chunk));
    child.stderr.on("data", (chunk) => (stderr += chunk));
    child.on("error", (error) => {
      if (timer) clearTimeout(timer);
      reject(error);
    });
    child.on("close", (code) => {
      if (timer) clearTimeout(timer);
      resolve({ code: timedOut ? 124 : (code ?? 1), stdout, stderr });
    });
    child.stdin.on("error", () => {});
    child.stdin.end(input ?? "");
  });
}

/** Start `tart run`, which stays in the foreground for the VM's lifetime. */
export function startProcess(file, args, { env, log }) {
  const fd = fs.openSync(log, "a", 0o600);
  const child = spawn(file, args, { env, stdio: ["ignore", fd, fd] });
  fs.closeSync(fd);
  const exited = new Promise((resolve) => {
    child.on("error", () => resolve(1));
    child.on("exit", (code) => resolve(code ?? 1));
  });
  // Signals only the process started here: Node drops the handle once it ended,
  // so a pid that was used again is never hit.
  return { pid: child.pid, exited, kill: () => child.kill("SIGKILL") };
}

export class CommandError extends Error {
  constructor(code, detail = "") {
    super(code);
    this.code = code;
    // Never carries command output that might hold registration material.
    this.detail = String(detail).slice(0, 200);
  }
}

/** Tart CLI driver scoped to one private TART_HOME. */
export class Tart {
  /** `toolsBin` holds a setuid `softnet` once commissioned; Tart finds it on PATH. */
  constructor({
    binary,
    home,
    toolsBin,
    run = runProcess,
    start = startProcess,
    // The machine's shared count, for a pool of macOS guests only.
    places = null,
  }) {
    this.binary = binary;
    this.home = home;
    this.run = run;
    this.start = start;
    this.places = places;
    this.env = {
      HOME: process.env.HOME,
      PATH: [toolsBin, "/usr/bin:/bin:/usr/sbin:/sbin"]
        .filter(Boolean)
        .join(":"),
      TART_HOME: home,
      LANG: "en_US.UTF-8",
    };
  }

  async tart(args, { input, timeoutMs, code = `tart_${args[0]}_failed` } = {}) {
    const result = await this.run(this.binary, args, {
      env: this.env,
      input,
      timeoutMs,
    });
    if (result.code !== 0) throw new CommandError(code, result.stderr);
    return result.stdout;
  }

  async list() {
    const out = await this.tart(["list", "--format", "json"]);
    return JSON.parse(out || "[]").map((vm) => ({
      name: vm.Name,
      state: vm.State ?? (vm.Running ? "running" : "stopped"),
      source: vm.Source,
    }));
  }

  async exists(name) {
    return (await this.list()).some((vm) => vm.name === name);
  }

  pull(ref) {
    return this.tart(["pull", ref], { timeoutMs: 0 });
  }

  clone(source, name) {
    return this.tart(["clone", source, name], { timeoutMs: 600_000 });
  }

  configure(name, { cpu, memoryGib, diskGib }) {
    return this.tart([
      "set",
      name,
      "--cpu",
      String(cpu),
      "--memory",
      String(memoryGib * 1024),
      "--random-mac",
      "--random-serial",
      ...(diskGib ? ["--disk-size", String(diskGib)] : []),
    ]);
  }

  /**
   * Headless boot with no directory shares, clipboard, audio or USB. A macOS
   * guest exits with NO_MACOS_GUEST_PLACE when both places are taken.
   */
  boot(name, { network = "nat", log }) {
    const args = [
      "run",
      name,
      "--no-graphics",
      "--no-audio",
      "--no-clipboard",
      "--no-usb-accessories",
    ];
    if (network === "softnet") args.push("--net-softnet");
    else if (network !== "nat") throw new CommandError("network_unsupported");
    const command = this.places?.launch(this.binary, args) ?? {
      file: this.binary,
      args,
    };
    return this.start(command.file, command.args, { env: this.env, log });
  }

  /** Run argv in the guest through the Tart Guest Agent. */
  async exec(name, argv, { input, timeoutMs = 120_000 } = {}) {
    const args = [
      "exec",
      ...(input === undefined ? [] : ["-i"]),
      name,
      ...argv,
    ];
    return this.run(this.binary, args, { env: this.env, input, timeoutMs });
  }

  stop(name) {
    return this.tart(["stop", name, "--timeout", "20"], { timeoutMs: 60_000 });
  }

  delete(name) {
    return this.tart(["delete", name], { timeoutMs: 120_000 });
  }

  rename(from, to) {
    return this.tart(["rename", from, to]);
  }
}

/**
 * `gh api` with the host login; bodies travel on stdin, never argv. `gh` is
 * the absolute path the pool config names or the installer found on PATH.
 */
export class GitHub {
  constructor({ gh, repo, run = runProcess }) {
    if (typeof gh !== "string" || !path.isAbsolute(gh))
      throw new CommandError(
        "gh_path_missing",
        "GitHub needs gh's absolute path",
      );
    this.gh = gh;
    this.repo = repo;
    this.run = run;
    this.env = {
      HOME: process.env.HOME,
      PATH: [
        ...new Set([
          "/usr/bin",
          "/bin",
          "/usr/sbin",
          "/sbin",
          path.dirname(gh),
        ]),
      ].join(":"),
      GH_PROMPT_DISABLED: "1",
      ...Object.fromEntries(
        ["GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR"]
          .filter((key) => process.env[key])
          .map((key) => [key, process.env[key]]),
      ),
    };
  }

  /** Returns parsed JSON, or null for 404. */
  async api(endpoint, method = "GET", body) {
    const args = [
      "api",
      "--method",
      method,
      "-H",
      "X-GitHub-Api-Version: 2022-11-28",
      `repos/${this.repo}/${endpoint}`,
    ];
    if (body !== undefined) args.push("--input", "-");
    const result = await this.run(this.gh, args, {
      env: this.env,
      input: body === undefined ? undefined : JSON.stringify(body),
      timeoutMs: 30_000,
    });
    if (result.code !== 0) {
      if (/HTTP 404/.test(result.stderr)) return null;
      throw new CommandError("github_api_failed", result.stderr);
    }
    return result.stdout.trim() ? JSON.parse(result.stdout) : {};
  }

  async jitConfig({ name, labels, runnerGroupId }) {
    const response = await this.api(
      "actions/runners/generate-jitconfig",
      "POST",
      {
        name,
        runner_group_id: runnerGroupId,
        labels,
        work_folder: "_work",
      },
    );
    const config = response?.encoded_jit_config;
    if (
      !Number.isSafeInteger(response?.runner?.id) ||
      response.runner.name !== name ||
      typeof config !== "string" ||
      !/^[A-Za-z0-9+/=]+$/.test(config) ||
      config.length > 128_000
    ) {
      const error = new CommandError("jit_config_invalid");
      // Registered but unusable: the caller still has to delete it.
      if (Number.isSafeInteger(response?.runner?.id))
        error.runnerId = response.runner.id;
      throw error;
    }
    return { id: response.runner.id, config };
  }

  async runners() {
    const all = [];
    for (let page = 1; ; page += 1) {
      const list =
        (await this.api(`actions/runners?per_page=100&page=${page}`))
          ?.runners ?? [];
      all.push(...list);
      if (list.length < 100) return all;
    }
  }

  runner(id) {
    return this.api(`actions/runners/${id}`);
  }

  async deleteRunner(id) {
    await this.api(`actions/runners/${id}`, "DELETE");
  }

  /** The pool's heartbeat variable: {v, at, free, max, labels}. */
  async publish(variable, value) {
    const body = { name: variable, value: JSON.stringify(value) };
    const existing = await this.api(`actions/variables/${variable}`);
    if (existing)
      await this.api(`actions/variables/${variable}`, "PATCH", body);
    else await this.api("actions/variables", "POST", body);
  }
}
