# Upgrade, rebuild and uninstall

The examples use the prefix `acme`, the package at `/opt/ci-runners` and the config at `/etc/acme-ci/config.json`. Every path below comes from the names `linux/ci_names.py` derives from `name_prefix`; with another prefix, replace `acme`.

## Upgrade

1. Optionally hold CI on the host for the window, so runs wait for it instead of moving to hosted runners:

   ```sh
   sudo -u acme /home/acme/ci-server/guard/bin/ci-maint --root /home/acme/ci-server hold --reason upgrade --max 30m
   ```

2. Pull the package and check the config against the new schema:

   ```sh
   cd /opt/ci-runners
   sudo git pull --ff-only
   sudo ./doctor --config /etc/acme-ci/config.json
   ```

3. Re-run the installer with the same settings as before:

   ```sh
   sudo FCD_VOLUME_SIZE=40G ./install.sh --config /etc/acme-ci/config.json
   ```

   It is idempotent: files are written only when they differ. It restarts the scheduler and the route guard and replaces the host caches one at a time. fcd restarts only when it holds no VMs. When it holds some, the installer says so and leaves the old daemon running; restart it once the host is idle (`sudo systemctl restart acme-fcd.service` destroys every VM).

   The scheduler's own installer (`linux/install-scheduler.sh`) only warns, and replaces nothing, when the git mirror's copy of `ci_runtime_config.py` (under `/usr/local/libexec/acme-hostcache`) differs from the one it installed; `install.sh` then runs the host cache installer, which replaces that copy. Running `install-scheduler.sh` alone, finish with `sudo CI_RUNNERS_CONFIG=/home/acme/ci-server/config.json bash linux/hostcache/install-hostcache.sh` when it warns.

4. Release the hold and check the host:

   ```sh
   sudo -u acme /home/acme/ci-server/guard/bin/ci-maint --root /home/acme/ci-server release
   sudo ./doctor --config /home/acme/ci-server/config.json
   ```

An upgrade does not rebuild the guest image. When `linux/bootstrap.pins.json` changed (a new Actions runner, Firecracker or Ubuntu release), rebuild it as below.

## Rebuild the guest image

`install.sh` builds a first image only when there is none. To build a new one, run the first-image step again with a new work directory, then install the result into fcd:

```sh
cd /opt/ci-runners
sudo python3 -B linux/bootstrap.py --config /home/acme/ci-server/config.json --work /var/tmp/acme-image-20261215
sudo CI_RUNNERS_CONFIG=/home/acme/ci-server/config.json FCD_REPLACE_IMAGE=1 bash linux/fcd/install-fcd.sh
```

`bootstrap.py` downloads and checks every input, builds the image (prepare, install, build) and stages it in `/var/lib/acme-firecracker-pool/assets`. `--dry-run` prints the plan. It refuses a work directory that already holds a build, so use a new one each time and delete old ones when you are done. Run it while the host is quiet: the builder VM needs `host.builder_memory_gib` plus 2 GiB. `install-fcd.sh` copies the image onto fcd's volume (`FCD_REPLACE_IMAGE=1` copies it even when one is there) with its kernel, initrd and `manifest.json`, which it installs only together with the rootfs, and restarts fcd only when it holds no VMs.

`bootstrap.py --pins <file>` takes another copy of `bootstrap.pins.json`, for example to move to a newer dated Ubuntu cloud image before the package does. Keep that copy outside the package, so `git pull` stays clean.

`linux/build_image.py` is the full builder behind `bootstrap.py`. It also runs the snapshot and check stages, which need a larger machine; the README's "Guest images" section shows its command. Its snapshots go to fcd with `FCD_SNAPSHOTS_FROM=<work>/build/native/snapshots` on `install-fcd.sh`, and restore stays off until you add `FCD_RESTORE=1` to `/etc/default/acme-fcd` and restart fcd (see the header of `linux/fcd/install-fcd.sh`).

## A custom image profile

The image's toolchain comes from a profile: a directory with `profile.json` and `bake.sh`. `linux/image_profile.py` documents every key. The package ships `linux/profiles/minimal/` (Ubuntu 24.04, the Actions runner, Node LTS and git; no Docker, no pnpm).

1. Copy the minimal profile outside the package:

   ```sh
   sudo cp -r /opt/ci-runners/linux/profiles/minimal /etc/acme-ci/profiles/widgets
   ```

2. Edit `/etc/acme-ci/profiles/widgets/profile.json`. For example, to give jobs Docker and a few packages:

   ```json
   "name": "widgets",
   "toolchains": {
     "apt": ["jq", "zip"],
     "node": { "version": "26.15.1", "sha256": "382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae" },
     "pnpm": false,
     "docker": true
   },
   "prepull_images": ["postgres:17"],
   "readiness": { "docker": true, "pnpm": false, "clients": false, "kernel_release": "6\\.8\\.0-[0-9]+-generic" }
   ```

   `toolchains.docker` installs Docker Engine, and `readiness.docker` makes a guest count as ready only once Docker passes a smoke container. `prepull_images` needs Docker. A profile with `toolchains.pnpm` true takes a pnpm version and checksum (`build_image.py --pnpm-version --pnpm-sha256`). Files the image should carry go in `inputs`, relative to the profile directory or its `input_root`.

3. Put anything else the image needs in `bake.sh`. It runs as root in the builder VM after the toolchains are in.
4. Build and install it:

   ```sh
   sudo python3 -B linux/bootstrap.py --config /home/acme/ci-server/config.json \
     --profile /etc/acme-ci/profiles/widgets --work /var/tmp/acme-image-20261215
   sudo CI_RUNNERS_CONFIG=/home/acme/ci-server/config.json FCD_REPLACE_IMAGE=1 bash linux/fcd/install-fcd.sh
   ```

A profile that names a missing input stops the build before any download, naming the input.

## Uninstall

Do the steps in this order. The first two move CI to hosted runners before anything on the host stops.

1. Stop the route guard, so it cannot set the routes again:

   ```sh
   sudo systemctl --user -M acme@ disable --now ci-server-route-guard.service
   ```

2. Unset the route variables, so new runs go to hosted runners:

   ```sh
   sudo sh -c 'CI_APP_ID=1001 CI_APP_PRIVATE_KEY="$(cat /etc/acme-ci/app.pem)" \
     python3 -B /opt/ci-runners/linux/route_guard.py offhost-unset --config /home/acme/ci-server/config.json'
   ```

   Or delete them with `gh variable delete <name> --repo acme/widgets`. Then wait until `http://127.0.0.1:8787/status` shows no queued or running job.

3. Remove the uplink watch:

   ```sh
   sudo bash /opt/ci-runners/linux/install-uplink-watch.sh uninstall --config /home/acme/ci-server/config.json
   ```

4. Stop the scheduler and its recovery timer:

   ```sh
   sudo systemctl --user -M acme@ disable --now ci-server-scheduler-recover.timer ci-server-scheduler.service
   ```

5. Stop the host caches and drop their loopback address:

   ```sh
   sudo systemctl disable --now ci-hostcache@gitmirror ci-hostcache@actions_cache ci-hostcache@cacheproxy ci-hostcache@turbo
   sudo ip addr del 172.31.250.1/32 dev lo
   ```

6. If you applied fcd's disk tunings, roll them back while fcd's tools are still there:

   ```sh
   python3 -I /usr/local/libexec/acme-fcd/tune_io.py status
   sudo python3 -I /usr/local/libexec/acme-fcd/tune_io.py rollback
   ```

7. Stop fcd, which destroys every VM, TAP device and firewall rule it owns, then its volume's mount:

   ```sh
   sudo systemctl disable --now acme-fcd.service
   sudo systemctl disable --now var-lib-fcd.mount
   ```

8. Remove the units, programs, data and settings:

   ```sh
   sudo rm -rf /etc/systemd/system/acme-fcd.service /etc/systemd/system/acme-fcd.service.d \
     /etc/systemd/system/var-lib-fcd.mount /etc/systemd/system/ci-hostcache@.service \
     /etc/systemd/system/acmeci.slice
   sudo rm -rf /usr/local/libexec/acme-fcd /usr/local/libexec/acme-hostcache /usr/local/libexec/acme-firecracker
   sudo rm -rf /var/lib/fcd.img /var/lib/fcd /var/lib/ci-hostcache \
     /var/lib/acme-firecracker-pool /var/lib/acme-firecracker-build /var/tmp/acme-bootstrap
   sudo rm -f /etc/default/acme-hostcache /etc/default/acme-uplink-watch /etc/default/acme-fcd
   sudo rm -f /etc/sysctl.d/90-acme-ip-forward.conf /etc/sudoers.d/acme-ci-runners \
     /etc/polkit-1/rules.d/50-acme-ci-runners.rules
   sudo systemctl daemon-reload
   ```

   IPv4 forwarding stays on until the next boot. Turn it off now (`sudo sysctl -w net.ipv4.ip_forward=0`) only if nothing else on the machine, such as Docker, needs it.

9. Remove the CI user, with its home (`/home/acme`: the runtime's state, logs and user units):

   ```sh
   sudo loginctl disable-linger acme
   sudo systemctl stop "user@$(id -u acme).service"
   sudo userdel --remove acme
   sudo groupdel acme 2>/dev/null || true
   ```

10. Remove your own files: `/etc/acme-ci` (the config, the App key and the webhook secret), any image work directories under `/var/tmp`, and `/opt/ci-runners`.
11. On GitHub, remove leftover runner registrations of this host, if any:

    ```sh
    gh api repos/acme/widgets/actions/runners --paginate \
      --jq '.runners[] | select(any(.labels[]; .name | startswith("acme-ci-"))) | .id' |
      while read -r id; do gh api -X DELETE "repos/acme/widgets/actions/runners/$id"; done
    ```

    Then uninstall the GitHub App from the repositories (or delete it), and remove the off-host guard workflow, its `ci-route-guard` environment and the `CI_APP_ID` variable if you added them.
