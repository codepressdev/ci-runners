#!/usr/bin/env python3
"""Measure ordinary-job loopback sockets, `localhost` resolution and the IPv6 interface policy.

Runs as the job user (UID 1001), at image build and again on demand through the
guest agent's `loopback` operation. Prints one JSON object on success.
"""

import http.server
import json
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import threading
from uuid import UUID

SYSCTL_ROOT = Path("/proc/sys/net/ipv6/conf")
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
BODY = b"IPV6_ONLY_LOOPBACK_OK"


def policy(root=SYSCTL_ROOT):
    """IPv6 must be enabled on loopback and nowhere else."""
    disabled = {}
    for interface in root.iterdir():
        disabled[interface.name] = int((interface / "disable_ipv6").read_text().strip())
    if not {"all", "default", "lo"} <= disabled.keys() or any(
        value != (0 if interface == "lo" else 1)
        for interface, value in disabled.items()
    ):
        raise RuntimeError(
            "expected IPv6 enabled only on loopback: ipv6Disable="
            + json.dumps(disabled, sort_keys=True)
        )
    return disabled


def bind_loopbacks(factory=socket.socket):
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        with factory(family, socket.SOCK_STREAM) as listener:
            listener.bind((address, 0))


def localhost_families(resolve=socket.getaddrinfo):
    """`localhost` must resolve to both address families."""
    families = {entry[0] for entry in resolve("localhost", 0, type=socket.SOCK_STREAM)}
    if not {socket.AF_INET, socket.AF_INET6} <= families:
        raise RuntimeError("localhost must resolve to IPv4 and IPv6 loopback")
    return sorted(int(family) for family in families)


class OnlyIPv6(http.server.HTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        # Skip HTTPServer's reverse lookup of the bound address, which can wait on DNS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.socket.getsockname()[1]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, *args):
        pass


def curl_localhost_reaches_ipv6_only_server(run=subprocess.run, server=OnlyIPv6):
    """A server bound only to ::1 answers `curl http://localhost:PORT`."""
    with server(("::1", 0), Handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            result = run(["curl", "--fail", "--silent", "--show-error", "--max-time", "5",
                          "http://localhost:" + str(port) + "/"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False)
        finally:
            httpd.shutdown()
            thread.join()
    if result.returncode != 0 or result.stdout != BODY:
        raise RuntimeError("curl http://localhost did not reach a ::1-only server: exit "
                           + str(result.returncode) + " " + result.stderr.decode("utf-8", "replace")[:200])
    return True


def loopback_capabilities(**seams):
    uid = os.getuid()
    if uid != 1001:
        raise RuntimeError("loopback probe requires ordinary ci UID 1001")
    boot_id = BOOT_ID_PATH.read_text().strip()
    if str(UUID(boot_id)) != boot_id:
        raise RuntimeError("loopback probe requires a canonical guest boot ID")
    disabled = policy(seams.get("root", SYSCTL_ROOT))
    bind_loopbacks(seams.get("factory", socket.socket))
    families = localhost_families(seams.get("resolve", socket.getaddrinfo))
    curl_localhost_reaches_ipv6_only_server(*seams.get("curl", ()))
    return {
        "loopbackIPv4": True,
        "loopbackIPv6": True,
        "localhostFamilies": families,
        "curlLocalhostIPv6Only": True,
        "ipv6Disable": disabled,
        "uid": uid,
        "jobPath": os.environ["PATH"],
        "bootId": boot_id,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(loopback_capabilities(), sort_keys=True))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
