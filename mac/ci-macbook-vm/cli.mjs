#!/usr/bin/env node
// Host controller for a single-use Tart VM runner pool on an Apple-silicon
// Mac: macOS guests or Linux arm64 guests, one pool per config file. Every
// repository, label, variable and name comes from that config (README.md).
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

import { buildGolden } from "./golden.mjs";
import { MacosGuestPlaces } from "./macos-guest-places.mjs";
import { loadConfig, VmPool } from "./pool.mjs";
import { CommandError, GitHub, Tart } from "./tart.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
// The pool's own folder (this file's parent's parent holds ci-macbook-vm/ and
// ci-macbook-linux/), wherever the package or its installed copy sits.
const MAC = path.dirname(HERE);
const PINS = JSON.parse(fs.readFileSync(path.join(HERE, "pins.json"), "utf8"));
const SCRIPTS = {
  macos: "guest-provision.sh",
  linux: "guest-provision-linux.sh",
};
/** One LaunchAgent per root: a macOS pool and a Linux pool run side by side. */
export const agentLabel = (config) =>
  config.os === "linux"
    ? `${config.launch_agent_prefix}.linux`
    : config.launch_agent_prefix;
/** `--root`, else ~/Library/Application Support/<app_support_folder>. */
export const defaultRoot = (config, home = os.homedir()) =>
  path.join(home, "Library/Application Support", config.app_support_folder);
// Copied into <root>/source so the LaunchAgent never runs from a worktree.
// Paths are relative to the pool folder; pool.mjs imports the governor from
// ../ci-macbook-linux/, so the installed copy keeps that layout.
export const SOURCE_FILES = [
  "ci-macbook-vm/cli.mjs",
  "ci-macbook-vm/golden.mjs",
  "ci-macbook-vm/guest-provision.sh",
  "ci-macbook-vm/guest-provision-linux.sh",
  "ci-macbook-vm/macos-guest-places.mjs",
  "ci-macbook-vm/pins.json",
  "ci-macbook-vm/pool.mjs",
  "ci-macbook-vm/tart.mjs",
  "ci-macbook-linux/pool-governor.mjs",
  "ci-macbook-vm/guest-firewall/tart-guests.pf.conf",
  "ci-macbook-vm/guest-firewall/apply.sh",
  "ci-macbook-vm/guest-firewall/guest-firewall.plist",
  "ci-macbook-vm/guest-firewall/install.sh",
  "ci-macbook-vm/guest-firewall/uninstall.sh",
];
// Template name -> staged name; the plist is staged as <label>.plist.
const FIREWALL_FILES = (names) => [
  ["tart-guests.pf.conf", "tart-guests.pf.conf"],
  ["apply.sh", "apply.sh"],
  ["guest-firewall.plist", names.plist],
  ["install.sh", "install.sh"],
  ["uninstall.sh", "uninstall.sh"],
];

/** Fill the firewall templates' names; refuses a template it cannot fill. */
export function renderFirewall(template, names) {
  const text = template
    .replaceAll("@FIREWALL_LABEL@", names.label)
    .replaceAll("@FIREWALL_DIR@", names.dir)
    .replaceAll("@FIREWALL_ANCHOR@", names.anchor)
    .replaceAll("@FIREWALL_LOG@", names.log)
    .replaceAll("@FIREWALL_PLIST@", names.plist);
  if (/@[A-Z_]+@/.test(text)) throw new Error("firewall_template_unfilled");
  return text;
}

/**
 * Stage the guest firewall, named from the pool config, and return the one
 * admin command. The command takes root first, copies the staged files into
 * a root-only temporary directory, checks every file's SHA-256 there, and
 * installs from that copy, so nothing a user process changes after staging
 * can run as root.
 */
export function stageFirewall(root, config) {
  const names = config.firewall;
  const dir = path.join(root, "tools", "guest-firewall");
  fs.mkdirSync(dir, { recursive: true, mode: 0o755 });
  const files = FIREWALL_FILES(names);
  const sums = files.map(([template, name]) => {
    const target = path.join(dir, name);
    const text = renderFirewall(
      fs.readFileSync(path.join(HERE, "guest-firewall", template), "utf8"),
      names,
    );
    fs.writeFileSync(target, text, { mode: 0o644 });
    fs.chmodSync(target, template.endsWith(".sh") ? 0o755 : 0o644);
    const digest = createHash("sha256").update(text).digest("hex");
    return `${digest}  ${name}`;
  });
  if (/["$`\\]/.test(dir)) throw new Error("firewall_stage_path_unsafe");
  const script = [
    // Root never resolves a tool through the caller's PATH.
    "export PATH=/usr/bin:/bin:/usr/sbin:/sbin",
    "set -euo pipefail",
    "t=$(/usr/bin/mktemp -d)",
    "trap '/bin/rm -rf \"$t\"' EXIT",
    ...files.map(([, name]) => `/bin/cp "${dir}/${name}" "$t/"`),
    `cd "$t" && printf '%s\\n' ${sums.map((line) => `'${line}'`).join(" ")} | /usr/bin/shasum -a 256 -c`,
    '/bin/bash "$t/install.sh"',
  ].join("; ");
  // Single-quoted: the admin's shell expands nothing before sudo runs it.
  const quoted = `'${script.replaceAll("'", "'\\''")}'`;
  return { dir, command: `sudo /bin/bash -c ${quoted}` };
}

const tartBinary = (root) =>
  path.join(
    root,
    "tools",
    `tart-${PINS.tart.version}`,
    "tart.app/Contents/MacOS/tart",
  );
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Per-user LaunchAgent; KeepAlive restarts after a crash, not after `stop`.
 * `node` is an absolute path: launchd's PATH is the system one.
 */
export function launchAgentPlist(root, { node, label }) {
  if (!path.isAbsolute(node ?? "")) throw new Error("launch_agent_node_path");
  if (!label) throw new Error("launch_agent_label");
  const esc = (value) =>
    value
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  const args = [
    node,
    path.join(root, "source/ci-macbook-vm/cli.mjs"),
    "run",
    "--root",
    root,
  ]
    .map((arg) => `    <string>${esc(arg)}</string>`)
    .join("\n");
  const log = esc(path.join(root, "controller.log"));
  return `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label}</string>
  <key>ProgramArguments</key>
  <array>
${args}
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>ThrottleInterval</key>
  <integer>60</integer>
  <key>ExitTimeOut</key>
  <integer>120</integer>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>${log}</string>
  <key>StandardErrorPath</key>
  <string>${log}</string>
</dict>
</plist>
`;
}

/** A lock names its owner by PID and start time, so PID reuse is not a live owner. */
export function processStart(pid, execute = execFileSync) {
  // Pinned locale and zone: every prober renders the same start string.
  return execute("/bin/ps", ["-o", "lstart=", "-p", String(pid)], {
    encoding: "utf8",
    env: { PATH: "/usr/bin:/bin", LC_ALL: "C", TZ: "UTC" },
  }).trim();
}

/**
 * Judge a lock's owner. Fails closed: an owner PID that exists but whose start
 * time cannot be read counts as live. Returns the exact content judged.
 */
export function lockOwner(file, { start = processStart } = {}) {
  let content;
  try {
    content = fs.readFileSync(file, "utf8");
  } catch {
    return { alive: false, content: null };
  }
  let owner;
  try {
    owner = JSON.parse(content);
  } catch {
    return { alive: false, content }; // empty or torn: no owner
  }
  if (!Number.isSafeInteger(owner?.pid) || owner.pid <= 0)
    return { alive: false, content };
  try {
    process.kill(owner.pid, 0);
  } catch (error) {
    if (error.code === "ESRCH") return { alive: false, content };
  }
  try {
    return { alive: start(owner.pid) === owner.start, content };
  } catch {
    return { alive: true, content };
  }
}

const lockOwnerAlive = (file) => lockOwner(file).alive;

export function acquireLock(root, { start = processStart } = {}) {
  const file = path.join(root, "lock");
  // Refuse to start without our own start time: a lock without one could
  // never be judged live.
  const mine = JSON.stringify({ pid: process.pid, start: start(process.pid) });
  const taken = () => new Error("controller lock taken by another starter");
  if (fs.existsSync(file)) {
    const judged = lockOwner(file, { start });
    if (judged.alive)
      throw new Error(`controller already running (${judged.content})`);
    // Move the judged-stale lock aside; if what moved is not the content we
    // judged, it is a newer live lock: put it back and yield.
    const aside = `${file}.stale.${process.pid}`;
    try {
      fs.renameSync(file, aside);
    } catch (error) {
      if (error.code === "ENOENT") throw taken();
      throw error;
    }
    if (fs.readFileSync(aside, "utf8") !== judged.content) {
      try {
        fs.linkSync(aside, file);
      } catch {
        // Someone else holds it already.
      }
      fs.rmSync(aside, { force: true });
      throw taken();
    }
    fs.rmSync(aside, { force: true });
  }
  // Write first, then hard-link into place: the link is an exclusive create,
  // and the lock is never visible empty.
  const temp = `${file}.new.${process.pid}`;
  fs.writeFileSync(temp, mine, { mode: 0o600 });
  try {
    fs.linkSync(temp, file);
  } catch (error) {
    if (error.code === "EEXIST") throw taken();
    throw error;
  } finally {
    fs.rmSync(temp, { force: true });
  }
  return () => {
    if (fs.existsSync(file) && fs.readFileSync(file, "utf8") === mine)
      fs.rmSync(file, { force: true });
  };
}

/**
 * An absolute path for `name`: the config's `<name>_path`, else the first
 * executable on PATH. Never a guess: a missing tool is a named error.
 */
export function resolveTool(name, configured, envPath = process.env.PATH) {
  if (configured) return configured;
  for (const dir of (envPath ?? "").split(":")) {
    if (!path.isAbsolute(dir)) continue;
    const candidate = path.join(dir, name);
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      if (fs.statSync(candidate).isFile()) return candidate;
    } catch {
      // Not here.
    }
  }
  throw new CommandError(
    "tool_not_found",
    `${name}: set ${name}_path in the pool config or put ${name} on PATH`,
  );
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    throw new CommandError(
      "config_unreadable",
      `${file}: ${error.code ?? error.message}`,
    );
  }
}

/**
 * The pool config and its root. `--config FILE` names the config, and the
 * root is `--root` or the config's application-support folder. Without
 * `--config`, the root (`--root`) must hold its installed pool.json, as it
 * does for the LaunchAgent. There is no built-in config to fall back on.
 */
export function resolvePool({ root, config: file, home = os.homedir() }) {
  if (file) {
    const config = loadConfig(readJson(file));
    return { config, root: path.resolve(root ?? defaultRoot(config, home)) };
  }
  if (!root)
    throw new CommandError(
      "config_missing",
      "pass --config FILE, or --root DIR whose pool.json is installed",
    );
  const resolved = path.resolve(root);
  const rooted = path.join(resolved, "pool.json");
  if (!fs.existsSync(rooted))
    throw new CommandError(
      "config_missing",
      `no pool.json in ${resolved}: pass --config FILE`,
    );
  return { config: loadConfig(readJson(rooted)), root: resolved };
}

function golden(root) {
  const record = JSON.parse(
    fs.readFileSync(path.join(root, "golden.json"), "utf8"),
  );
  return record.name;
}

/** Download a pinned archive, check its SHA-256, extract it into `dir`. */
function installArchive(pin, dir) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), "cpvm-install-"));
  try {
    const archive = path.join(work, "archive.tar.gz");
    execFileSync("/usr/bin/curl", ["-fsSL", "-o", archive, pin.url]);
    const digest = createHash("sha256")
      .update(fs.readFileSync(archive))
      .digest("hex");
    if (digest !== pin.sha256) throw new Error("checksum_mismatch");
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    execFileSync("/usr/bin/tar", ["-xzf", archive, "-C", dir]);
  } finally {
    fs.rmSync(work, { recursive: true, force: true });
  }
}

const toolsBin = (root) => path.join(root, "tools", "bin");

/**
 * Copy the pool's own files, the governor included, from this package into
 * <root>/source, and write <root>/pool.json once. The installed config names
 * gh and node by absolute path (found on the installer's PATH when the config
 * leaves them out), since the LaunchAgent runs with the system PATH. An
 * existing <root>/pool.json is the host's tuned copy and is kept.
 */
export function installSource(root, { configFile, envPath } = {}) {
  for (const relative of SOURCE_FILES) {
    const target = path.join(root, "source", relative);
    fs.mkdirSync(path.dirname(target), { recursive: true, mode: 0o700 });
    fs.copyFileSync(path.join(MAC, relative), target);
  }
  const installed = path.join(root, "pool.json");
  if (fs.existsSync(installed)) return loadConfig(readJson(installed));
  if (!configFile)
    throw new CommandError(
      "config_missing",
      `no pool.json in ${root}: pass --config FILE`,
    );
  const raw = readJson(configFile);
  loadConfig(raw);
  const body = {
    ...raw,
    gh_path: resolveTool("gh", raw.gh_path, envPath),
    node_path: resolveTool("node", raw.node_path, envPath),
  };
  const config = loadConfig(body);
  fs.writeFileSync(installed, `${JSON.stringify(body, null, 2)}\n`, {
    mode: 0o600,
  });
  return config;
}

/** The CLI. `out` takes what a command prints; `home` holds the default root. */
export async function main(
  argv,
  { out = process.stdout, home = os.homedir() } = {},
) {
  const { values, positionals } = parseArgs({
    args: argv,
    allowPositionals: true,
    options: {
      root: { type: "string" },
      config: { type: "string" },
      repo: { type: "string" },
      once: { type: "boolean", default: false },
    },
  });
  const [command] = positionals;
  if (!COMMANDS.has(command)) throw new Error(USAGE);
  const { config, root } = resolvePool({ ...values, home });
  fs.mkdirSync(path.join(root, "logs"), { recursive: true, mode: 0o700 });
  const log = (line) => out.write(`${new Date().toISOString()} ${line}\n`);
  // Linux guests are not limited, so a Linux pool takes no place.
  const places = config.os === "macos" ? new MacosGuestPlaces({ log }) : null;
  const tart = () =>
    new Tart({
      binary: tartBinary(root),
      home: path.join(root, "tart-home"),
      toolsBin: toolsBin(root),
      places,
    });

  switch (command) {
    case "install-tart":
      if (!fs.existsSync(tartBinary(root)))
        installArchive(
          PINS.tart,
          path.join(root, "tools", `tart-${PINS.tart.version}`),
        );
      return log(`tart ${PINS.tart.version} at ${tartBinary(root)}`);
    case "install-firewall": {
      const { dir, command } = stageFirewall(root, config);
      log(`guest firewall staged at ${dir}`);
      return log(`run once as an admin: ${command}`);
    }
    case "install-softnet": {
      // Softnet needs root to create its vmnet interface and drops to the
      // calling user after setup. Installing it setuid is the one sudo step;
      // the printed command re-checks the staged binary's hash first.
      const dir = path.join(root, "tools", `softnet-${PINS.softnet.version}`);
      if (!fs.existsSync(path.join(dir, "softnet")))
        installArchive(PINS.softnet, dir);
      const source = path.join(dir, "softnet");
      const digest = createHash("sha256")
        .update(fs.readFileSync(source))
        .digest("hex");
      fs.mkdirSync(toolsBin(root), { recursive: true, mode: 0o755 });
      const q = (value) => `'${value.replaceAll("'", "'\\''")}'`;
      log(`softnet ${PINS.softnet.version} staged at ${source}`);
      return log(
        `run once as an admin: echo '${digest}  '${q(source)} | shasum -a 256 -c && sudo install -o root -g wheel -m 4755 ${q(source)} ${q(path.join(toolsBin(root), "softnet"))}`,
      );
    }
    case "install-source":
      installSource(root, { configFile: values.config });
      return log(`source installed under ${path.join(root, "source")}`);
    case "golden": {
      const script = fs.readFileSync(
        path.join(HERE, SCRIPTS[config.os]),
        "utf8",
      );
      const name = await buildGolden({
        root,
        tart: tart(),
        pins: PINS.profiles[config.os],
        script,
        cpu: config.guest_cpu,
        memoryGib: config.governor.guest_memory_gib,
        diskGib: config.guest_disk_gib,
        prefix: config.runner_name_prefix,
        wait: sleep,
        log,
      });
      return log(`golden ${name}`);
    }
    case "run": {
      if (values.repo) config.repo = values.repo;
      const release = acquireLock(root);
      fs.rmSync(path.join(root, "stop"), { force: true });
      const pool = new VmPool({
        root,
        config,
        golden: golden(root),
        tart: tart(),
        github: new GitHub({
          repo: config.repo,
          gh: resolveTool("gh", config.gh_path),
        }),
        once: values.once,
        log,
      });
      const drain = () => {
        log("draining");
        pool.signalled = true;
      };
      process.on("SIGTERM", drain);
      process.on("SIGINT", drain);
      log(`pool started for ${config.repo} (${config.labels.join(",")})`);
      try {
        await pool.run();
      } finally {
        release();
      }
      return log("pool stopped");
    }
    case "stop": {
      fs.writeFileSync(path.join(root, "stop"), "", { mode: 0o600 });
      // Waits for a live controller to drain; a stale lock does not hold it.
      while (lockOwnerAlive(path.join(root, "lock"))) await sleep(1_000);
      return log("stopped");
    }
    case "recover": {
      const release = acquireLock(root);
      try {
        const pool = new VmPool({
          root,
          config,
          golden: golden(root),
          tart: tart(),
          github: new GitHub({
            repo: values.repo ?? config.repo,
            gh: resolveTool("gh", config.gh_path),
          }),
          log,
        });
        await pool.recover();
      } finally {
        release();
      }
      return log("recovered");
    }
    case "status": {
      const { profile } = config;
      const vms = await tart().list();
      const active = fs
        .readdirSync(path.join(root, "active"), { withFileTypes: true })
        .map((e) => e.name);
      out.write(
        `${JSON.stringify(
          {
            vms,
            clones: vms.filter((vm) => vm.name.startsWith(profile.prefix))
              .length,
            active,
          },
          null,
          2,
        )}\n`,
      );
      return;
    }
    case "launch-agent": {
      const [, action = "print"] = positionals;
      const label = agentLabel(config);
      const plist = path.join(
        home,
        "Library/LaunchAgents",
        `${label}.plist`,
      );
      const domain = `gui/${process.getuid()}`;
      if (action === "print")
        return out.write(
          launchAgentPlist(root, {
            label,
            node: resolveTool("node", config.node_path),
          }),
        );
      if (action === "install") {
        const installed = installSource(root, { configFile: values.config });
        fs.mkdirSync(path.dirname(plist), { recursive: true });
        fs.writeFileSync(
          plist,
          launchAgentPlist(root, {
            label,
            node: resolveTool("node", installed.node_path),
          }),
          { mode: 0o644 },
        );
        execFileSync("/bin/launchctl", ["bootstrap", domain, plist]);
        return log(`loaded ${label}`);
      }
      if (action === "uninstall") {
        execFileSync("/bin/launchctl", ["bootout", `${domain}/${label}`], {
          stdio: "ignore",
        });
        fs.rmSync(plist, { force: true });
        return log(`unloaded ${label}`);
      }
      throw new Error("launch-agent takes print, install or uninstall");
    }
    default:
      throw new Error(USAGE);
  }
}

const COMMANDS = new Set([
  "install-tart",
  "install-firewall",
  "install-softnet",
  "install-source",
  "golden",
  "run",
  "stop",
  "recover",
  "status",
  "launch-agent",
]);
const USAGE =
  "usage: cli.mjs install-tart|install-firewall|install-softnet|install-source|golden|run [--once] [--repo o/r]|stop|recover|status|launch-agent [print|install|uninstall] (--config FILE [--root DIR] | --root DIR)";

if (
  process.argv[1] &&
  fileURLToPath(import.meta.url) === fs.realpathSync(process.argv[1])
) {
  main(process.argv.slice(2)).catch((error) => {
    console.error(
      `${new Date().toISOString()} ${error.code ?? error.message}${error.detail ? `: ${error.detail}` : ""}`,
    );
    process.exit(1);
  });
}
