"""The AMI builder (build_ami.py) against the fake EC2 and SSM endpoint (fake_ec2.py), with the minimal profile.

No AWS and no real waiting: the builder's sleep advances a fake clock and plays the builder instance's serial console.
"""

import base64
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import unittest

from ec2_spot import build_ami, fake_ec2

HERE = Path(__file__).resolve().parent
MINIMAL = HERE.parent / "profiles" / "minimal"
BASE = "ami-0123456789abcdef0"
SUBNET = "subnet-0aaa"
NONCE = "00112233aabbccdd"
COMMIT = "0" * 40
PINS = json.loads((HERE.parent / "bootstrap.pins.json").read_text())


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0
        self.on_sleep = []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds
        for hook in list(self.on_sleep):
            hook()


class BuildAmiCase(unittest.TestCase):
    """The fake EC2 and SSM endpoint with Canonical's x86_64 image, and the builder's CLI against it."""

    def setUp(self):
        self.clock = Clock()
        self.ec2 = fake_ec2.FakeEc2(self.clock)
        self.addCleanup(self.ec2.close)
        self.ec2.parameters[build_ami.UBUNTU_PARAMETER] = BASE
        self.ec2.add_image(BASE)
        self.ec2.subnets[SUBNET] = "vpc-0abc"

    def main(self, *extra, profile=MINIMAL):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--profile", str(profile), "--region", "us-east-1", "--subnet", SUBNET, "--endpoint", self.ec2.url,
                "--ssm-endpoint", self.ec2.url, "--package-commit", COMMIT, "--poll-s", "15", *extra]
        code = build_ami.main(argv, env=fake_ec2.ENV, clock=self.clock, sleep=self.clock.sleep, nonce=NONCE,
                              out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def builder(self):
        [instance_id] = [i for i, item in self.ec2.instances.items() if "user_data" in item]
        return instance_id, self.ec2.instances[instance_id]

    def assert_nothing_left(self):
        """Every builder terminated, no security group, no image but the base one and no snapshot."""
        self.assertLessEqual({item["state"] for item in self.ec2.instances.values()}, {"terminated"})
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual(list(self.ec2.images), [BASE])
        self.assertEqual(self.ec2.snapshots, {})

    def console_after(self, polls, text):
        """Show `text` on the builder's console after `polls` sleeps once a builder exists."""
        count = [0]

        def hook():
            builders = [i for i, item in self.ec2.instances.items() if "user_data" in item]
            if builders:
                count[0] += 1
                if count[0] == polls:
                    self.ec2.console[builders[0]] = text
        self.clock.on_sleep.append(hook)


class BuildAmiTests(BuildAmiCase):
    def test_dry_run_prints_every_step_and_calls_nothing(self):
        code, out, err = self.main("--dry-run")
        self.assertEqual((code, err), (0, ""))
        plan = json.loads(out)
        self.assertTrue(plan["dry_run"])
        self.assertEqual([step["step"] for step in plan["steps"]],
                         ["resolve_base_image", "launch_builder", "bake", "image", "cleanup"])
        base, launch, bake, image, cleanup = plan["steps"]
        self.assertEqual(base["ssm_parameter"], build_ami.UBUNTU_PARAMETER)
        self.assertEqual((launch["subnet"], launch["market"]), (SUBNET, "on-demand"))
        self.assertIn("no inbound rule", launch["security_group"])
        self.assertEqual(bake["runner"], PINS["runner"])
        self.assertEqual(bake["inputs"], ["profile/profile.json", "profile/bake.sh"])
        self.assertEqual(bake["marker"], f"ci-runners-ami {NONCE} ready")
        self.assertLessEqual(bake["user_data_bytes"], build_ami.USER_DATA_LIMIT)
        self.assertEqual(image["tags"]["ci-runners:profile"], "minimal")
        self.assertEqual(image["tags"]["ci-runners:package-commit"], COMMIT)
        self.assertEqual(image["tags"]["ci-runners:runner-version"], PINS["runner"]["version"])
        self.assertEqual(cleanup["calls"], ["TerminateInstances", "DescribeInstances", "DeleteSecurityGroup"])
        self.assertEqual(self.ec2.calls, [])
        # A given base image is used as it is: no SSM.
        _, out, _ = self.main("--dry-run", "--base-ami", BASE)
        self.assertEqual(json.loads(out)["steps"][0], {"step": "resolve_base_image", "image_id": BASE,
                                                       "calls": ["DescribeImages"], "requires": "available, x86_64"})

    def test_a_build_launches_waits_stops_images_and_terminates_in_order(self):
        self.console_after(2, f"cloud-init: ...\nami-setup: done\nci-runners-ami {NONCE} ready\n")
        code, out, err = self.main("--tag", "team=build")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        image_id = result["image_id"]
        self.assertRegex(image_id, r"^ami-")
        self.assertEqual(result["cleanup"]["errors"], [])

        actions = self.ec2.actions()
        order = ["ssm:GetParameter", "DescribeImages", "DescribeSubnets", "CreateSecurityGroup", "RunInstances",
                 "GetConsoleOutput", "StopInstances", "CreateImage", "TerminateInstances", "DeleteSecurityGroup"]
        firsts = [actions.index(action) for action in order]
        self.assertEqual(firsts, sorted(firsts), actions)
        # The image is waited on (DescribeImages after CreateImage) before the builder is terminated.
        self.assertIn("DescribeImages", actions[actions.index("CreateImage"):actions.index("TerminateInstances")])
        instance_id, instance = self.builder()
        self.assertEqual(instance["state"], "terminated")
        self.assertEqual(self.ec2.security_groups, {})

        image = self.ec2.images[image_id]
        self.assertEqual((image["state"], image["instance_id"]), ("available", instance_id))
        # The new image's own snapshot is kept: cleanup does not even try to delete it.
        self.assertEqual({snapshot["image_id"] for snapshot in self.ec2.snapshots.values()}, {image_id})
        self.assertEqual(self.ec2.actions("DeleteSnapshot"), [])
        for tags in (image["tags"], image["snapshot_tags"]):
            self.assertEqual(tags["ci-runners:profile"], "minimal")
            self.assertEqual(tags["ci-runners:package-commit"], COMMIT)
            self.assertEqual(tags["ci-runners:runner-version"], PINS["runner"]["version"])
            self.assertEqual(tags["team"], "build")

        [run] = self.ec2.params("RunInstances")
        self.assertEqual((run["ImageId"], run["SubnetId"], run["MinCount"], run["MaxCount"]), (BASE, SUBNET, "1", "1"))
        self.assertEqual(run["SecurityGroupId.1"], instance["security_groups"][0])
        self.assertEqual(run["MetadataOptions.HttpTokens"], "required")
        self.assertEqual(run["BlockDeviceMapping.1.DeviceName"], "/dev/sda1")
        self.assertEqual(run["BlockDeviceMapping.1.Ebs.VolumeSize"], "8")
        [group] = self.ec2.params("CreateSecurityGroup")
        self.assertEqual(group["VpcId"], "vpc-0abc")
        self.assertEqual(self.ec2.params("CreateImage")[0]["InstanceId"], instance_id)

    def test_the_user_data_carries_the_agent_the_runner_pin_and_the_profile(self):
        code, _, err = self.main("--dry-run")
        self.assertEqual(code, 0, err)
        args = build_ami.parser().parse_args(["--profile", str(MINIMAL), "--region", "us-east-1", "--subnet", SUBNET,
                                              "--package-commit", COMMIT])
        plan = build_ami.plan(args, nonce=NONCE)
        script = gzip.decompress(plan["user_data"]).decode()
        self.assertTrue(script.startswith("#!/bin/bash\n"))
        encoded = re.search(r"<<'PAYLOAD'\n(.*?)\nPAYLOAD\n", script, re.S)[1]
        blob = base64.b64decode(encoded.replace("\n", ""))
        self.assertIn(hashlib.sha256(blob).hexdigest(), script)
        with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
            files = {member.name: archive.extractfile(member).read() for member in archive.getmembers()}
        self.assertEqual(files["agent.py"], (HERE / "agent" / "agent.py").read_bytes())
        self.assertEqual(files["ci-spot-agent.service"], (HERE / "agent" / "ci-spot-agent.service").read_bytes())
        self.assertEqual(files["ami-setup.sh"], (HERE / "ami-setup.sh").read_bytes())
        self.assertEqual(files["inputs/profile/bake.sh"], (MINIMAL / "bake.sh").read_bytes())
        build = json.loads(files["build.json"])
        self.assertEqual(build["runner"], PINS["runner"])
        self.assertEqual((build["job_user"], build["runner_dir"], build["pnpm"]), ("runner", "/opt/actions-runner", None))
        self.assertIn(build_ami.AGENT_PATH, (HERE / "agent" / "ci-spot-agent.service").read_text())
        # The same inputs give the same bytes.
        self.assertEqual(build_ami.plan(args, nonce=NONCE, now=0)["user_data"],
                         build_ami.plan(args, nonce=NONCE, now=0)["user_data"])
        if shutil.which("bash"):
            for text in (script, (HERE / "ami-setup.sh").read_text()):
                self.assertEqual(subprocess.run(["bash", "-n"], input=text, text=True).returncode, 0)

    def test_a_bake_failure_terminates_the_builder_deletes_the_group_and_names_the_failure(self):
        self.console_after(1, f"ami-setup: node 26.12.1 is not the system Node\nci-runners-ami {NONCE} failed bake 1\n")
        # The builder's network interface outlives "terminated" for one try.
        self.ec2.fail_actions["DeleteSecurityGroup"] = [(400, "DependencyViolation")]
        code, out, err = self.main()
        self.assertEqual((code, out), (1, ""))
        error = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(error["code"], "bake_failed")
        self.assertIn("bake_failed: bake 1", error["error"])
        self.assertIn("is not the system Node", error["error"])
        self.assertEqual(error["cleanup"]["errors"], [])
        instance_id, instance = self.builder()
        self.assertEqual(instance["state"], "terminated")
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual(self.ec2.actions("DeleteSecurityGroup"), ["DeleteSecurityGroup"] * 2)
        self.assertEqual(self.ec2.actions("CreateImage"), [])
        self.assertEqual(self.ec2.actions("StopInstances"), [])

    def test_keep_on_failure_keeps_the_builder_and_its_group(self):
        self.console_after(1, f"ci-runners-ami {NONCE} failed runner 22\n")
        code, _, err = self.main("--keep-on-failure")
        self.assertEqual(code, 1)
        error = json.loads(err.strip().splitlines()[-1])
        instance_id, instance = self.builder()
        self.assertEqual(error["cleanup"]["kept"]["instance_id"], instance_id)
        self.assertEqual(instance["state"], "running")
        self.assertEqual(list(self.ec2.security_groups), [error["cleanup"]["kept"]["security_group_id"]])
        self.assertEqual(self.ec2.actions("TerminateInstances") + self.ec2.actions("DeleteSecurityGroup"), [])

    def test_a_bake_that_never_finishes_times_out_and_cleans_up(self):
        code, _, err = self.main("--bake-timeout-s", "60")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])["code"], "bake_timeout")
        self.assertEqual(self.builder()[1]["state"], "terminated")
        self.assertEqual(self.ec2.security_groups, {})

    def test_an_image_that_fails_is_deregistered_and_the_builder_terminated(self):
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.image_outcome = "failed"
        code, _, err = self.main()
        self.assertEqual(code, 1)
        error = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(error["code"], "image_failed")
        self.assertEqual(self.ec2.actions("DeregisterImage"), ["DeregisterImage"])
        self.assertEqual(error["cleanup"]["errors"], [])
        self.assert_nothing_left()

    def test_a_deregistered_images_snapshot_is_deleted_once_ec2_frees_it(self):
        # DeregisterImage leaves the snapshot, and EC2 keeps answering InvalidSnapshot.InUse for a while.
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.image_outcome = "pending"
        self.ec2.snapshot_in_use = 4
        code, _, err = self.main("--image-timeout-s", "60")
        self.assertEqual(code, 1)
        error = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(error["code"], "image_timeout")
        self.assertEqual(error["cleanup"]["errors"], [])
        self.assertEqual(len(self.ec2.actions("DeleteSnapshot")), 5)
        self.assert_nothing_left()

    def test_no_snapshot_is_deleted_while_the_new_images_own_are_not_known(self):
        # The new image is available, and cleanup's sweep finds its tagged snapshot, but the lookup that says which
        # snapshots the image uses fails, or answers without them. Cleanup must not delete any snapshot then.
        def lookup_fails():
            self.ec2.fail_actions["DescribeImages"] = [(400, "UnauthorizedOperation")] * 100

        def lookup_shows_no_snapshot():
            for image in self.ec2.images.values():
                image.pop("snapshot_id", None)

        for name, inject in (("fails", lookup_fails), ("shows no snapshot", lookup_shows_no_snapshot)):
            with self.subTest(name):
                if name != "fails":
                    self.setUp()
                sweep = self.ec2.DescribeSnapshots

                def first_sweep(params, sweep=sweep, inject=inject, seen=[]):
                    if not seen:
                        seen.append(True)
                        inject()
                    return sweep(params)
                self.ec2.DescribeSnapshots = first_sweep
                self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
                code, out, err = self.main()
                self.assertEqual(code, 3, err)  # built, but cleanup names the snapshots it could not decide on
                result = json.loads(out)
                self.assertEqual(self.ec2.actions("DeleteSnapshot"), [])
                self.assertEqual({snapshot["image_id"] for snapshot in self.ec2.snapshots.values()},
                                 {result["image_id"]})
                errors = result["cleanup"]["errors"]
                self.assertIn("left behind: snapshots (which ones the new image uses is not known yet)", errors)

    def test_an_unfinished_images_snapshot_is_known_without_any_search(self):
        # No tag search answers during the whole cleanup: the snapshot is known from the image's own describe.
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.image_outcome = "pending"
        self.ec2.hide_tagged = 1000
        code, _, err = self.main("--image-timeout-s", "60")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])["cleanup"]["errors"], [])
        self.assert_nothing_left()

    def test_a_snapshot_the_search_does_not_show_yet_is_found_on_a_later_pass(self):
        # Every tag search of the first two cleanup passes lags (four per pass): after the deregister, the passes go
        # empty before the snapshot is searchable, and only the confirming passes find it.
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.image_outcome = "failed"
        self.ec2.hide_tagged = 8
        code, _, err = self.main()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])["cleanup"]["errors"], [])
        self.assert_nothing_left()

    def test_another_builds_marker_is_not_this_builds(self):
        self.console_after(1, "ci-runners-ami ffffffffffffffff ready\n")
        code, _, err = self.main("--bake-timeout-s", "60")
        self.assertEqual((code, json.loads(err.strip().splitlines()[-1])["code"]), (1, "bake_timeout"))
        self.assertEqual(self.ec2.actions("StopInstances") + self.ec2.actions("CreateImage"), [])
        self.assert_nothing_left()

    def test_a_lost_launch_reply_is_retried_into_the_same_builder(self):
        self.console_after(2, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.drop_reply["RunInstances"] = 1
        code, out, err = self.main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.ec2.actions("RunInstances"), ["RunInstances"] * 2)
        self.assertEqual(len(self.ec2.instances), 1)  # the ClientToken: one builder, not two
        self.assertEqual(json.loads(out)["cleanup"]["errors"], [])
        self.assertEqual(self.builder()[1]["state"], "terminated")
        self.assertEqual(self.ec2.security_groups, {})

    def test_a_resource_whose_create_reply_was_lost_is_still_cleaned_up(self):
        # The retry of each create meets a duplicate name and fails; the first resource is found by the build tag.
        for action in ("CreateSecurityGroup", "CreateImage"):
            with self.subTest(action=action):
                self.setUp()
                self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
                self.ec2.drop_reply[action] = 1
                code, _, err = self.main()
                self.assertEqual(code, 1, err)
                error = json.loads(err.strip().splitlines()[-1])
                self.assertIn("Duplicate", error["error"])
                self.assertEqual(error["cleanup"]["errors"], [])
                self.assert_nothing_left()

    def test_an_interrupt_during_cleanup_still_deletes_the_group_and_prints_the_image(self):
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.fail_actions["DeleteSecurityGroup"] = [(400, "DependencyViolation")]

        def interrupt_in_cleanup():
            if self.ec2.actions("TerminateInstances"):
                raise KeyboardInterrupt
        self.clock.on_sleep.append(interrupt_in_cleanup)
        code, out, err = self.main()
        self.assertEqual(code, 0, err)
        self.assertRegex(json.loads(out)["image_id"], r"^ami-")
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual(self.builder()[1]["state"], "terminated")

    def test_a_failed_tag_sweep_still_cleans_up_what_is_known(self):
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.fail_actions["DescribeSecurityGroups"] = [(400, "UnauthorizedOperation")] * 20  # never allowed
        code, out, err = self.main()
        self.assertEqual(code, 3, err)  # built, but cleanup reports the sweep it could not run
        result = json.loads(out)
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual([e.split(":")[0] for e in result["cleanup"]["errors"]], ["DescribeSecurityGroups"])
        self.assertEqual(self.builder()[1]["state"], "terminated")

    def test_a_builder_the_sweep_does_not_see_yet_is_found_on_a_later_pass(self):
        # Every RunInstances reply is lost, so the builder's id is never known; EC2's tag search lags two reads.
        self.ec2.drop_reply["RunInstances"] = 5
        self.ec2.hide_tagged = 2
        code, _, err = self.main()
        self.assertEqual(code, 1)
        error = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(error["code"], "aws_error")
        self.assertEqual(error["cleanup"]["errors"], [])
        self.assertEqual(len(self.ec2.instances), 1)  # the ClientToken: five tries, one builder
        self.assert_nothing_left()

    def test_an_interrupt_while_the_builder_shuts_down_still_runs_every_step(self):
        self.ec2.slow_terminate = 1
        self.console_after(1, f"ci-runners-ami {NONCE} failed bake 1\n")
        interrupted = []

        def interrupt_in_cleanup():
            if self.ec2.actions("TerminateInstances") and not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt
        self.clock.on_sleep.append(interrupt_in_cleanup)
        code, _, err = self.main()
        self.assertEqual(code, 1)
        error = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(error["code"], "bake_failed")
        # The interrupt ended the waiting; one more pass at once still deleted the group once the builder was gone.
        self.assertEqual(interrupted, [True])
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual(self.builder()[1]["state"], "terminated")
        self.assertEqual(error["cleanup"]["errors"], [])

    def test_an_interrupt_inside_a_cleanup_call_gets_one_more_pass(self):
        self.console_after(1, f"ci-runners-ami {NONCE} ready\n")
        self.ec2.fail_actions["DeleteSecurityGroup"] = [(503, "Unavailable")]  # the client sleeps, then retries
        interrupted = []

        def interrupt_in_retry():
            if self.ec2.actions("DeleteSecurityGroup") and not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt
        self.clock.on_sleep.append(interrupt_in_retry)
        code, out, err = self.main()
        self.assertEqual(code, 3, err)
        self.assertEqual(json.loads(out)["cleanup"]["errors"], ["cleanup was interrupted"])
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual(self.builder()[1]["state"], "terminated")

    def test_an_interrupt_while_a_builder_is_slow_to_go_names_what_is_left(self):
        # Real termination takes many polls: the one immediate pass after an interrupt cannot delete the group yet.
        self.ec2.slow_terminate = 10
        self.console_after(1, f"ci-runners-ami {NONCE} failed bake 1\n")
        interrupted = []

        def interrupt_in_cleanup():
            if self.ec2.actions("TerminateInstances") and not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt
        self.clock.on_sleep.append(interrupt_in_cleanup)
        code, _, err = self.main()
        self.assertEqual(code, 1)
        errors = json.loads(err.strip().splitlines()[-1])["cleanup"]["errors"]
        instance_id, _ = self.builder()
        [group_id] = self.ec2.security_groups
        self.assertEqual(sorted(errors), [f"left behind: {instance_id} (termination requested)",
                                          f"left behind: {group_id}"])

    def test_a_group_whose_create_got_no_answer_is_looked_for_again(self):
        # The create's reply is lost, its retry meets a duplicate name, and EC2's tag search shows nothing for the
        # whole first cleanup pass (its image, instance and group searches).
        self.ec2.drop_reply["CreateSecurityGroup"] = 1
        self.ec2.hide_tagged = 3
        code, _, err = self.main()
        self.assertEqual(code, 1)
        error = json.loads(err.strip().splitlines()[-1])
        self.assertIn("InvalidGroup.Duplicate", error["error"])
        self.assertEqual(error["cleanup"]["errors"], [])
        self.assert_nothing_left()

    def test_sigterm_while_baking_cleans_up_like_an_interrupt(self):
        self.clock.on_sleep.append(lambda: signal.raise_signal(signal.SIGTERM))

        def sentinel(signum, frame):  # the handler that was there before; main must put it back
            raise AssertionError("main's own handler should have caught SIGTERM")
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, sentinel))
        code, _, err = self.main()
        self.assertEqual((code, json.loads(err.strip().splitlines()[-1])["code"]), (1, "interrupted"))
        self.assert_nothing_left()
        self.assertIs(signal.getsignal(signal.SIGTERM), sentinel)

    def test_refusals_before_anything_is_launched(self):
        self.ec2.add_image("ami-0aaaa0000000000ff", architecture="arm64")
        code, _, err = self.main("--base-ami", "ami-0aaaa0000000000ff")
        self.assertEqual(code, 1)
        self.assertIn("base_image_unusable", err)
        self.assertEqual(self.ec2.actions("RunInstances") + self.ec2.actions("CreateSecurityGroup"), [])
        self.assertEqual(self.ec2.actions("ssm:GetParameter"), [])

        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "big"
            shutil.copytree(MINIMAL, profile)
            row = json.loads((profile / "profile.json").read_text())
            # 22 KB that does not compress.
            (profile / "lock.bin").write_bytes(b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(700)))
            row["inputs"] = ["lock.bin"]
            (profile / "profile.json").write_text(json.dumps(row))
            code, _, err = self.main("--dry-run", profile=profile)
            self.assertEqual(code, 2)
            self.assertIn("user_data_too_large", err)

            row["inputs"], row["toolchains"]["pnpm"] = [], True
            (profile / "profile.json").write_text(json.dumps(row))
            code, _, err = self.main("--dry-run", profile=profile)
            self.assertEqual((code, json.loads(err)["error"]), (2, "profile_needs_pnpm_pin: minimal"))
        code, _, err = self.main("--dry-run", "--pnpm-version", "10.0.0", "--pnpm-sha256", "a" * 64)
        self.assertEqual((code, json.loads(err)["error"]), (2, "profile_takes_no_pnpm_pin: minimal"))
        self.assertEqual(self.ec2.actions("RunInstances"), [])



ARM_BASE = "ami-0bbbb00000000a4a4"
ARM_PARAMETER = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
MINIMAL_NODE = json.loads((MINIMAL / "profile.json").read_text())["toolchains"]["node"]


class Arm64Tests(BuildAmiCase):
    """--arch arm64: an AWS Graviton image from Canonical's arm64 image, with the arm64 runner, Node and pnpm pins."""

    def setUp(self):
        super().setUp()
        self.ec2.parameters[ARM_PARAMETER] = ARM_BASE
        self.ec2.add_image(ARM_BASE, name="ubuntu-noble-24.04-arm64-server", architecture="arm64")

    def assert_nothing_left(self):
        self.assertLessEqual({item["state"] for item in self.ec2.instances.values()}, {"terminated"})
        self.assertEqual(self.ec2.security_groups, {})
        self.assertEqual(sorted(self.ec2.images), sorted([BASE, ARM_BASE]))
        self.assertEqual(self.ec2.snapshots, {})

    def build_json(self, *extra):
        args = build_ami.parser().parse_args(["--profile", str(MINIMAL), "--region", "us-east-1", "--subnet", SUBNET,
                                              "--package-commit", COMMIT, *extra])
        script = gzip.decompress(build_ami.plan(args, nonce=NONCE, now=0)["user_data"]).decode()
        blob = base64.b64decode(re.search(r"<<'PAYLOAD'\n(.*?)\nPAYLOAD\n", script, re.S)[1].replace("\n", ""))
        with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
            return json.loads(archive.extractfile("build.json").read())

    def pins_file(self, directory, **rows):
        path = Path(directory) / "runner.pins.json"
        path.write_text(json.dumps({"schema": 1, **rows}))
        return str(path)

    def test_an_arm64_dry_run_plans_from_canonicals_arm64_image_with_the_arm64_pins(self):
        code, out, err = self.main("--dry-run", "--arch", "arm64")
        self.assertEqual((code, err), (0, ""))
        plan = json.loads(out)
        self.assertEqual(plan["architecture"], "arm64")
        base, launch, bake, _, _ = plan["steps"]
        self.assertEqual(base, {"step": "resolve_base_image", "ssm_parameter": ARM_PARAMETER,
                                "calls": ["ssm:GetParameter", "DescribeImages"], "requires": "available, arm64"})
        self.assertEqual(launch["instance_type"], "m7g.large")
        arm_runner = {"version": PINS["runner_arm64"]["version"], "sha256": PINS["runner_arm64"]["sha256"]}
        self.assertEqual(arm_runner, {"version": "2.338.2", "sha256":
                                      "670adb2f268fe21dcbb58b3db0e0aa9d5b3bddfe2c651481336e561ff86de945"})
        self.assertEqual(bake["runner"], arm_runner)
        self.assertEqual(bake["node"], {"version": MINIMAL_NODE["version"], "sha256": MINIMAL_NODE["sha256_arm64"]})
        build = self.build_json("--arch", "arm64")
        self.assertEqual((build["architecture"], build["runner"], build["node"]), ("arm64", arm_runner, bake["node"]))
        self.assertEqual(build["arch_names"], {"uname": "aarch64", "deb": "arm64", "download": "arm64"})
        self.assertEqual(self.ec2.calls, [])

    def test_x86_64_given_or_not_plans_what_it_planned_before(self):
        _, default, _ = self.main("--dry-run")
        _, given, _ = self.main("--dry-run", "--arch", "x86_64")
        self.assertEqual(default, given)
        plan = json.loads(default)
        base, launch, bake, _, _ = plan["steps"]
        self.assertEqual((plan["architecture"], base["ssm_parameter"], base["requires"], launch["instance_type"]),
                         ("x86_64", build_ami.UBUNTU_PARAMETER, "available, x86_64", "m7i.large"))
        self.assertEqual(bake["runner"], PINS["runner"])
        self.assertEqual(bake["node"], {"version": MINIMAL_NODE["version"], "sha256": MINIMAL_NODE["sha256"]})
        self.assertEqual(self.build_json()["arch_names"], {"uname": "x86_64", "deb": "amd64", "download": "x64"})

    def test_an_arm64_build_launches_a_graviton_builder_from_the_arm64_image_and_records_its_architecture(self):
        self.console_after(2, f"ami-setup: done\nci-runners-ami {NONCE} ready\n")
        code, out, err = self.main("--arch", "arm64")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["architecture"], "arm64")
        self.assertEqual(self.ec2.params("ssm:GetParameter")[0]["Name"], ARM_PARAMETER)
        [run] = self.ec2.params("RunInstances")
        self.assertEqual((run["ImageId"], run["InstanceType"]), (ARM_BASE, "m7g.large"))
        self.assertEqual(self.ec2.images[result["image_id"]]["architecture"], "arm64")
        self.assertEqual(result["cleanup"]["errors"], [])

    def test_a_base_image_of_the_other_arch_is_refused_either_way(self):
        for arch, other in (("x86_64", ARM_BASE), ("arm64", BASE)):
            with self.subTest(arch):
                code, _, err = self.main("--arch", arch, "--base-ami", other)
                self.assertEqual(code, 1)
                self.assertIn("base_image_unusable", err)
                self.assertIn(f"not available {arch}", err)
        # An SSM parameter that names the other arch's image is refused too.
        self.ec2.parameters[ARM_PARAMETER] = BASE
        code, _, err = self.main("--arch", "arm64")
        self.assertEqual(code, 1)
        self.assertIn("base_image_unusable", err)
        self.assertEqual(self.ec2.actions("RunInstances") + self.ec2.actions("CreateSecurityGroup"), [])
        self.assert_nothing_left()

    def test_an_arm64_plan_without_an_arm64_pin_or_with_an_x86_builder_is_refused(self):
        code, _, err = self.main("--dry-run", "--arch", "arm64", "--instance-type", "m7i.large")
        self.assertEqual((code, json.loads(err)["error"]), (2, "instance_type_arch_mismatch: m7i.large is x86_64, not arm64"))
        code, _, err = self.main("--dry-run", "--instance-type", "c7g.large")
        self.assertEqual(code, 2)
        self.assertIn("instance_type_arch_mismatch", err)
        with tempfile.TemporaryDirectory() as directory:
            # A profile whose Node pin has no arm64 checksum: no unchecked download, the plan is refused.
            profile = Path(directory) / "x86-node"
            shutil.copytree(MINIMAL, profile)
            row = json.loads((profile / "profile.json").read_text())
            del row["toolchains"]["node"]["sha256_arm64"]
            (profile / "profile.json").write_text(json.dumps(row))
            code, _, err = self.main("--dry-run", "--arch", "arm64", profile=profile)
            self.assertEqual(code, 2)
            self.assertTrue(json.loads(err)["error"].startswith("profile_node_pin_needs_arm64: minimal"), err)
            self.assertEqual(self.main("--dry-run", profile=profile)[0], 0)  # x86_64 needs only sha256
            # A pins file with no arm64 runner row, or one at another version than the runner row.
            x86_only = self.pins_file(directory, runner=PINS["runner"])
            code, _, err = self.main("--dry-run", "--arch", "arm64", "--pins", x86_only)
            self.assertEqual(code, 2)
            self.assertIn("runner_pin_invalid", err)
            self.assertEqual(self.main("--dry-run", "--pins", x86_only)[0], 0)
            skewed = self.pins_file(directory, runner={**PINS["runner"], "version": "2.339.0"},
                                    runner_arm64=PINS["runner_arm64"])
            code, _, err = self.main("--dry-run", "--arch", "arm64", "--pins", skewed)
            self.assertEqual(code, 2)
            self.assertIn("runner_arm64 is 2.338.2, runner is 2.339.0", err)
        self.assertEqual(self.ec2.calls, [])

    def test_a_pins_override_with_an_arm64_row_is_used_for_arm64(self):
        # A deployment's own pins file (andytown keeps runner.pins.json at another runner version) carrying both rows.
        x64, arm = "1" * 64, "2" * 64
        with tempfile.TemporaryDirectory() as directory:
            pins = self.pins_file(directory, runner={"version": "2.339.0", "sha256": x64},
                                  runner_arm64={"version": "2.339.0", "sha256": arm})
            for arch, sha in (("arm64", arm), ("x86_64", x64)):
                with self.subTest(arch):
                    code, out, err = self.main("--dry-run", "--arch", arch, "--pins", pins)
                    self.assertEqual(code, 0, err)
                    plan = json.loads(out)
                    self.assertEqual(plan["steps"][2]["runner"], {"version": "2.339.0", "sha256": sha})
                    self.assertEqual(plan["steps"][3]["tags"]["ci-runners:runner-version"], "2.339.0")
                    self.assertEqual(self.build_json("--arch", arch, "--pins", pins)["runner"],
                                     {"version": "2.339.0", "sha256": sha})

    def test_ami_setup_names_no_architecture_and_takes_every_download_from_build_json(self):
        text = (HERE / "ami-setup.sh").read_text()
        for literal in ("amd64", "x64", "x86_64", "x86-64", "aarch64", "arm64"):
            with self.subTest(literal):
                self.assertNotRegex(text, rf"(?i)(?<![a-z0-9_]){literal}(?![a-z0-9_])")
        self.assertIn("dpkg --print-architecture", text)
        # Every pinned download (Node, pnpm, the runner) is by the arch's download name; Docker's apt source and the
        # prepulled images by Debian's.
        urls = re.findall(r"download \"(https://[^\"]+)\"", text)
        self.assertEqual(len(urls), 3, urls)
        for url in urls:
            self.assertIn("-$download_arch", url)
        self.assertIn("Architectures: $deb_arch", text)
        self.assertIn('--platform "linux/$deb_arch"', text)


if __name__ == "__main__":
    unittest.main()
