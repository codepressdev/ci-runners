// Loaded into every Node process of a CI job with NODE_OPTIONS=--import=<this file>.
// In a process that holds an Actions runtime token (a JavaScript action: actions/cache,
// setup-node's `cache:`, setup-uv...) on a CI server VM (runner name fc-ci-*) it points the cache
// service at the host-local one, but only if that answers a TCP connect right now; anywhere else
// it does nothing. GitHub's real service stays reachable through the local one for everything it
// does not hold.
import net from "node:net";

const HOST = process.env.CI_HOSTCACHE_HOST || "172.31.250.1";
const PORT = Number(process.env.CI_HOSTCACHE_CACHE_PORT || 8802);
const local = `http://${HOST}:${PORT}/`;

if (
  process.env.ACTIONS_RUNTIME_TOKEN &&
  process.env.ACTIONS_RESULTS_URL &&
  process.env.ACTIONS_RESULTS_URL !== local &&
  (process.env.RUNNER_NAME || "").startsWith("fc-ci-")
) {
  const reachable = await new Promise((resolve) => {
    const socket = net.connect({ host: HOST, port: PORT, timeout: 400 });
    socket.once("connect", () => (socket.destroy(), resolve(true)));
    socket.once("timeout", () => (socket.destroy(), resolve(false)));
    socket.once("error", () => resolve(false));
  });
  if (reachable) {
    process.env.CI_HOSTCACHE_UPSTREAM_RESULTS_URL =
      process.env.ACTIONS_RESULTS_URL;
    process.env.ACTIONS_RESULTS_URL = local;
  }
}
