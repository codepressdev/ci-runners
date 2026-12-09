"""The hosts lookup order guest-setup.sh gives the image, executed (function bodies extracted), not re-typed.

`*.localhost` is loopback (RFC 6761). The Ubuntu runners answer it through systemd-resolved; the guest's plain
resolv.conf names public resolvers, so before this the serving image (`hosts: files dns`) failed Terminal's
remote-proxy test with `getaddrinfo ENOTFOUND remote-<machine>-<port>.localhost`.
"""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from image_publication_test import shell_function

GUEST_SETUP = Path(__file__).with_name("guest-setup.sh")
REMOTE_HOST = "remote-550e8400e29b41d4a716446655440000-4173.localhost"
# Ubuntu 24.04's /etc/nsswitch.conf; the hosts line is the serving image's (build 20261023-2, read on the CI server).
STOCK_NSSWITCH = """# /etc/nsswitch.conf
#
# Example configuration of GNU Name Service Switch functionality.
# If you have the `glibc-doc-reference' and `info' packages installed, try:
# `info libc "Name Service Switch"' for information about this file.

passwd:         files systemd
group:          files systemd
shadow:         files systemd
gshadow:        files systemd

hosts:          files dns
networks:       files

protocols:      db files
services:       db files
ethers:         db files
rpc:            db files

netgroup:       nis
"""
WANT_HOSTS = "hosts:          files myhostname dns"
# What libnss-myhostname 255.4-1ubuntu8.18's postinst (dh_installnss, "position last") runs on the file.
PACKAGE_POSTINST_SED = ["-e", r"/^hosts:\s[^#]*$/ s/$/ myhostname/", "-e", r"/^hosts:\s.*#/ s/#/ myhostname #/"]
# A fake getent: answers from FAKE_GETENT_DIR/<database>/<name> (exit 2, "not found", when there is no such file), after
# failing as many times as <name>.fails says; logs every call.
FAKE_GETENT = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_GETENT_LOG"
answer="$FAKE_GETENT_DIR/$1/$2"
if [[ -f "$answer.fails" ]]; then
  left=$(<"$answer.fails")
  if ((left > 0)); then echo $((left - 1)) > "$answer.fails"; exit 2; fi
fi
[[ -f "$answer" ]] || exit 2
cat "$answer"
"""


def ahosts(*addresses, name):
    """`getent ahosts` output: three socket types per address, the name on the first row only."""
    rows = []
    for address in addresses:
        for kind in ("STREAM", "DGRAM ", "RAW   "):
            rows.append("%-15s %s %s" % (address, kind, name if not rows else ""))
    return "\n".join(row.rstrip() for row in rows) + "\n"


def run_function(name, environment):
    function = shell_function(GUEST_SETUP.read_text(), name)
    return subprocess.run(["bash", "-c", f"set -euo pipefail\n{function}\n{name}"], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], **environment})


class OrderHostsLookupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="guest-hosts-order-")
        self.addCleanup(tmp.cleanup)
        self.nsswitch = Path(tmp.name) / "nsswitch.conf"

    def order(self, text):
        self.nsswitch.write_text(text)
        self.nsswitch.chmod(0o644)
        return run_function("order_hosts_lookup", {"CI_SERVER_NSSWITCH": str(self.nsswitch)})

    def test_the_hosts_line_puts_myhostname_before_dns_and_nothing_else_changes(self):
        self.nsswitch.write_text(STOCK_NSSWITCH)
        subprocess.run(["sed", "-E", "-i", *PACKAGE_POSTINST_SED, str(self.nsswitch)], check=True)
        after_package = self.nsswitch.read_text()
        self.assertIn("hosts:          files dns myhostname\n", after_package, "the package alone leaves myhostname after dns")
        desktop = STOCK_NSSWITCH.replace("files dns\n", "files mdns4_minimal [NOTFOUND=return] dns\n")
        for name, before in (("serving image", STOCK_NSSWITCH), ("after the package's postinst", after_package), ("desktop", desktop)):
            with self.subTest(name):
                result = self.order(before)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.nsswitch.read_text(), STOCK_NSSWITCH.replace("hosts:          files dns", WANT_HOSTS))
                self.assertEqual(self.nsswitch.stat().st_mode & 0o777, 0o644)

    def test_a_file_without_exactly_one_hosts_line_is_refused_and_left_alone(self):
        for name, text in (("none", STOCK_NSSWITCH.replace("hosts:          files dns\n", "")),
                           ("commented", STOCK_NSSWITCH.replace("hosts:", "#hosts:")),
                           ("two", STOCK_NSSWITCH + "hosts: files\n")):
            with self.subTest(name):
                result = self.order(text)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("must have exactly one hosts: line", result.stderr)
                self.assertEqual(self.nsswitch.read_text(), text)

    def test_the_line_is_written_after_every_package_and_checked_before_the_image_record(self):
        script = GUEST_SETUP.read_text()
        installs = re.search(r"apt-get install -y --no-install-recommends \\\n((?:  .*\\\n)*  .*\n)", script)[1]
        self.assertIn("libnss-myhostname", installs.split())
        calls = [m.start() for m in re.finditer(r"(?m)^order_hosts_lookup\ncheck_hosts_lookup$", script)]
        self.assertEqual(len(calls), 1, "called once, at top level, the check right after the write")
        for later_installer in ("apt-get install", "installdependencies.sh", 'source "$staged_inputs/profile/bake.sh"'):
            self.assertLess(script.rindex(later_installer), calls[0], later_installer)
        self.assertLess(calls[0], script.index("> /etc/ci-server-image.json"))


class CheckHostsLookupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="guest-hosts-check-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.answers = self.root / "answers"
        for database in ("ahosts", "hosts"):
            (self.answers / database).mkdir(parents=True)
        self.log = self.root / "getent.log"
        self.log.write_text("")
        getent = self.root / "getent"
        getent.write_text(FAKE_GETENT)
        getent.chmod(0o755)
        self.nsswitch = self.root / "nsswitch.conf"
        self.nsswitch.write_text(STOCK_NSSWITCH.replace("hosts:          files dns", WANT_HOSTS))
        self.environment = {"CI_SERVER_GETENT": str(getent), "CI_SERVER_NSSWITCH": str(self.nsswitch), "CI_SERVER_LOOKUP_RETRY_SECONDS": "0",
                            "FAKE_GETENT_DIR": str(self.answers), "FAKE_GETENT_LOG": str(self.log)}

    def answer(self, database, name, text, fails=0):
        (self.answers / database / name).write_text(text)
        if fails:
            (self.answers / database / (name + ".fails")).write_text(str(fails))

    def myhostname(self):
        for name in ("foo.localhost", REMOTE_HOST):
            self.answer("ahosts", name, ahosts("127.0.0.1", "::1", name=name))

    def dns(self, fails=0):
        self.answer("hosts", "github.com", "203.0.113.4    github.com\n", fails=fails)

    def check(self):
        return run_function("check_hosts_lookup", self.environment)

    def test_loopback_for_localhost_names_and_dns_for_github_pass_and_the_build_log_shows_them(self):
        self.myhostname()
        self.dns()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("has 'hosts: files myhostname dns'", result.stdout)
        self.assertIn("hosts lookup: foo.localhost -> 127.0.0.1 ::1", result.stdout)
        self.assertIn(f"hosts lookup: {REMOTE_HOST} -> 127.0.0.1 ::1", result.stdout)
        self.assertIn("hosts lookup: github.com -> 203.0.113.4 (DNS)", result.stdout)
        self.assertEqual(self.log.read_text().splitlines(), ["ahosts foo.localhost", f"ahosts {REMOTE_HOST}", "hosts github.com"])
        # IPv4 only, as `getent ahosts` (AI_ADDRCONFIG) answers in a guest whose IPv6 is on lo alone
        self.answer("ahosts", REMOTE_HOST, ahosts("127.0.0.1", name=REMOTE_HOST))
        self.assertEqual(self.check().returncode, 0)

    def test_the_serving_image_fails_the_build(self):
        # `hosts: files dns`: no hosts file entry and the public resolvers know no such name, so getent answers "not found"
        self.dns()
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("foo.localhost does not resolve; it must be loopback", result.stderr)
        self.answer("ahosts", "foo.localhost", ahosts("127.0.0.1", name="foo.localhost"))
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{REMOTE_HOST} does not resolve", result.stderr)

    def test_a_localhost_name_answered_with_anything_but_loopback_fails(self):
        self.dns()
        for addresses in (("127.0.0.1", "203.0.113.7"), ("::1",), ("127.0.1.1",)):
            with self.subTest(addresses=addresses):
                self.myhostname()
                self.answer("ahosts", REMOTE_HOST, ahosts(*addresses, name=REMOTE_HOST))
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{REMOTE_HOST} answered '{' '.join(sorted(addresses))}'; it must be 127.0.0.1 and nothing but loopback", result.stderr)

    def test_an_ordinary_name_must_come_from_dns(self):
        self.myhostname()
        for text in ("127.0.0.1       github.com\n", "::1             github.com\n", "0.0.0.0         github.com\n"):
            with self.subTest(text=text):
                self.answer("hosts", "github.com", text)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn("it must come from DNS, not loopback", result.stderr)

    def test_a_dns_lookup_that_fails_is_tried_three_times(self):
        self.myhostname()
        self.dns(fails=2)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines().count("hosts github.com"), 3)
        self.assertIn("github.com did not resolve (attempt 2 of 3)", result.stderr)
        self.log.write_text("")
        self.dns(fails=3)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.log.read_text().splitlines().count("hosts github.com"), 3)
        self.assertIn("github.com did not resolve (attempt 3 of 3)", result.stderr)


if __name__ == "__main__":
    unittest.main()
