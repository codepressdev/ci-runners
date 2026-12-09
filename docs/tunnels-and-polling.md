# Tunnels and polling

The scheduler learns about queued jobs in one of two ways:

- **Webhook mode**: GitHub sends each `workflow_job` event to the scheduler's listener. GitHub must reach the listener, so you need a public URL in front of it.
- **Polling mode**: the scheduler reads every configured repository's queued jobs from the GitHub API on a timer. It needs no public URL, no tunnel and no open port.

The listener binds `127.0.0.1` on port 8787 (`webhook.port`, or `scheduler.port`, which wins). It never listens on a public address itself.

## Polling mode

Leave `webhook` and `public_url` out of `config.json`. That is all.

- **Start delay.** A queued job is seen within `scheduler.queued_poll_s` (default 15 s) plus one scheduler tick (`scheduler.tick_s`, 1 s). A job in a run the scheduler already watches is often seen within `scheduler.poll_s` (3 s).
- **API cost.** Each interval costs 4 run listings per repository (queued, in progress, waiting, pending) and one job listing per active run. With the default interval that is 960 + 240 × R requests an hour for R active runs. Every request is ETag-conditional, and an unchanged answer (304) does not count against the rate limit. A repository with 10 runs that all change every interval uses at most 3,360 counted requests an hour; an idle one uses none. The App's installation limit is at least 5,000 an hour, shared by every repository it serves, so raise `queued_poll_s` when you serve many busy repositories.
- **Rate limits.** A rate-limited answer holds every timed read until GitHub's reset time, and the scheduler logs `github_rate_limited` once per hold.
- **What you give up.** The listener takes no deliveries (it answers them 404). It serves `/place`, which the [router action](router-action.md) calls, only when `public_url` is set. Without `public_url` there is also no off-host guard, which needs to reach `/health` from outside ([hosted-fallback.md](hosted-fallback.md)).

You can run polling mode with a `public_url` too: jobs are still found by polling, and the tunnel serves only `/health` and `/place`.

The README section "Without a public webhook URL" has the details.

## Webhook mode

1. Choose a public hostname, for example `ci.example.com`.
2. Put a tunnel or reverse proxy in front of `127.0.0.1:8787` (options below).
3. Set both keys in `config.json` and re-run `install.sh`:

   ```json
     "public_url": "https://ci.example.com",
     "webhook": { "secret_path": "/etc/acme-ci/webhook-secret", "port": 8787 }
   ```

4. Set the App's webhook URL to `https://ci.example.com/webhook` and its secret to the contents of `webhook.secret_path` ([github-app.md](github-app.md)). The file must be readable by the CI user.
5. Run `sudo ./doctor --config /home/acme/ci-server/config.json`. Its `delivery` check fetches `<public_url>/health` through the tunnel.

`public_url` is where the tunnel serves these paths:

| Path       | Method | Who calls it                                                 | Notes                                                                                     |
| ---------- | ------ | ------------------------------------------------------------ | ----------------------------------------------------------------------------------------- |
| `/webhook` | POST   | GitHub's webhook deliveries                                  | Any path but `/place` and `/host/…` is taken as a delivery and checked against the secret |
| `/health`  | GET    | The route guard on the host, the off-host guard and `doctor` | A small JSON object with the scheduler's heartbeat age; no job names                      |
| `/healthz` | GET    | Liveness checks of the tunnel                                | Answers 200                                                                               |
| `/place`   | POST   | The router action ([router-action.md](router-action.md))     | Needs `router_oidc.audience`; each request carries a GitHub Actions OIDC token            |
| `/status`  | GET    | People                                                       | Optional. Through the tunnel it leaves job names out                                      |

Forward only these paths if your proxy can. `/status.json` holds job names and is served only to callers on the machine: the listener refuses it to any request that carries a forwarding header (`X-Forwarded-For`, `X-Real-IP`, `Forwarded` or a `CF-` header). Make sure your proxy adds one, then check from outside:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://ci.example.com/status.json   # must print 404
curl -s https://ci.example.com/health
```

Once `public_url` is set, the route guard on the host probes `<public_url>/health` too, and unsets every route when it stays unreachable for `route_guard.unhealthy_s` (60 s). A dead tunnel sends jobs to GitHub-hosted runners, as a dead server does.

## Tunnel options

Any of these works. Pick what fits your network; none is required by the runtime.

- **A reverse proxy on a host with a public address.** If this machine has a public address, or another machine you run does and can reach this one privately, run a TLS-terminating proxy there. For example with Caddy, which gets a certificate and adds `X-Forwarded-For` by itself:

  ```
  ci.example.com {
    @ci path /webhook /health /healthz /place /status
    reverse_proxy @ci 127.0.0.1:8787
    respond 404
  }
  ```

  If the proxy runs on another machine, carry the port to it over SSH (`ssh -N -R 8787:127.0.0.1:8787 admin@198.51.100.7`, run from this machine) and point the proxy at its own `127.0.0.1:8787`. Leave the listener on `127.0.0.1`: the route guard reads `/status.json` there.

- **Cloudflare Tunnel.** `cloudflared` runs on this machine and connects out, so no inbound port is opened. Route the hostname to the listener in its ingress rules:

  ```yaml
  ingress:
    - hostname: ci.example.com
      service: http://127.0.0.1:8787
    - service: http_status:404
  ```

- **Tailscale Funnel.** It publishes a port of this machine at the machine's `ts.net` name over HTTPS. Use that name as `public_url`.
- **ngrok**, or another hosted tunnel, with a reserved domain so `public_url` does not change.

Whatever you use, `public_url` must stay the same: the App's webhook URL, the router's `place_url` and the off-host guard's copy of the config all name it.
