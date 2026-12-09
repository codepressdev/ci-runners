// The macOS root-job guard admits GitHub-hosted runners, Mac VM pool
// guests and remote-host pool VMs only. Fake `sysctl` and `hostname` on PATH stand in for the machine.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";

const GUARD = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "disposable-runner-guard.sh",
);
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "vm-guard-"));
after(() => fs.rmSync(scratch, { recursive: true, force: true }));

const which = (tool) =>
  spawnSync("/bin/sh", ["-c", `command -v ${tool}`], {
    encoding: "utf8",
    env: { PATH: "/usr/bin:/bin" },
  }).stdout.trim();
const PYTHON3 = which("python3");

let machines = 0;
/**
 * tools: "system" puts /usr/bin and /bin on PATH (plutil on macOS, python3 where present);
 * "python3" offers python3 alone (plutil absent, as on Linux); "none" offers neither.
 */
function guard(
  { environment, name, vmm, hostname, env: extra = {}, args = [] },
  tools = "system",
) {
  const bin = path.join(scratch, String(machines++));
  fs.mkdirSync(bin);
  const fake = (tool, output) =>
    fs.writeFileSync(path.join(bin, tool), `#!/bin/sh\necho '${output}'\n`, {
      mode: 0o755,
    });
  fake("sysctl", vmm);
  fake("hostname", hostname);
  if (tools === "python3") fs.symlinkSync(PYTHON3, path.join(bin, "python3"));
  const env = {
    PATH: tools === "system" ? `${bin}:/usr/bin:/bin` : bin,
    ...extra,
  };
  if (environment !== undefined) env.RUNNER_ENVIRONMENT = environment;
  if (name !== undefined) env.RUNNER_NAME = name;
  return spawnSync("/bin/bash", [GUARD, ...args], { env, encoding: "utf8" });
}

function poolConfig(config) {
  const file = path.join(scratch, `pool-${machines++}.json`);
  fs.writeFileSync(file, JSON.stringify(config));
  return file;
}

const guestNamed = (clone, env = {}) => ({
  environment: "self-hosted",
  name: clone,
  vmm: "1",
  hostname: clone,
  env,
});

// Our pool sets runner_name_prefix "cpvm"; a workflow passes it to the guard as CI_VM_RUNNER_NAME_PREFIX.
const clone = "cpvm-c-1c2e701e23964772";
const guest = guestNamed(clone, { CI_VM_RUNNER_NAME_PREFIX: "cpvm" });

test("GitHub-hosted runners and pool guests are admitted", () => {
  const hosted = guard({
    environment: "github-hosted",
    name: "GitHub Actions 7",
    vmm: "1",
    hostname: "x",
  });
  assert.equal(hosted.status, 0, hosted.stdout + hosted.stderr);
  assert.match(hosted.stdout, /GitHub-hosted/);
  const vm = guard(guest);
  assert.equal(vm.status, 0, vm.stdout + vm.stderr);
  assert.match(vm.stdout, /Mac VM pool guest \(cpvm-c-1c2e701e23964772\)/);
  assert.equal(guard({ ...guest, hostname: `${clone}.local` }).status, 0);
});

test("with no prefix set, a guest of the pool's default prefix is admitted and no other prefix is", () => {
  const ours = guard(guestNamed("ci-vm-c-1c2e701e23964772"));
  assert.equal(ours.status, 0, ours.stdout + ours.stderr);
  assert.match(ours.stdout, /Mac VM pool guest \(ci-vm-c-1c2e701e23964772\)/);
  // The package carries no deployment's prefix: a cpvm clone needs that prefix set.
  const other = guard(guestNamed(clone));
  assert.equal(other.status, 1);
  assert.match(other.stdout, /^::error::.*not a pool clone \(ci-vm-c-<16 hex>\)/);
});

test("the prefix comes from a pool config file, which wins over the environment", (t) => {
  const tools = ["system"];
  if (PYTHON3) tools.push("python3");
  else t.diagnostic("no python3 here: the plutil-less path is not tried");
  const acme = poolConfig({ os: "macos", runner_name_prefix: "acme" });
  for (const mode of tools) {
    const admitted = guard(
      {
        ...guestNamed("acme-c-00112233445566ff", {
          CI_VM_RUNNER_NAME_PREFIX: "cpvm",
        }),
        args: ["--config", acme],
      },
      mode,
    );
    assert.equal(admitted.status, 0, mode + admitted.stdout + admitted.stderr);
    assert.match(admitted.stdout, /Mac VM pool guest \(acme-c-00112233445566ff\)/);
    const refused = guard(
      { ...guestNamed(clone), args: [`--config=${acme}`] },
      mode,
    );
    assert.equal(refused.status, 1, mode);
    assert.match(refused.stdout, /^::error::.*not a pool clone \(acme-c-<16 hex>\)/, mode);
    // A config without runner_name_prefix means the pool's default.
    const bare = guard(
      {
        ...guestNamed("ci-vm-c-00112233445566ff"),
        args: ["--config", poolConfig({ os: "macos" })],
      },
      mode,
    );
    assert.equal(bare.status, 0, mode + bare.stdout + bare.stderr);
  }
});

test("a config the guard cannot read, or cannot read without plutil or python3, is refused", () => {
  const acme = poolConfig({ runner_name_prefix: "acme" });
  const name = "acme-c-00112233445566ff";
  for (const [label, machine, tools] of [
    ["no plutil or python3", { ...guestNamed(name), args: ["--config", acme] }, "none"],
    ["missing file", { ...guestNamed(name), args: ["--config", path.join(scratch, "absent.json")] }, "system"],
    ["no file named", { ...guestNamed(name), args: ["--config"] }, "system"],
    ["unknown argument", { ...guestNamed(name), args: ["--prefix", "acme"] }, "system"],
  ]) {
    const result = guard(machine, tools);
    assert.equal(result.status, 1, label);
    assert.match(result.stdout, /^::error::disposable-runner-guard: /, label);
  }
});

test("a prefix the pool would refuse is refused", () => {
  for (const [label, machine] of [
    ["environment", guestNamed("Bad Prefix-c-00112233445566ff", { CI_VM_RUNNER_NAME_PREFIX: "Bad Prefix" })],
    ["environment regex", guestNamed("x-c-00112233445566ff", { CI_VM_RUNNER_NAME_PREFIX: ".*" })],
    [
      "config",
      {
        ...guestNamed("ci-vm-c-00112233445566ff"),
        args: ["--config", poolConfig({ runner_name_prefix: "Bad Prefix" })],
      },
    ],
    [
      "config number",
      {
        ...guestNamed("ci-vm-c-00112233445566ff"),
        args: ["--config", poolConfig({ runner_name_prefix: 7 })],
      },
    ],
  ]) {
    const result = guard(machine);
    assert.equal(result.status, 1, label);
    assert.match(result.stdout, /^::error::disposable-runner-guard: .* is not a pool runner_name_prefix/, label);
  }
});

test("a pool's host runner is refused", () => {
  const host = guard({
    environment: "self-hosted",
    name: "mac-host-runner",
    vmm: "0",
    hostname: "build-mac",
  });
  assert.equal(host.status, 1);
  assert.match(
    host.stdout,
    /::error::.*not a pool clone.*not a virtual machine/,
  );
});

test("each guest property is required on its own", () => {
  for (const [label, overrides] of [
    ["host renamed like a clone", { vmm: "0" }],
    ["another VM", { name: "lima-runner", hostname: "lima-runner" }],
    ["hostname mismatch", { hostname: "cpvm-c-0000000000000000" }],
    ["no runner name", { name: undefined }],
    [
      "unknown environment",
      { environment: undefined, name: undefined, vmm: "0" },
    ],
    ["unreadable sysctl", { vmm: "" }],
  ]) {
    const result = guard({ ...guest, ...overrides });
    assert.equal(result.status, 1, label);
    assert.match(result.stdout, /^::error::/, label);
  }
});

const remote = {
  environment: "self-hosted",
  name: "fc-ci-0123456789abcdef0123456789abcdef",
  vmm: "1",
  hostname: "admin-vm",
};

test("a remote-host pool VM is admitted whatever its hostname", () => {
  const vm = guard(remote);
  assert.equal(vm.status, 0, vm.stdout + vm.stderr);
  assert.match(
    vm.stdout,
    /remote-host pool VM \(fc-ci-0123456789abcdef0123456789abcdef\)/,
  );
});

test("a remote-host pool runner name is not enough on its own", () => {
  for (const [label, overrides] of [
    ["not a VM", { vmm: "0" }],
    ["unreadable sysctl", { vmm: "" }],
    ["short vm id", { name: "fc-ci-0123456789abcdef" }],
    ["upper-case vm id", { name: "fc-ci-0123456789ABCDEF0123456789ABCDEF" }],
  ]) {
    const result = guard({ ...remote, ...overrides });
    assert.equal(result.status, 1, label);
    assert.match(result.stdout, /^::error::/, label);
  }
});

test("a pool's host and its persistent runner are refused under a remote-pool name too", () => {
  for (const [label, machine] of [
    [
      "persistent host runner",
      {
        environment: "self-hosted",
        name: "mac-host-runner",
        vmm: "0",
        hostname: "build-mac",
      },
    ],
    [
      "pool host claiming an fc-ci name",
      {
        environment: "self-hosted",
        name: remote.name,
        vmm: "0",
        hostname: "build-mac",
      },
    ],
    [
      "fc-ci name whose hostname matches but kern.hv_vmm_present is 0",
      { ...remote, vmm: "0", hostname: remote.name },
    ],
  ]) {
    const result = guard(machine);
    assert.equal(result.status, 1, label);
    assert.match(result.stdout, /^::error::.*not a virtual machine/, label);
  }
});
