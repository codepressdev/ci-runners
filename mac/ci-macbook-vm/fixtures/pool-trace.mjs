// Trace what a pool says to GitHub over one job, for the equivalence test.
//
//   node pool-trace.mjs <folder holding pool.mjs and tart.mjs> <config.json>
//   await trace(folder, rawConfig)
//
// Loads the pool from the folder it is given (this package's, or another copy
// of the pool), runs one job through it with a fake Tart and a fake `gh`, and
// prints every `gh` call as JSON: the binary, its argv, the body it read on
// stdin and the PATH it ran with. That covers the runner registration (name,
// labels, group) and every write to the heartbeat variable. The test runs
// another copy (the live pool) as a child process, so that copy never shares
// a module graph with the test, and this package's copy through `trace`.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

/** `{ calls, variables }` for one job through the pool in `folder`. */
export async function trace(folder, raw) {
  const load = (name) => import(pathToFileURL(path.join(folder, name)).href);
  const { loadConfig, VmPool } = await load("pool.mjs");
  const { GitHub } = await load("tart.mjs");

  const config = loadConfig(raw);
  const flush = () => new Promise((resolve) => setImmediate(resolve));
  const settle = async () => {
    for (let i = 0; i < 20; i += 1) await flush();
  };

  // Fake `gh api`: a runner list, JIT registration and the variables API.
  const calls = [];
  const runners = new Map();
  const variables = new Map();
  let nextId = 41;
  const reply = (body) => ({
    code: 0,
    stdout: JSON.stringify(body),
    stderr: "",
  });
  const notFound = { code: 1, stdout: "", stderr: "gh: Not Found (HTTP 404)" };
  const run = async (file, args, { env, input }) => {
    const body = input === undefined ? null : JSON.parse(input);
    calls.push({ file, args, body, path: env.PATH });
    const method = args[args.indexOf("--method") + 1];
    const endpoint = args.find((arg) => arg.startsWith("repos/"));
    const rest = endpoint.split("/").slice(3).join("/");
    if (rest === "actions/runners/generate-jitconfig") {
      const id = nextId++;
      runners.set(id, { id, name: body.name, status: "online", busy: false });
      return reply({
        runner: { id, name: body.name },
        encoded_jit_config: "QUJD",
      });
    }
    if (rest.startsWith("actions/runners?"))
      return reply({ runners: [...runners.values()] });
    const runner = /^actions\/runners\/(\d+)$/.exec(rest);
    if (runner) {
      const id = Number(runner[1]);
      if (!runners.has(id)) return notFound;
      if (method === "DELETE") runners.delete(id);
      return reply(method === "DELETE" ? {} : runners.get(id));
    }
    const variable = /^actions\/variables(?:\/(\w+))?$/.exec(rest);
    if (variable) {
      if (method === "GET")
        return variables.has(variable[1])
          ? reply({ name: variable[1], value: variables.get(variable[1]) })
          : notFound;
      variables.set(body.name, body.value);
      return reply({});
    }
    throw new Error(`unexpected gh call: ${method} ${rest}`);
  };

  // Fake Tart: one golden; the runner's exit is held until the job "ends".
  const vms = new Set(["golden"]);
  const exits = [];
  const tart = {
    list: async () => [...vms].map((name) => ({ name, state: "stopped" })),
    exists: async (name) => vms.has(name),
    clone: async (_from, name) => vms.add(name),
    configure: async () => {},
    boot: () => ({ pid: 1, exited: new Promise(() => {}) }),
    exec: async (_name, argv) => {
      if (!argv[0].endsWith("/ci/start-runner"))
        return { code: 0, stdout: "", stderr: "" };
      return new Promise((resolve) => exits.push(resolve));
    },
    stop: async () => {},
    delete: async (name) => vms.delete(name),
  };

  const root = fs.mkdtempSync(path.join(os.tmpdir(), "pool-trace-"));
  const clock = { now: 1_800_000_000_000 };
  const github = new GitHub({
    repo: config.repo,
    run,
    ...(config.gh_path ? { gh: config.gh_path } : {}),
  });
  const pool = new VmPool({
    root,
    config,
    golden: "golden",
    tart,
    github,
    sample: async (running) => ({
      at: 1,
      load5: 1,
      available_gib: 512,
      pressure: "normal",
      swap_used_gib: 0,
      running_guests: running,
      native_busy: false,
    }),
    diskFree: () => 1_000,
    firewallAge: () => 1,
    now: () => clock.now,
    wait: async (ms) => {
      clock.now += ms;
      await flush();
    },
    uuid: () => "0123abcd-4567-89ef-0123-456789abcdef",
  });
  try {
    await pool.recover();
    await pool.tick(); // admits one guest, registers it, publishes free slots
    await settle();
    runners.forEach((r) => (r.busy = true));
    clock.now += config.governor.sample_seconds * 1000;
    await pool.tick(); // the guest is busy: zero free, published at once
    await settle();
    exits
      .splice(0)
      .forEach((exit) => exit({ code: 0, stdout: "", stderr: "" }));
    await settle(); // the job ends: VM and registration retired
    await pool.heartbeat(0, true); // the controller's exit write
    return { calls, variables: Object.fromEntries(variables) };
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

if (
  process.argv[1] &&
  fileURLToPath(import.meta.url) === fs.realpathSync(process.argv[1])
) {
  const [folder, configFile] = process.argv.slice(2);
  const raw = JSON.parse(fs.readFileSync(configFile, "utf8"));
  process.stdout.write(
    `${JSON.stringify(await trace(folder, raw), null, 2)}\n`,
  );
}
