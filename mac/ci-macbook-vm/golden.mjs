import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { NO_MACOS_GUEST_PLACE } from "./macos-guest-places.mjs";
import { CommandError } from "./tart.mjs";

/**
 * The golden's name changes whenever the base, a guest pin, the script or the
 * disk size does, so a resized golden is built alongside the one in use.
 * `prefix` is the pool's runner_name_prefix.
 */
export function goldenName(pins, script, diskGib, prefix = "ci-vm") {
  const input = { base: pins.base, guest: pins.guest, script };
  if (diskGib) input.diskGib = diskGib;
  const hash = createHash("sha256")
    .update(JSON.stringify(input))
    .digest("hex")
    .slice(0, 12);
  return `${prefix}-golden-${hash}`;
}

export function provisionInput(pins, script) {
  const { node, pnpm, rustup, runner } = pins.guest;
  const vars = {
    PIN_NODE_VERSION: node.version,
    PIN_NODE_URL: node.url,
    PIN_NODE_SHA256: node.sha256,
    PIN_PNPM_VERSION: pnpm.version,
    PIN_PNPM_URL: pnpm.url,
    PIN_PNPM_SHA256: pnpm.sha256,
    PIN_RUSTUP_URL: rustup.url,
    PIN_RUSTUP_SHA256: rustup.sha256,
    PIN_RUST_TOOLCHAIN: rustup.toolchain,
    PIN_RUNNER_URL: runner.url,
    PIN_RUNNER_SHA256: runner.sha256,
  };
  for (const value of Object.values(vars))
    if (!/^[\w.:/+-]+$/.test(value)) throw new CommandError("pin_invalid");
  const exports = Object.entries(vars)
    .map(([key, value]) => `export ${key}='${value}'`)
    .join("\n");
  return `${exports}\n${script}`;
}

/**
 * Build (once) the stopped golden VM every job clones: the pinned base image
 * plus Node, pnpm, Rust and the Actions runner. Returns its name.
 */
export async function buildGolden({
  root,
  tart,
  pins,
  script,
  cpu = 6,
  memoryGib = 16,
  diskGib,
  prefix = "ci-vm",
  wait,
  log = () => {},
}) {
  const name = goldenName(pins, script, diskGib, prefix);
  if (await tart.exists(name)) return name;
  const build = name.replace(`${prefix}-golden-`, `${prefix}-build-`);
  if (await tart.exists(build)) await tart.delete(build);
  if (!(await tart.exists(pins.base.ref))) {
    log(`pulling ${pins.base.ref}`);
    await tart.pull(pins.base.ref);
  }
  let exited;
  let vm;
  try {
    await tart.clone(pins.base.ref, build);
    await tart.configure(build, { cpu, memoryGib, diskGib });
    vm = tart.boot(build, {
      log: path.join(root, "logs", `${build}.log`),
    });
    vm.exited.then((code) => (exited = code));
    for (let attempt = 0; ; attempt += 1) {
      if (exited === NO_MACOS_GUEST_PLACE)
        throw new CommandError(
          "no_capacity",
          "two macOS virtual machines are already running on this machine",
        );
      if (exited !== undefined || attempt > 150)
        throw new CommandError("golden_boot_failed");
      const ready = await tart.exec(build, ["/usr/bin/true"], {
        timeoutMs: 15_000,
      });
      if (ready.code === 0) break;
      await wait(2_000);
    }
    log("provisioning");
    const result = await tart.exec(build, ["/bin/bash", "-s"], {
      input: provisionInput(pins, script),
      timeoutMs: 3_600_000,
    });
    if (result.code !== 0)
      throw new CommandError(
        "golden_provision_failed",
        result.stderr.slice(-2000),
      );
    log(result.stdout.trim());
    // `tart stop` can cut a Linux guest off before its page cache reaches the
    // disk; flush first so the golden keeps the provisioning's last writes.
    const synced = await tart.exec(build, ["/bin/sync"], {
      timeoutMs: 120_000,
    });
    if (synced.code !== 0) throw new CommandError("golden_sync_failed");
    await tart.stop(build);
    await vm.exited;
    await tart.rename(build, name);
  } catch (error) {
    await tart.stop(build).catch(() => {});
    // A guest that outlived its stop would keep its place.
    vm?.kill();
    await tart.delete(build).catch(() => {});
    throw error;
  }
  fs.writeFileSync(
    path.join(root, "golden.json"),
    JSON.stringify(
      {
        name,
        base: pins.base.ref,
        disk_gib: diskGib ?? null,
        guest: pins.guest,
      },
      null,
      2,
    ),
    { mode: 0o600 },
  );
  return name;
}
