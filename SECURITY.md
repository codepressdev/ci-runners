# Security

## Who this runtime is for

ci-runners is meant for repositories that trust each other: one organization's own repositories, run by that organization on its own host. It is not built to run code from untrusted forks, or to serve several tenants who must be kept apart from each other.

What it does give you:

- Every job runs in its own Firecracker VM, which is destroyed when the job ends. The next job never sees the last one's disk or memory.
- fcd's firewall keeps guests off the host's own addresses, except the host cache ports it opens on purpose.
- The Actions cache and the Turborepo cache key every entry by repository and ref, the way GitHub's own cache does.
- Warm runners are kept only for a private repository whose fork pull request workflows are off.

## Known limits

These are known and not fixed yet. Decide with them in mind whether the runtime fits your setup.

**Placement requests are not limited per run or per repository.** Any workflow in a repository listed in `repositories` can get an OIDC token for the configured audience and call `/place` as often as it likes, with a new `stage` name each time and any job counts. Each call is counted as coming demand for `router.promise_ttl_s`. A flood of calls makes the scheduler send everyone's jobs to hosted runners, which costs money and takes the host away from the other repositories, and it can use up `router.hosted_daily_job_cap`. Each new decision also rewrites the scheduler's saved state. With more than one repository, one of them can degrade service for the others.

**The host caches run as the user that can read the App's private key.** The host caches, which guests talk to over the network, run as the CI user, and so do the Firecracker VMMs. The git mirror reads `config.json` and signs App tokens with the private key. A bug in a host cache, or an escape from a VM, therefore reaches the key. That key mints tokens that can register runners and administer every repository of the App's installation. The same user can also use fcd's control socket, and fcd runs as root and accepts file paths in some of its requests.

## What to do about it

- Serve only repositories whose authors you trust with the host. Do not serve several organizations, or teams that must not affect each other, from one host.
- In a public repository, keep pull requests from forks on GitHub-hosted runners (see `docs/hosted-fallback.md`).
- Install the GitHub App only on the repositories this host serves, keep it private, and keep its key readable only by the CI user (mode 0400).
- Keep the scheduler's listener on `127.0.0.1` and publish only the paths `docs/tunnels-and-polling.md` lists.
- Set `router.hosted_daily_job_cap` if hosted runner cost matters to you, and leave `router_oidc.audience` unset if you do not use the router: every `/place` request is then refused.

## Reporting a vulnerability

Please report security problems privately, not in a public issue or pull request.

1. Open the repository on GitHub: `codepressdev/ci-runners` (or `codepressdev/ci-route` for the router action).
2. Go to the **Security** tab and choose **Report a vulnerability**. This is GitHub's private vulnerability reporting: only you and the maintainers see the report.

If you cannot use GitHub's private reporting, email **security@codepress.dev** instead. <!-- leak-check: allow the maintainers' published security contact -->

Include:

- the commit of the package you ran;
- the component (fcd, the scheduler, the route guard, a host cache, the image builder, the Mac pool or the router action);
- what an attacker needs (a repository in `repositories`, a job in a VM, network access to the public URL, and so on) and what they gain;
- steps to reproduce, with config excerpts and logs. Remove private keys, tokens, webhook secrets and your own host names and addresses first.

What to expect:

- We acknowledge reports as soon as practicable, triage their severity, and keep you informed while we work on a fix.
- We coordinate a disclosure date with you. Critical and high findings are fixed before the next release.
- We credit you in the advisory, unless you ask us not to.

The limits listed above are already known; a report that shows a new way to exploit one, or a cheaper one, is still welcome.
