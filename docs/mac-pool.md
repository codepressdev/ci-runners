# The Mac pool

`mac/` runs GitHub Actions jobs in single-use Tart VMs on an Apple-silicon Mac, with macOS guests or Linux arm64 guests. It is separate from the Linux host: it has its own config file and its own installer, and it does not use `install.sh`, `doctor` or `config.json`.

[mac/README.md](../mac/README.md) covers everything: prerequisites, the config keys, the install commands, golden images, the pf guest firewall, the heartbeat variable, removal, and the licenses of what it downloads.

A few things differ from the Linux host:

- **Credentials.** The pool calls GitHub with a signed-in `gh` login (`gh auth login`), not the GitHub App. That login needs to manage self-hosted runners and Actions variables on the repository.
- **Routing.** Jobs reach the pool by asking for its `labels`. The pool writes its free slots to a repository variable (`variable`) every few seconds, which your own router can read. The route guard does not manage the pool's labels.
- **Concurrency.** At most 2 macOS guests per Mac, which Apple's license allows, and at most 4 Linux guests.

## Guarding jobs that run as root

`mac/ci-macbook-vm/disposable-runner-guard.sh` exits non-zero unless the job runs on a GitHub-hosted runner, a pool guest or a remote-host pool VM. A job that works as root can run it as its first step, so the job refuses to run on a machine that would outlive it.

The guard recognizes a pool guest by its runner name and hostname, `<runner_name_prefix>-c-<16 hex>`. A guest has no copy of the pool config, so tell the guard your prefix in one of two ways:

- set `CI_VM_RUNNER_NAME_PREFIX` to the pool's `runner_name_prefix`, for example from a repository variable;
- or pass `--config <file>` with a copy of the pool config, which wins over the variable.

With neither, the guard uses the default prefix, `ci-vm`.

```yaml
steps:
  - uses: actions/checkout@v4
  - name: Refuse to run outside a disposable runner
    env:
      CI_VM_RUNNER_NAME_PREFIX: ${{ vars.CI_VM_RUNNER_NAME_PREFIX }}
    run: bash path/to/disposable-runner-guard.sh
```

Keep a copy of the guard script in your repository, or check out this package to get it.
