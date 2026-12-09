// The pool runs from config alone: required keys are refused by name, every
// other name has a neutral default, and the installed copy works from any
// folder.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  defaultRoot,
  installSource,
  main,
  renderFirewall,
  resolvePool,
  resolveTool,
  SOURCE_FILES,
  stageFirewall,
} from "./cli.mjs";
import { goldenName } from "./golden.mjs";
import { loadConfig, NAME_DEFAULTS } from "./pool.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EXAMPLE = JSON.parse(
  fs.readFileSync(path.join(HERE, "pool.example.json"), "utf8"),
);
const MINIMAL = {
  os: "macos",
  repo: "acme/widgets",
  variable: "CI_POOL",
  labels: ["self-hosted", "macOS"],
};

function scratch(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pool-config-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** A folder holding executables named `names` (for PATH lookups). */
function toolDir(dir, names) {
  fs.mkdirSync(dir, { recursive: true });
  for (const name of names)
    fs.writeFileSync(path.join(dir, name), "#!/bin/sh\n", { mode: 0o755 });
  return dir;
}

test("a config without a repository, variable, labels or os is refused by name", () => {
  for (const key of ["repo", "variable", "labels", "os"]) {
    const { [key]: _gone, ...rest } = EXAMPLE;
    assert.throws(
      () => loadConfig(rest),
      new RegExp(`^TypeError: Missing pool configuration: ${key}$`),
      key,
    );
    assert.throws(
      () => loadConfig({ ...EXAMPLE, [key]: "" }),
      /Missing pool configuration/,
    );
  }
});

test("the CLI refuses a config without a repository and names the field", async (t) => {
  const dir = scratch(t);
  const { repo: _repo, ...rest } = EXAMPLE;
  const file = path.join(dir, "pool.json");
  fs.writeFileSync(file, JSON.stringify(rest));
  let printed = "";
  const out = { write: (chunk) => (printed += chunk) };
  for (const command of ["launch-agent", "install-source", "run"])
    await assert.rejects(
      main([command, "--config", file, "--root", dir], { out }),
      /Missing pool configuration: repo/,
      command,
    );
  assert.equal(printed, "", "nothing is printed or installed");
  assert.deepEqual(fs.readdirSync(dir), ["pool.json"]);
});

test("the required keys alone load, with neutral names for everything else", () => {
  const config = loadConfig({
    ...MINIMAL,
    ...Object.fromEntries(
      Object.entries(EXAMPLE).filter(
        ([key]) => !(key in MINIMAL) && key !== "runner_group_id",
      ),
    ),
  });
  assert.equal(config.runner_group_id, 1);
  assert.equal(config.network, "nat");
  assert.equal(config.profile.prefix, "ci-vm-c-");
  assert.equal(config.launch_agent_prefix, "local.ci-runners.mac-pool");
  assert.equal(config.app_support_folder, "ci-runners-mac-pool");
  assert.equal(config.gh_path, undefined);
  assert.equal(config.node_path, undefined);
  assert.equal(
    config.firewall.stamp,
    "/Library/Application Support/local.ci-runners.guest-firewall/applied",
  );
  for (const value of Object.values(NAME_DEFAULTS))
    assert.doesNotMatch(String(value), /codepress/i);
});

test("every name comes from config: clones, golden, runner group, firewall", (t) => {
  const config = loadConfig({
    ...EXAMPLE,
    runner_name_prefix: "acme",
    runner_group_id: 7,
    guest_firewall_label: "com.example.guest-fw",
  });
  assert.equal(config.profile.prefix, "acme-c-");
  assert.equal(
    loadConfig({ ...EXAMPLE, os: "linux", runner_name_prefix: "acme" }).profile
      .prefix,
    "acme-l-",
  );
  assert.match(
    goldenName({ base: {}, guest: {} }, "s", 0, "acme"),
    /^acme-golden-[0-9a-f]{12}$/,
  );
  assert.equal(config.runner_group_id, 7);

  const root = scratch(t);
  const { dir } = stageFirewall(root, config);
  assert.ok(fs.existsSync(path.join(dir, "com.example.guest-fw.plist")));
  const install = fs.readFileSync(path.join(dir, "install.sh"), "utf8");
  assert.match(
    install,
    /^dest="\/Library\/Application Support\/com\.example\.guest-fw"$/m,
  );
  assert.match(install, / -a com\.apple\/com-example-guest-fw$/m);
  assert.match(install, /^launchctl bootout system\/com\.example\.guest-fw /m);
  for (const name of fs.readdirSync(dir))
    assert.doesNotMatch(
      fs.readFileSync(path.join(dir, name), "utf8"),
      /@[A-Z_]+@/,
      name,
    );
  assert.throws(
    () => renderFirewall("@FIREWALL_OTHER@", config.firewall),
    /firewall_template_unfilled/,
  );
});

test("names that would break a plist, a hostname or a path are refused", () => {
  for (const [key, value] of [
    ["runner_name_prefix", "Acme"],
    ["runner_name_prefix", "a".repeat(25)],
    ["launch_agent_prefix", "nodots"],
    ["launch_agent_prefix", "a.b; rm"],
    ["guest_firewall_label", "a/b.c"],
    ["app_support_folder", "../up"],
    ["app_support_folder", ".."],
    ["gh_path", "gh"],
    ["node_path", '/opt/"node'],
    ["runner_group_id", 0],
  ])
    assert.throws(
      () => loadConfig({ ...EXAMPLE, [key]: value }),
      new RegExp(`Invalid pool configuration: ${key}`),
      `${key}=${value}`,
    );
});

test("gh and node: the config's path, else the first on PATH, else a named error", (t) => {
  const dir = scratch(t);
  const first = toolDir(path.join(dir, "first"), ["gh"]);
  const second = toolDir(path.join(dir, "second"), ["gh", "node"]);
  const envPath = ["relative/bin", first, second].join(":");
  assert.equal(resolveTool("gh", "/opt/x/gh", envPath), "/opt/x/gh");
  assert.equal(resolveTool("gh", undefined, envPath), path.join(first, "gh"));
  assert.equal(
    resolveTool("node", undefined, envPath),
    path.join(second, "node"),
  );
  assert.throws(
    () => resolveTool("node", undefined, first),
    (error) =>
      error.code === "tool_not_found" &&
      /set node_path in the pool config/.test(error.detail),
  );
});

test("the root is --root, else the config's application-support folder", (t) => {
  const dir = scratch(t);
  const file = path.join(dir, "pool.json");
  fs.writeFileSync(
    file,
    JSON.stringify({ ...EXAMPLE, app_support_folder: "acme-pool" }),
  );
  const home = path.join(dir, "home");
  assert.equal(
    resolvePool({ config: file, home }).root,
    path.join(home, "Library/Application Support/acme-pool"),
  );
  assert.equal(
    resolvePool({ config: file, root: path.join(dir, "r"), home }).root,
    path.join(dir, "r"),
  );
  assert.equal(
    defaultRoot(loadConfig(EXAMPLE), "/h"),
    "/h/Library/Application Support/ci-runners-mac-pool",
  );
  // No config anywhere: refused, never a built-in default.
  assert.throws(
    () => resolvePool({ home }),
    (error) => error.code === "config_missing",
  );
  assert.throws(
    () => resolvePool({ root: path.join(dir, "empty"), home }),
    (error) => error.code === "config_missing",
  );
});

test("install-source works from any folder depth and carries the governor from its own folder", async (t) => {
  const dir = scratch(t);
  // A copy of the pool folder, nested deeper than the package keeps it.
  const mac = path.join(dir, "a", "b", "c", "d", "pool");
  for (const relative of SOURCE_FILES)
    fs.cpSync(path.join(HERE, "..", relative), path.join(mac, relative));
  const bin = toolDir(path.join(dir, "bin"), ["gh", "node"]);
  const config = path.join(dir, "my-pool.json");
  fs.writeFileSync(
    config,
    JSON.stringify({ ...EXAMPLE, launch_agent_prefix: "com.example.pool" }),
  );
  const root = path.join(dir, "root with space");
  // The nested copy's own module: it must find its files relative to itself.
  const copy = await import(
    pathToFileURL(path.join(mac, "ci-macbook-vm/cli.mjs")).href
  );
  copy.installSource(root, { configFile: config, envPath: `${bin}:/usr/bin` });

  for (const relative of SOURCE_FILES)
    assert.deepEqual(
      fs.readFileSync(path.join(root, "source", relative)),
      fs.readFileSync(path.join(mac, relative)),
      relative,
    );
  const installed = JSON.parse(
    fs.readFileSync(path.join(root, "pool.json"), "utf8"),
  );
  assert.equal(installed.gh_path, path.join(bin, "gh"));
  assert.equal(installed.node_path, path.join(bin, "node"));
  assert.equal(fs.statSync(path.join(root, "pool.json")).mode & 0o777, 0o600);

  // The installed copy runs on its own, given only its root, as the
  // LaunchAgent starts it.
  const installedCli = await import(
    pathToFileURL(path.join(root, "source/ci-macbook-vm/cli.mjs")).href
  );
  let plist = "";
  await installedCli.main(["launch-agent", "print", "--root", root], {
    out: { write: (chunk) => (plist += chunk) },
  });
  assert.match(plist, /<string>com\.example\.pool<\/string>/);
  assert.match(plist, new RegExp(`<string>${bin}/node</string>`));
  assert.ok(
    plist.includes(`<string>${root}/source/ci-macbook-vm/cli.mjs</string>`),
  );

  // A second install keeps the host's tuned pool.json.
  fs.writeFileSync(
    path.join(root, "pool.json"),
    JSON.stringify({ ...installed, max_load5: 20 }),
  );
  installSource(root, { configFile: config, envPath: bin });
  assert.equal(
    JSON.parse(fs.readFileSync(path.join(root, "pool.json"), "utf8")).max_load5,
    20,
  );
});

test("install-source refuses a config it cannot install, before writing pool.json", (t) => {
  const root = scratch(t);
  const file = path.join(root, "bad.json");
  fs.writeFileSync(file, JSON.stringify({ ...EXAMPLE, repo: undefined }));
  assert.throws(
    () => installSource(root, { configFile: file, envPath: "" }),
    /Missing pool configuration: repo/,
  );
  fs.writeFileSync(file, JSON.stringify(EXAMPLE));
  assert.throws(
    () => installSource(root, { configFile: file, envPath: "" }),
    (error) => error.code === "tool_not_found",
  );
  assert.equal(fs.existsSync(path.join(root, "pool.json")), false);
});
