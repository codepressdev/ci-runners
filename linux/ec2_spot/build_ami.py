#!/usr/bin/env python3
"""Build the EC2 image (AMI) the ec2_spot provider's instances boot from, from a toolchain profile.

    python3 linux/ec2_spot/build_ami.py --profile linux/profiles/minimal --region us-east-1 --subnet subnet-0aaa
    python3 linux/ec2_spot/build_ami.py --arch arm64 ...   # an AWS Graviton image

The profile is the same directory the Firecracker image builder takes (image_profile.py: `profile.json` and
`bake.sh`), so a team keeps one toolchain profile for both. Stdlib only; AWS calls go through aws.py.

0. Architecture. `--arch x86_64` (the default) or `arm64` (AWS Graviton). It picks the base image's SSM parameter,
   the builder's default type (m7i.large or m7g.large), and the pins: the runner row of bootstrap.pins.json (`runner`
   or `runner_arm64`), the profile's Node checksum (`sha256` or `sha256_arm64`) and `--pnpm-sha256` (the tarball of
   that arch). The plan refuses a builder type or a missing pin of another arch; ami-setup.sh reads the arch's names
   from build.json and checks them against the instance (`uname -m`, `dpkg --print-architecture`).
1. Base image. Canonical's current Ubuntu 24.04 image for the arch, from its public SSM parameter, or `--base-ami`;
   either must be available and of the arch (`base_image_unusable` otherwise).
2. Builder. One on-demand instance in `--subnet`, with a temporary security group (no inbound rule) in the subnet's
   VPC. Its user data carries a checksummed payload (ami-setup.sh, the instance agent and its unit, the profile's
   files and the runner pin from bootstrap.pins.json) and runs ami-setup.sh: the job user, the profile's apt packages,
   Node, pnpm and Docker, its bake.sh, the Actions runner, the agent (enabled, not started), the prepull images and the
   profile's readiness.
   The user data is gzip-compressed (cloud-init unpacks it).
3. Readiness. The user data writes `ci-runners-ami <nonce> ready` (or `... failed <step> <status>`) on the serial
   console, read with GetConsoleOutput, so the builder needs no IAM role. Then the instance is stopped, CreateImage
   runs with its tags (profile, package commit, runner version) and the builder is terminated once the image is
   available.
4. Output. The image id and its architecture, as JSON on stdout. `--dry-run` prints the plan and calls nothing.
5. Cleanup. The builder and the security group are terminated and deleted on success, on failure, on Ctrl-C and on
   SIGTERM or SIGHUP (and an image that never became available is deregistered and its snapshots deleted); each is
   found by its id and by the
   build's tag, so one whose create reply was lost goes too. `--keep-on-failure` keeps them after a failure, for
   debugging.

Exit status: 0 built; 1 the build failed (the error names the failure); 2 refused before anything was launched; 3
built, but cleanup left resources behind (named in the output).

The payload travels in the user data, so a profile's staged inputs must fit EC2's 16 KiB user data limit once
compressed; the plan refuses a larger one before anything is launched. The profile's `readiness.kernel_release` is
the Firecracker guest kernel's and is not checked here (EC2 instances run Ubuntu's AWS kernel). docs/ec2-spot.md has
the IAM actions this needs.
"""

import argparse
import base64
import datetime
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tarfile
import time

LINUX = Path(__file__).resolve().parent.parent
if str(LINUX) not in sys.path:
    sys.path.insert(0, str(LINUX))

import image_profile  # noqa: E402
from ec2_spot import aws  # noqa: E402

HERE = Path(__file__).resolve().parent
PINS = LINUX / "bootstrap.pins.json"
UBUNTU_PARAMETER = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
UBUNTU_PARAMETERS = {aws.X86_64: UBUNTU_PARAMETER,
                     aws.ARM64: "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"}
BUILDER_TYPES = {aws.X86_64: "m7i.large", aws.ARM64: "m7g.large"}  # --instance-type's default, by arch
RUNNER_ROWS = {aws.X86_64: "runner", aws.ARM64: "runner_arm64"}  # the pins file's runner row, by arch
NODE_SHA_KEYS = {aws.X86_64: "sha256", aws.ARM64: "sha256_arm64"}  # the profile's Node checksum, by arch
# Each arch's names where ami-setup.sh needs one: the kernel's (`uname -m`), Debian's (`dpkg --print-architecture`,
# apt and Docker platforms) and the one the Actions runner, Node and pnpm downloads use.
ARCH_NAMES = {aws.X86_64: {"uname": "x86_64", "deb": "amd64", "download": "x64"},
              aws.ARM64: {"uname": "aarch64", "deb": "arm64", "download": "arm64"}}
USER_DATA_LIMIT = 16384  # bytes, before base64: EC2's limit
MARKER = "ci-runners-ami"
AGENT_PATH = "/opt/ci-runners/ec2_spot_agent.py"  # agent/ci-spot-agent.service's ExecStart
TAG_BUILD = "ci-runners:ami-build"
TAG_PROFILE = "ci-runners:profile"
TAG_COMMIT = "ci-runners:package-commit"
TAG_RUNNER = "ci-runners:runner-version"
DONE_STATES = {"stopping", "stopped", "shutting-down", "terminated"}
CONFIRM_PASSES = 3  # empty cleanup passes, `poll_s` apart, before a create that got no answer is taken as not there


class BuildError(RuntimeError):
    """A failed build: `code` is fixed, `detail` says what it is about."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)


# ------------------------------------------------------------------- plan


def runner_pin(path=PINS, arch=aws.X86_64):
    """The Actions runner pin of `arch`: the pins file's `runner` row, or for arm64 its `runner_arm64` row, which
    must name the same version (a file whose rows were not bumped together is refused)."""
    pins = json.loads(Path(path).read_text())
    rows = [pins.get(RUNNER_ROWS[aws.X86_64]), pins.get(RUNNER_ROWS[arch])]
    for row in rows:
        if not (isinstance(row, dict) and re.fullmatch(r"\d+\.\d+\.\d+", str(row.get("version", "")))
                and re.fullmatch(r"[a-f0-9]{64}", str(row.get("sha256", "")))):
            raise BuildError("runner_pin_invalid", f"{path}: no valid {RUNNER_ROWS[arch]} row (version, sha256)")
    base, row = rows
    if row["version"] != base["version"]:
        raise BuildError("runner_pin_invalid", f"{path}: {RUNNER_ROWS[arch]} is {row['version']}, runner is "
                         f"{base['version']}")
    return {"version": row["version"], "sha256": row["sha256"]}


def node_pin(profile, arch):
    """The profile's Node pin for `arch` ({"version", "sha256"}), or None for a profile without Node. A profile with
    Node but no checksum of the arch's tarball is refused: the download is never left unchecked."""
    node = profile["toolchains"]["node"]
    if node is None:
        return None
    if not node.get(NODE_SHA_KEYS[arch]):
        raise BuildError("profile_node_pin_needs_" + arch, f"{profile['name']}: toolchains.node has no "
                         f"{NODE_SHA_KEYS[arch]} (node-v{node['version']}-linux-{ARCH_NAMES[arch]['download']}.tar.xz)")
    return {"version": node["version"], "sha256": node[NODE_SHA_KEYS[arch]]}


def package_commit(run=subprocess.run):
    """The commit this package was checked out at (with `-dirty` when the package has changes), or `unknown`."""
    try:
        head = run(["git", "-C", str(HERE), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        status = run(["git", "-C", str(HERE), "status", "--porcelain", "--", str(LINUX.parent)], capture_output=True,
                     text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return head + ("-dirty" if status else "") if re.fullmatch(r"[0-9a-f]{40}", head) else "unknown"


def _add(archive, name, data, mode=0o644):
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime, info.uname, info.gname = len(data), mode, 0, "root", "root"
    archive.addfile(info, io.BytesIO(data))


def payload(profile, build):
    """The user data's payload, a deterministic tar.gz: ami-setup.sh, agent.py, ci-spot-agent.service, build.json and
    the profile's staged inputs under inputs/ (profile.json and bake.sh under inputs/profile/)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=9, format=tarfile.PAX_FORMAT) as archive:
        _add(archive, "ami-setup.sh", (HERE / "ami-setup.sh").read_bytes(), 0o755)
        _add(archive, "agent.py", (HERE / "agent" / "agent.py").read_bytes(), 0o755)
        _add(archive, "ci-spot-agent.service", (HERE / "agent" / "ci-spot-agent.service").read_bytes())
        _add(archive, "build.json", (json.dumps(build, indent=2, sort_keys=True) + "\n").encode())
        for staged, source in image_profile.input_plan(profile):
            _add(archive, "inputs/" + staged, Path(source).read_bytes())
    # gzip writes the time into its header: zero it, so the same inputs give the same bytes.
    raw = bytearray(buffer.getvalue())
    raw[4:8] = b"\0\0\0\0"
    return bytes(raw)


def user_data(blob, nonce):
    """The builder's user data: a shell script that unpacks and checks the payload, runs ami-setup.sh and writes the
    readiness marker on the serial console."""
    encoded = base64.b64encode(blob).decode()
    lines = [encoded[i:i + 76] for i in range(0, len(encoded), 76)]
    digest = hashlib.sha256(blob).hexdigest()
    return "\n".join([
        "#!/bin/bash",
        "# The ci-runners AMI builder (build_ami.py): unpack the payload, run ami-setup.sh, write the marker.",
        "set -uo pipefail",
        f"mark() {{ printf '{MARKER} {nonce} %s\\n' \"$*\" > /dev/console 2> /dev/null || printf '{MARKER} {nonce} %s\\n' \"$*\" > /dev/ttyS0; }}",
        "work=/var/lib/ci-runners-ami",
        "rm -rf \"$work\" && mkdir -p -m 0700 \"$work\" && cd \"$work\" || { mark failed unpack 1; exit 1; }",
        "base64 -d > payload.tgz <<'PAYLOAD'",
        *lines,
        "PAYLOAD",
        f"printf '%s  %s\\n' {digest} payload.tgz | sha256sum --check --strict --quiet || {{ mark failed checksum 1; exit 1; }}",
        "tar -xzf payload.tgz || { mark failed unpack 1; exit 1; }",
        "bash ./ami-setup.sh \"$work\" 2>&1 | tee -a /var/log/ci-runners-ami.log",
        "status=${PIPESTATUS[0]}",
        "if [[ $status == 0 ]]; then",
        "  cd / && rm -rf \"$work\"",
        "  sync",
        "  mark ready",
        "else",
        "  mark failed \"$(cat \"$work/failed-step\" 2> /dev/null || echo unknown)\" \"$status\"",
        "fi",
        "exit \"$status\"",
        "",
    ])


def parse_tags(values):
    tags = {}
    for value in values or ():
        key, sep, item = value.partition("=")
        if not sep or not key or key.startswith("aws:"):
            raise BuildError("tag_invalid", value)
        tags[key] = item
    return tags


def plan(args, nonce=None, commit=None, now=None):
    """What a build does, checked before anything is launched: the profile and its inputs, the pins and the user data
    size. `nonce`, `commit` and `now` (epoch seconds) are injectable for tests."""
    profile = image_profile.load(args.profile)
    arch = args.arch
    if arch not in aws.ARCHES:
        raise BuildError("arch_invalid", arch)
    runner = runner_pin(args.pins, arch)
    node = node_pin(profile, arch)
    instance_type = args.instance_type or BUILDER_TYPES[arch]
    if aws.instance_arch(instance_type) != arch:
        raise BuildError("instance_type_arch_mismatch", f"{instance_type} is "
                         f"{aws.instance_arch(instance_type) or 'of an unknown architecture'}, not {arch}")
    wants_pnpm = profile["toolchains"]["pnpm"]
    for name in ("pnpm_version", "pnpm_sha256"):
        value = getattr(args, name)
        pattern = r"\d+\.\d+\.\d+" if name == "pnpm_version" else r"[a-f0-9]{64}"
        if value is not None and not re.fullmatch(pattern, value):
            raise BuildError(name + "_invalid", value)
    if wants_pnpm and not (args.pnpm_version and args.pnpm_sha256):
        raise BuildError("profile_needs_pnpm_pin", profile["name"])
    if not wants_pnpm and (args.pnpm_version or args.pnpm_sha256):
        raise BuildError("profile_takes_no_pnpm_pin", profile["name"])
    if not re.fullmatch(r"subnet-[0-9a-f]+", args.subnet or ""):
        raise BuildError("subnet_invalid", args.subnet)
    if args.base_ami is not None and not re.fullmatch(r"ami-[0-9a-f]+", args.base_ami):
        raise BuildError("base_ami_invalid", args.base_ami)
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", args.job_user) or not args.runner_dir.startswith("/"):
        raise BuildError("agent_settings_invalid", f"{args.job_user} {args.runner_dir}")
    nonce = nonce or secrets.token_hex(8)
    commit = commit or args.package_commit or package_commit()
    stamp = datetime.datetime.fromtimestamp(time.time() if now is None else now, datetime.timezone.utc)
    name = args.name or f"ci-runners-{profile['name']}-{stamp.strftime('%Y%m%d-%H%M%S')}"
    if not re.fullmatch(r"[A-Za-z0-9()\[\] ./'@_-]{3,128}", name):
        raise BuildError("image_name_invalid", name)
    build = {"schema": 1, "profile": image_profile.summary(profile), "runner": runner,
             "pnpm": {"version": args.pnpm_version, "sha256": args.pnpm_sha256} if wants_pnpm else None,
             "job_user": args.job_user, "runner_dir": args.runner_dir, "agent_path": AGENT_PATH,
             "package_commit": commit, "build": nonce, "image_name": name,
             "architecture": arch, "arch_names": ARCH_NAMES[arch], "node": node}
    blob = payload(profile, build)
    # cloud-init runs gzip-compressed user data; the outer gzip wins back most of base64's third.
    data = gzip.compress(user_data(blob, nonce).encode(), 9, mtime=0)
    size = len(data)
    if size > USER_DATA_LIMIT:
        raise BuildError("user_data_too_large", f"{size} bytes, EC2 takes {USER_DATA_LIMIT}: the profile's inputs "
                         "must fit once compressed")
    volume = args.volume_gib or max(8, profile.get("rootfs_size_gib", 80))
    tags = {**parse_tags(args.tag), "Name": name, TAG_BUILD: nonce, TAG_PROFILE: profile["name"], TAG_COMMIT: commit,
            TAG_RUNNER: runner["version"]}
    temporary_tags = {"Name": f"ci-runners-ami-build-{profile['name']}", TAG_BUILD: nonce, TAG_PROFILE: profile["name"]}
    base = {"image_id": args.base_ami} if args.base_ami else {"ssm_parameter": UBUNTU_PARAMETERS[arch]}
    steps = [
        {"step": "resolve_base_image", **base, "calls": ([] if args.base_ami else ["ssm:GetParameter"]) + ["DescribeImages"],
         "requires": f"available, {arch}"},
        {"step": "launch_builder", "subnet": args.subnet, "instance_type": instance_type, "market": "on-demand",
         "volume_gib": volume, "security_group": f"ci-runners-ami-build-{nonce} (temporary, no inbound rule)",
         "tags": temporary_tags, "calls": ["DescribeSubnets", "CreateSecurityGroup", "RunInstances"]},
        {"step": "bake", "profile": profile["name"], "runner": runner, "pnpm": build["pnpm"], "node": node,
         "toolchains": profile["toolchains"], "prepull_images": profile["prepull_images"],
         "inputs": [staged for staged, _ in image_profile.input_plan(profile)], "user_data_bytes": size,
         "marker": f"{MARKER} {nonce} ready", "timeout_s": args.bake_timeout_s, "poll_s": args.poll_s,
         "calls": ["DescribeInstances", "GetConsoleOutput"]},
        {"step": "image", "name": name, "tags": tags, "timeout_s": args.image_timeout_s,
         "calls": ["StopInstances", "DescribeInstances", "CreateImage", "DescribeImages"]},
        {"step": "cleanup", "keep_on_failure": args.keep_on_failure,
         "calls": ["TerminateInstances", "DescribeInstances", "DeleteSecurityGroup"],
         "on_failure": "also DeregisterImage of an image that never became available"},
    ]
    return {"profile": profile["name"], "architecture": arch, "region": args.region, "build": nonce,
            "package_commit": commit,
            "steps": steps, "user_data": data, "volume_gib": volume, "tags": tags, "temporary_tags": temporary_tags,
            "name": name}


# ------------------------------------------------------------------ build


class Builder:
    """Runs a plan against EC2 (`ec2`: aws.Ec2, `ssm`: aws.Ssm). `clock` and `sleep` are injectable: the tests
    advance a fake clock instead of waiting."""

    def __init__(self, ec2, ssm, clock=time.monotonic, sleep=time.sleep, log=log, poll_s=15.0):
        self.ec2, self.ssm, self.clock, self.sleep, self.log, self.poll_s = ec2, ssm, clock, sleep, log, poll_s
        self.instance_id = self.group_id = self.image_id = self.build = None
        self.image_ready = False
        self.hurry = False  # set by an interrupt during cleanup: no more waiting, one more pass at once
        # The create call in flight, if any (security group, builder, image). When cleanup starts with one set, that
        # resource may exist with no id known and EC2's tag search may not show it yet, so cleanup looks again.
        self.creating = None
        self.orphan_snapshots = set()  # snapshots of images cleanup deregistered (DeregisterImage leaves them)
        self.image_snapshots = set()  # the new image's snapshots, as wait_image last saw them

    def run(self, steps, args):
        """The image id. Cleans up on success and, unless `args.keep_on_failure`, on failure; a failure is raised
        again as BuildError with `cleanup` set to what cleanup did."""
        self.build = steps["build"]
        try:
            image_id = self._build(steps, args)
        except BaseException as error:
            if isinstance(error, BuildError):
                failure = error
            elif isinstance(error, aws.AwsError):
                failure = BuildError("aws_error", str(error))
            elif isinstance(error, KeyboardInterrupt):
                failure = BuildError("interrupted")
            else:
                failure = BuildError("unexpected", f"{type(error).__name__}: {error}")
            if args.keep_on_failure:
                failure.cleanup = {"kept": self.resources()}
                self.log("kept_for_debugging", **failure.cleanup["kept"])
            else:
                failure.cleanup = self.cleanup(args)
            if failure is error:
                raise
            raise failure from error
        self.cleanup_result = self.cleanup(args)
        return image_id

    def resources(self):
        return {key: value for key, value in (("instance_id", self.instance_id), ("security_group_id", self.group_id),
                                              ("image_id", None if self.image_ready else self.image_id)) if value}

    def _build(self, plan_, args):
        base = self.base_image(args)
        launch = plan_["steps"][1]
        [subnet] = self.ec2.describe_subnets([args.subnet])
        self.creating = "security group"
        self.group_id = self.ec2.create_security_group(
            f"ci-runners-ami-build-{plan_['build']}", "ci-runners AMI builder (temporary): no inbound rule",
            subnet["vpc_id"], plan_["temporary_tags"])
        self.creating = None
        self.log("security_group_created", security_group_id=self.group_id, vpc_id=subnet["vpc_id"])
        tag_specs = [{"ResourceType": kind, "Tag": [{"Key": k, "Value": v} for k, v in plan_["temporary_tags"].items()]}
                     for kind in ("instance", "volume")]
        self.creating = "builder"
        self.instance_id = self.ec2.run_instances({
            "ImageId": base["id"], "InstanceType": launch["instance_type"], "SubnetId": args.subnet,
            "SecurityGroupId": [self.group_id],
            "UserData": base64.b64encode(plan_["user_data"]).decode(),
            "InstanceInitiatedShutdownBehavior": "stop",
            "BlockDeviceMapping": [{"DeviceName": base["root_device_name"] or "/dev/sda1",
                                    "Ebs": {"VolumeSize": plan_["volume_gib"], "VolumeType": "gp3",
                                            "DeleteOnTermination": True}}],
            "MetadataOptions": {"HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1},
            "TagSpecification": tag_specs,
            # A retry after a lost reply gets the same instance, not a second one.
            "ClientToken": f"ci-runners-ami-{plan_['build']}"})
        self.creating = None
        self.log("builder_launched", instance_id=self.instance_id, base_image_id=base["id"])
        self.wait_ready(plan_["build"], args)
        self.ec2.stop_instances([self.instance_id])
        self.wait_state(self.instance_id, "stopped", args.stop_timeout_s, "builder_stop_timeout")
        self.log("builder_stopped", instance_id=self.instance_id)
        self.creating = "image"
        self.image_id = self.ec2.create_image(self.instance_id, plan_["name"],
                                              f"ci-runners ec2_spot image, profile {plan_['profile']}", plan_["tags"])
        self.creating = None
        self.log("image_created", image_id=self.image_id, name=plan_["name"])
        self.wait_image(args.image_timeout_s)
        self.image_ready = True
        self.log("image_available", image_id=self.image_id)
        return self.image_id

    def base_image(self, args):
        arch = getattr(args, "arch", aws.X86_64)
        image_id = args.base_ami or self.ssm.get_parameter(UBUNTU_PARAMETERS[arch])
        images = self.ec2.describe_images([image_id])
        if len(images) != 1:
            raise BuildError("base_image_unusable", f"{image_id} not found")
        if images[0]["state"] != "available" or images[0]["architecture"] != arch:
            raise BuildError("base_image_unusable", f"{image_id} is {images[0]['state']} {images[0]['architecture']}, "
                             f"not available {arch}")
        self.log("base_image", image_id=image_id, name=images[0]["name"], source="argument" if args.base_ami else "ssm")
        return images[0]

    def state(self, instance_id=None):
        found = self.ec2.describe_instances({"instance-id": [instance_id or self.instance_id]})
        return found[0]["state"] if found else None  # None: not visible yet (EC2 is eventually consistent)

    def wait_ready(self, nonce, args):
        deadline = self.clock() + args.bake_timeout_s
        pattern = re.compile(rf"{re.escape(MARKER)} {re.escape(nonce)} (ready|failed)\b ?(.*)")
        while True:
            state = self.state()
            if state in DONE_STATES:
                raise BuildError("builder_stopped_early", f"{self.instance_id} is {state} before its bake finished")
            text = ""
            if state == "running":
                try:
                    text = self.ec2.console_output(self.instance_id)
                except aws.AwsError as error:
                    if not error.code.startswith("InvalidInstanceID"):
                        raise
            for line in text.splitlines():
                found = pattern.search(line)
                if found and found[1] == "ready":
                    self.log("bake_ready", instance_id=self.instance_id)
                    return
                if found:
                    tail = [row for row in text.splitlines() if row.strip()][-20:]
                    raise BuildError("bake_failed", f"{found[2].strip() or 'unknown'} (console tail: {' | '.join(tail)})")
            if self.clock() >= deadline:
                raise BuildError("bake_timeout", f"no marker from {self.instance_id} in {args.bake_timeout_s}s")
            self.sleep(args.poll_s)

    def wait_state(self, instance_id, wanted, timeout_s, code):
        deadline = self.clock() + timeout_s
        while True:
            state = self.state(instance_id)
            if state == wanted:
                return
            if self.clock() >= deadline:
                raise BuildError(code, f"{instance_id} is {state}, not {wanted}, after {timeout_s}s")
            self.sleep(self.poll_s)

    def wait_image(self, timeout_s):
        deadline = self.clock() + timeout_s
        while True:
            try:
                images = self.ec2.describe_images([self.image_id])
            except aws.AwsError as error:
                if not error.code.startswith("InvalidAMIID"):
                    raise
                images = []
            state = images[0]["state"] if images else "pending"
            if images:
                self.image_snapshots |= set(images[0]["snapshot_ids"])
            if state == "available":
                return
            if state != "pending":
                raise BuildError("image_failed", f"{self.image_id} is {state}: {images[0].get('state_reason') or ''}")
            if self.clock() >= deadline:
                raise BuildError("image_timeout", f"{self.image_id} still pending after {timeout_s}s")
            self.sleep(self.poll_s)

    def cleanup(self, args):
        """Converge on nothing left: deregister every image of this build but the one it returns, terminate every
        builder and delete every security group. Each pass finds them by their ids and again by the build's tag (a
        resource whose create reply was lost, or one EC2's describe did not show yet, is found on a later pass); a
        describe that fails only adds an error, and the ids already known are still acted on. Passes repeat every
        `poll_s` until nothing is left or `terminate_timeout_s` runs out. When a create call was in flight (its reply
        never came), or once an image was deregistered (its snapshots may not be searchable yet), an empty pass is not
        trusted: CONFIRM_PASSES passes `poll_s` apart must find nothing. An
        interrupt ends the waiting: one more pass runs at once, and a second interrupt ends cleanup. {"done": [...],
        "errors": [...]}; nothing is raised."""
        done, problems = [], {}
        deadline = self.clock() + args.terminate_timeout_s
        extra_passes = 0
        empty_passes = 0
        while True:
            try:
                left = self._cleanup_pass(done, problems)
            except KeyboardInterrupt:
                self.hurry = True
                problems["interrupt"] = "cleanup was interrupted"
                left = ["(a pass that was interrupted)"]
            deregistered = any(item.startswith("deregistered ") for item in done)
            empty_passes_needed = CONFIRM_PASSES if self.creating or deregistered else 1
            empty_passes = empty_passes + 1 if not left else 0
            if empty_passes >= empty_passes_needed:
                break
            if self.hurry:
                extra_passes += 1
                if extra_passes > 1:
                    break
                continue
            if self.clock() >= deadline:
                break
            try:
                self.sleep(self.poll_s)
            except KeyboardInterrupt:
                self.hurry = True
        errors = list(problems.values()) + [f"left behind: {item}" for item in left]
        if not left and empty_passes < empty_passes_needed:
            what = (f"a {self.creating} whose create call got no answer" if self.creating
                    else "a snapshot of a deregistered image")
            errors.append(f"unconfirmed: {what} may still exist (tag {TAG_BUILD}={self.build})")
        self.log("cleanup", done=done, errors=errors)
        return {"done": done, "errors": errors}

    def _cleanup_pass(self, done, problems):
        """One cleanup pass. What is still there afterwards, as readable names (empty: nothing left)."""
        tagged = {f"tag:{TAG_BUILD}": [self.build]} if self.build else None
        left = []

        def attempt(key, action):
            """action()'s answer, or None after recording its AwsError under `key` (dropped once it succeeds)."""
            try:
                answer = action()
            except aws.AwsError as error:
                problems[key] = f"{key}: {error}"
                return None
            problems.pop(key, None)
            return answer

        def note(text):
            if text not in done:
                done.append(text)

        ready = {self.image_id} if self.image_ready else set()
        if not ready:
            self.orphan_snapshots |= self.image_snapshots
        images = {self.image_id} if self.image_id else set()
        if tagged:
            for image in attempt("DescribeImages",
                                 lambda: self.ec2.describe_images(filters=tagged, owners=["self"])) or []:
                images.add(image["id"])
                if image["id"] not in ready:
                    self.orphan_snapshots |= set(image["snapshot_ids"])
        for image_id in sorted(images - ready):
            if f"deregistered {image_id}" in done:
                continue
            if attempt(f"DeregisterImage {image_id}", lambda: self.ec2.deregister_image(image_id) or True):
                note(f"deregistered {image_id}")
            else:
                left.append(image_id)

        instances = {self.instance_id} if self.instance_id else set()
        if tagged:
            instances |= {item["id"] for item in attempt("DescribeInstances", lambda: self.ec2.describe_instances(
                {**tagged, "instance-state-name": ["pending", "running", "stopping", "stopped", "shutting-down"]})) or []}
        if instances:
            found = attempt("DescribeInstances (state)",
                            lambda: self.ec2.describe_instances({"instance-id": sorted(instances)}))
            states = {item["id"]: item["state"] for item in found or []}
            live = sorted(i for i in instances if states.get(i) != "terminated")
            for instance_id in sorted(set(instances) - set(live)):
                note(f"terminated {instance_id}")
            if live:
                attempt("TerminateInstances", lambda: self.ec2.terminate_instances(live))
                left += [f"{instance_id} (termination requested)" for instance_id in live]

        groups = {self.group_id} if self.group_id else set()
        if tagged:
            groups |= {group["id"] for group in attempt(
                "DescribeSecurityGroups", lambda: self.ec2.describe_security_groups(tagged)) or []}
        for group_id in sorted(groups):
            if f"deleted {group_id}" in done:
                continue
            try:
                self.ec2.delete_security_group(group_id)
            except aws.AwsError as error:
                # DependencyViolation: a builder's network interface still uses it; a later pass tries again.
                if error.code != "DependencyViolation":
                    problems[f"DeleteSecurityGroup {group_id}"] = f"DeleteSecurityGroup {group_id}: {error}"
                left.append(group_id)
                continue
            problems.pop(f"DeleteSecurityGroup {group_id}", None)
            note(f"deleted {group_id}")

        # Snapshots: DeregisterImage leaves an image's snapshots behind. CreateImage tagged them with the build, so
        # they are found by that tag and by the deregistered images' block device mappings. The ready image's own are
        # spared; while they are not known, no tagged snapshot is deleted.
        snapshots = set(self.orphan_snapshots)
        if tagged:
            found = {item["id"] for item in attempt(
                "DescribeSnapshots", lambda: self.ec2.describe_snapshots(tagged)) or []}
            if found and ready:
                described = attempt("DescribeImages (the new image)", lambda: self.ec2.describe_images(sorted(ready)))
                # Spare only by a full answer: the ready image itself, with its block device mapping's snapshots.
                if described and {image["id"] for image in described} == ready and all(
                        image["snapshot_ids"] for image in described):
                    found -= {snapshot_id for image in described for snapshot_id in image["snapshot_ids"]}
                else:
                    found = set()
                    left.append("snapshots (which ones the new image uses is not known yet)")
            snapshots |= found
        for snapshot_id in sorted(snapshots):
            if f"deleted {snapshot_id}" in done:
                continue
            try:
                self.ec2.delete_snapshot(snapshot_id)
            except aws.AwsError as error:
                # InvalidSnapshot.InUse: EC2 has not yet freed it from the deregistered image; a later pass tries again.
                if error.code != "InvalidSnapshot.InUse":
                    problems[f"DeleteSnapshot {snapshot_id}"] = f"DeleteSnapshot {snapshot_id}: {error}"
                left.append(snapshot_id)
                continue
            problems.pop(f"DeleteSnapshot {snapshot_id}", None)
            note(f"deleted {snapshot_id}")
        return left


# -------------------------------------------------------------------- CLI


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--profile", required=True, help="the toolchain profile directory, e.g. linux/profiles/minimal")
    p.add_argument("--region", default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
                   help="the AWS region (default: AWS_REGION or AWS_DEFAULT_REGION)")
    p.add_argument("--subnet", required=True, help="the builder's subnet: it needs outbound HTTPS (NAT or public IP)")
    p.add_argument("--arch", choices=aws.ARCHES, default=aws.X86_64, help="the image's architecture: x86_64 or "
                   "arm64 (AWS Graviton) (default %(default)s)")
    p.add_argument("--base-ami", help="the base image, of --arch; default: Canonical's current Ubuntu 24.04 for "
                   "--arch (SSM)")
    p.add_argument("--instance-type", help="the builder's type, a Nitro one of --arch (default: m7i.large for x86_64, "
                   "m7g.large for arm64)")
    p.add_argument("--volume-gib", type=int, help="the image's root volume (default: the profile's rootfs_size_gib, "
                   "else 80, at least 8)")
    p.add_argument("--name", help="the image name (default ci-runners-<profile>-<UTC time>)")
    p.add_argument("--tag", action="append", metavar="KEY=VALUE", help="an extra tag on the image and its snapshots")
    p.add_argument("--pnpm-version", help="the pnpm pin, for a profile with toolchains.pnpm")
    p.add_argument("--pnpm-sha256", help="the sha256 of --arch's pnpm tarball (pnpm-linux-x64.tar.gz, or "
                   "pnpm-linux-arm64.tar.gz for arm64), with --pnpm-version")
    p.add_argument("--job-user", default="runner", help="the agent's job_user (default %(default)s)")
    p.add_argument("--runner-dir", default="/opt/actions-runner", help="the agent's runner_dir (default %(default)s)")
    p.add_argument("--pins", default=str(PINS), help="the pins file whose `runner` row (`runner_arm64` with --arch "
                   "arm64, at the same version) is installed (default: bootstrap.pins.json)")
    p.add_argument("--package-commit", help="the package commit to tag (default: git rev-parse HEAD here)")
    p.add_argument("--bake-timeout-s", type=int, default=3600)
    p.add_argument("--stop-timeout-s", type=int, default=900)
    p.add_argument("--image-timeout-s", type=int, default=3600)
    p.add_argument("--terminate-timeout-s", type=int, default=600)
    p.add_argument("--poll-s", type=float, default=15.0)
    p.add_argument("--endpoint", help="an EC2 endpoint other than https://ec2.<region>.amazonaws.com/")
    p.add_argument("--ssm-endpoint", help="an SSM endpoint other than https://ssm.<region>.amazonaws.com/")
    p.add_argument("--keep-on-failure", action="store_true", help="after a failure, keep the builder, its security "
                   "group and any unfinished image for debugging")
    p.add_argument("--dry-run", action="store_true", help="print the plan and call nothing")
    return p


def credentials(env):
    return aws.EnvCredentials(env) if env.get("AWS_ACCESS_KEY_ID") else aws.ImdsCredentials()


def _interrupt(signum, frame):
    raise KeyboardInterrupt(signal.Signals(signum).name)


def main(argv=None, env=None, clock=time.monotonic, sleep=time.sleep, nonce=None, out=None, err=None):
    env = os.environ if env is None else env
    out, err = out or sys.stdout, err or sys.stderr
    args = parser().parse_args(argv)
    try:
        if not args.region:
            raise BuildError("region_required")
        steps = plan(args, nonce=nonce)
    except (BuildError, image_profile.ProfileError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}), file=err)
        return 2
    if args.dry_run:
        shown = {key: value for key, value in steps.items() if key not in ("user_data", "tags", "temporary_tags")}
        print(json.dumps({"dry_run": True, **shown}, indent=2), file=out)
        return 0
    creds = credentials(env)
    ec2 = aws.Ec2(args.region, creds, endpoint=args.endpoint, sleep=sleep)
    ssm = aws.Ssm(args.region, creds, endpoint=args.ssm_endpoint, sleep=sleep)
    builder = Builder(ec2, ssm, clock=clock, sleep=sleep, poll_s=args.poll_s,
                      log=lambda event, **fields: print(json.dumps({"event": event, **fields}), file=err, flush=True))
    # A CI timeout or `kill` (SIGTERM, SIGHUP) cleans up like Ctrl-C does.
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            previous[name] = signal.signal(getattr(signal, name), _interrupt)
    try:
        image_id = builder.run(steps, args)
    except BuildError as error:
        print(json.dumps({"error": str(error), "code": error.code, "cleanup": getattr(error, "cleanup", None)}), file=err)
        return 1
    finally:
        for name, handler in previous.items():
            signal.signal(getattr(signal, name), handler)
    result = {"image_id": image_id, "architecture": steps["architecture"], "name": steps["name"],
              "profile": steps["profile"], "region": args.region,
              "tags": steps["tags"], "cleanup": builder.cleanup_result}
    print(json.dumps(result, indent=2), file=out)
    return 3 if builder.cleanup_result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
