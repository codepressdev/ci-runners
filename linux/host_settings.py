#!/usr/bin/env python3
"""A host's sizes, from config.json's `host` section: the same code serves a 16 GiB machine and a large server.

Stdlib only. Every key is optional, and a config without the section behaves as the large server this runtime was
written for (80 GiB disks, full copies, the host's public /32 required, the large-host checks on). A small machine
sets the section, as bootstrap.config.json does:

- `rootfs_size_gib`: whole GiB (1 to 80) of each guest's root disk, the file the image builder sizes and the root
  helper copies per VM. Default: the profile's own `rootfs_size_gib` (profiles/minimal: 8), else 80.
- `image_copy`: how install-fcd.sh copies the golden rootfs and the class snapshots onto fcd's volume.
  `"full"` (the default) writes every byte (`cp --sparse=never`), which leaves a few large extents and keeps per-VM
  reflink clones fast on a busy host, at the cost of the whole size on disk. `"sparse"` copies with
  `cp --reflink=auto --sparse=always`: an 8 GiB disk holding 2 GiB writes about 2 GiB.
- `class_shapes`: `{class: [vCPUs, GiB]}`, the shape a class boots with (fcd's FCD_CLASS_SHAPES, and the shape its
  snapshot is built at). A class not named keeps fcd's default (fcd.CLASSES). Bounds as fcd's: 1 to 16 vCPUs, 2 to 64
  GiB. For example `{"small": [1, 2]}` on a 16 GiB machine.
- `mem_reserve_gib`: the memory admission keeps free on the host: the scheduler's `mem_reserve_gib`, the dynamic
  admission's `reserve_gib` and fcd's scratch floor (FCD_SCRATCH_FLOOR_GIB). Default 48. A value set in the
  `scheduler` section (or by SCHED_MEM_RESERVE_GIB) still wins for the scheduler.
- `require_global_host_cidr`: true (the default) makes host-policy.json list the host's public /32 (a global IPv4
  address), as a server with a public address of its own should. False accepts a policy that lists only private
  addresses: a host behind NAT, in a private VPC or on Tailscale has no global address on any interface.
- `large_host_checks`: true (the default) makes the root helper (firecracker_host.py) refuse a host smaller than the
  server it was written for (122 CPUs, 250 GiB of memory, 1180 GiB of disk). False turns each of those into a warning
  in its answer, and the helper reserves only what one VM needs.
- `builder_memory_gib`: whole GiB (1 to 64) of memory for each VM the root helper boots, the image builder's among
  them. Default 8. The helper caps the VM's cgroup at this plus 2 GiB and lets none of it swap, so on a small machine
  it must fit beside `mem_reserve_gib`: bootstrap.py refuses a host whose memory is smaller than the two together
  (host_memory_too_small) rather than letting the build crawl.
- `mode`: `"pool"` or `"controller"`, whether this host runs the fcd pool at all. ci_runtime_config.host_mode checks
  and resolves it; nothing here reads it. A controller-only host ignores every other key of this section.

The last three travel to the root helper and fcd in host-policy.json, which bootstrap.py writes (host_policy below) and
the image builder installs with its assets: neither reads config.json.

Every error is a HostSettingsError whose `code` names it.

CLI (install-fcd.sh reads these): `python3 host_settings.py get FIELD... --config PATH` prints one line per field:
image_copy, fcd_class_shapes (FCD_CLASS_SHAPES form, empty when none), mem_reserve_gib, rootfs_size_gib.
"""

import argparse
import ipaddress
import json
from pathlib import Path
import sys

MAX_ROOTFS_GIB = 80  # the largest disk the root helper accepts, and the size every image had before this setting
DEFAULT_BUILDER_MEMORY_GIB = 8  # the root helper's VM memory before this setting (firecracker.py vm_config)
BUILDER_MEMORY_GIB = (1, 64)
DEFAULT_MEM_RESERVE_GIB = 48.0
COPY_MODES = ("sparse", "full")
# The classes a shape may be set for and its bounds: fcd.CLASSES, fcd.SHAPE_VCPUS and fcd.SHAPE_GIB.
SHAPE_CLASSES = ("small", "medium", "large", "medium-lite", "fast", "medium-4c")
SHAPE_VCPUS = (1, 16)
SHAPE_GIB = (2, 64)
# `mode` (pool or controller) is ci_runtime_config.host_mode's to check; these settings do not read it.
KEYS = {"mode", "rootfs_size_gib", "image_copy", "class_shapes", "mem_reserve_gib", "require_global_host_cidr",
        "large_host_checks", "builder_memory_gib"}
# What a host-policy.json from before these options means: the large server's rules.
POLICY_DEFAULTS = {"require_global_host_cidr": True, "large_host_checks": True, "rootfs_size_gib": MAX_ROOTFS_GIB,
                   "builder_memory_gib": DEFAULT_BUILDER_MEMORY_GIB}


class HostSettingsError(ValueError):
    """A refused `host` value; `code` names the problem."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _require(ok, code, detail=""):
    if not ok:
        raise HostSettingsError(code, detail)


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def rootfs_size_gib(value):
    _require(_whole(value) and 1 <= value <= MAX_ROOTFS_GIB, "invalid_rootfs_size_gib",
             f"rootfs_size_gib must be a whole number of GiB from 1 to {MAX_ROOTFS_GIB}, not {value!r}")
    return value


def settings(raw, profile=None):
    """The resolved `host` settings of config.json `raw` (a dict). `profile` (image_profile.load) gives the rootfs
    default when the config names none."""
    host = raw.get("host", {}) if isinstance(raw, dict) else None
    _require(isinstance(host, dict), "invalid_host", "host must be an object")
    unknown = sorted(set(host) - KEYS)
    _require(not unknown, "unknown_host_key", ",".join(unknown))
    default_rootfs = (profile or {}).get("rootfs_size_gib", MAX_ROOTFS_GIB)
    out = {"rootfs_size_gib": rootfs_size_gib(host.get("rootfs_size_gib", default_rootfs))}
    out["image_copy"] = host.get("image_copy", "full")
    _require(out["image_copy"] in COPY_MODES, "invalid_image_copy", f"image_copy must be one of {', '.join(COPY_MODES)}")
    shapes = host.get("class_shapes", {})
    _require(isinstance(shapes, dict), "invalid_class_shapes", "class_shapes must be {class: [vCPUs, GiB]}")
    out["class_shapes"] = {}
    for name, shape in shapes.items():
        _require(name in SHAPE_CLASSES, "invalid_class_shapes", f"unknown class {name!r}")
        _require(isinstance(shape, list) and len(shape) == 2 and all(_whole(part) for part in shape),
                 "invalid_class_shapes", f"{name} must be [vCPUs, GiB]")
        _require(SHAPE_VCPUS[0] <= shape[0] <= SHAPE_VCPUS[1] and SHAPE_GIB[0] <= shape[1] <= SHAPE_GIB[1],
                 "invalid_class_shapes", f"{name}: {SHAPE_VCPUS[0]}-{SHAPE_VCPUS[1]} vCPUs, {SHAPE_GIB[0]}-{SHAPE_GIB[1]} GiB")
        out["class_shapes"][name] = (shape[0], shape[1])
    reserve = host.get("mem_reserve_gib", DEFAULT_MEM_RESERVE_GIB)
    _require(isinstance(reserve, (int, float)) and not isinstance(reserve, bool) and 0 <= reserve <= 4096,
             "invalid_mem_reserve_gib", "mem_reserve_gib must be a number of GiB, 0 or more")
    out["mem_reserve_gib"] = float(reserve)
    for key in ("require_global_host_cidr", "large_host_checks"):
        out[key] = host.get(key, True)
        _require(type(out[key]) is bool, "invalid_" + key, key + " must be true or false")
    out["builder_memory_gib"] = host.get("builder_memory_gib", DEFAULT_BUILDER_MEMORY_GIB)
    _require(_whole(out["builder_memory_gib"]) and
             BUILDER_MEMORY_GIB[0] <= out["builder_memory_gib"] <= BUILDER_MEMORY_GIB[1], "invalid_builder_memory_gib",
             f"builder_memory_gib must be a whole number of GiB from {BUILDER_MEMORY_GIB[0]} to {BUILDER_MEMORY_GIB[1]}")
    return out


def memory_fits(resolved, total_gib):
    """Refuse a host whose memory (MemTotal, GiB) is smaller than the builder VM's memory and the reserve together:
    the VM may not swap, so the build would only crawl or be killed."""
    builder, reserve = resolved["builder_memory_gib"], resolved["mem_reserve_gib"]
    _require(builder + reserve <= total_gib, "host_memory_too_small",
             f"builder_memory_gib {builder} + mem_reserve_gib {reserve:g} = {builder + reserve:g} GiB, more than this "
             f"host's {total_gib:.1f} GiB of memory; fix: lower builder_memory_gib or mem_reserve_gib in the config's "
             "host section (bootstrap.config.json uses 4 and 2)")


def fcd_class_shapes(resolved):
    """FCD_CLASS_SHAPES (and firecracker_image.py --class-shapes) for the configured shapes: `small=1x2,...`."""
    return ",".join(f"{name}={vcpus}x{gib}" for name, (vcpus, gib) in sorted(resolved["class_shapes"].items()))


def host_addresses(addr_json):
    """Every IPv4 address on the host's interfaces but loopback, from `ip -j -4 addr show`, whatever its scope."""
    found = []
    for link in json.loads(addr_json) if isinstance(addr_json, str) else addr_json:
        for entry in link.get("addr_info", []):
            address = ipaddress.ip_address(entry["local"])
            if address.version == 4 and not address.is_loopback and str(address) not in found:
                found.append(str(address))
    return found


def host_policy(resolved, addresses):
    """host-policy.json for this host: each of its own addresses as a denied /32, and the options the root helper and
    fcd read. With `require_global_host_cidr`, a host with no global address is refused here, before any install."""
    nets = [ipaddress.ip_network(address + "/32") for address in addresses]
    _require(nets, "host_address_missing", "the host has no IPv4 address but loopback")
    _require(not resolved["require_global_host_cidr"] or any(net.is_global for net in nets),
             "host_public_address_missing",
             "require_global_host_cidr is set but no interface holds a global IPv4 address; list the public /32 in "
             "host-policy.json by hand, or set it false for a host behind NAT")
    return {"denied_cidrs": [str(net) for net in nets],
            "require_global_host_cidr": resolved["require_global_host_cidr"],
            "large_host_checks": resolved["large_host_checks"],
            "rootfs_size_gib": resolved["rootfs_size_gib"],
            "builder_memory_gib": resolved["builder_memory_gib"]}


def policy_option(policy, key):
    """An option of a host-policy.json; a policy written before the option exists means the large server's rule."""
    return policy.get(key, POLICY_DEFAULTS[key])


def policy_denies_enough(policy):
    """Whether a host-policy.json's denied_cidrs satisfy its own rule: a global /32 when it requires one, else any
    IPv4 /32. The same reading as firecracker_host.py and fcd.py."""
    nets = [ipaddress.ip_network(value) for value in policy["denied_cidrs"]]
    wanted = policy_option(policy, "require_global_host_cidr")
    return any(n.version == 4 and n.prefixlen == 32 and (n.is_global or not wanted) for n in nets)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("op", choices=("get",))
    parser.add_argument("fields", nargs="+", choices=("image_copy", "fcd_class_shapes", "mem_reserve_gib", "rootfs_size_gib"))
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    try:
        resolved = settings(json.loads(Path(args.config).read_text()))
    except (OSError, ValueError) as error:
        print(f"host_settings: {error}", file=sys.stderr)
        return 2
    for field in args.fields:
        print(fcd_class_shapes(resolved) if field == "fcd_class_shapes" else resolved[field])
    return 0


if __name__ == "__main__":
    sys.exit(main())
