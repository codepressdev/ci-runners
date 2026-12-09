# Sizing

The same code runs on a 16 GiB machine and on a large server. The `host` section of `config.json` says which one it is on (`linux/host_settings.py` documents each key). A config without a `host` section is a large server.

## What decides how many VMs run

- **Class shapes.** Each class boots at a fixed shape, `[vCPUs, GiB]`. fcd's defaults are small 2 vCPUs and 8 GiB, medium 4 and 16, large 8 and 32, and fast 2 and 2 (a small VM with its own label). `host.class_shapes` changes any of them (1 to 16 vCPUs, 2 to 64 GiB).
- **Admission.** The scheduler starts a VM only while the host's available memory stays above `host.mem_reserve_gib` (default 48) plus what the VMs being started are expected to add (`scheduler.charge_gib`: small 2, medium 4, large 8, fast 2), and while memory and CPU pressure are below `scheduler.mem_psi_max` (20) and `scheduler.cpu_psi_max` (50). A guest's memory is given back to the host as it frees it, so the number of VMs that fit depends on how much your jobs really use.
- **Warm runners.** The scheduler keeps idle registered VMs ready for the primary repository: `scheduler.warm` (small 4, medium 2, large 1, fast 2). It keeps them only for a private repository whose fork pull request workflows are off. On a small machine set them lower; name every class, since unnamed classes keep their defaults.
- **The image builder.** Building an image boots one VM of `host.builder_memory_gib` (default 8) plus 2 GiB. The first-image step refuses a machine with less memory than this plus `mem_reserve_gib`.
- **The large-host checks.** With `host.large_host_checks` true (the default), the root helper refuses a host smaller than 122 CPUs, 250 GiB of memory and 1180 GiB of disk. Set it to false on anything smaller.
- **Disk.** fcd keeps every VM disk as a copy-on-write clone on its XFS volume, a sparse file at `/var/lib/fcd.img` sized by `FCD_VOLUME_SIZE` (default 1200G). Each guest's root disk is `host.rootfs_size_gib` (the minimal profile's 8, else 80). The host caches keep their data under `/var/lib/ci-hostcache`, capped by `hostcache.cache_max_gib` (100), `proxy_max_gib` (60) and `turbo_max_gib` (50); the git mirror has no cap.
- **Slots.** fcd serves at most 128 VMs at once.

## Three machines

The VM counts are **estimates** for one class at a time: the lower figure assumes jobs that use most of their guest's memory, the higher one jobs that use about half. Measure your own jobs on `/status` and adjust.

|                            | Small machine                                                                                                                     | Mid-size machine                                                                  | Large server                                                  |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | ------------------------------------------------------------- |
| Memory, CPUs               | 16 GiB, 4 vCPUs                                                                                                                   | 64 GiB, 16 vCPUs                                                                  | 250 GiB or more, 122 CPUs or more, 1180 GiB of disk or more   |
| `host`                     | `image_copy` `sparse`, `class_shapes` `{"small": [1, 2]}`, `mem_reserve_gib` 2, `builder_memory_gib` 4, `large_host_checks` false | `mem_reserve_gib` 8, `large_host_checks` false; default shapes and builder memory | Leave it out                                                  |
| `require_global_host_cidr` | false behind NAT or in a private network                                                                                          | false unless the machine has its own public IPv4 address                          | true (the default) with a public address of its own           |
| `FCD_VOLUME_SIZE`          | `40G`                                                                                                                             | `300G`                                                                            | default `1200G`, or a dedicated disk with `FCD_VOLUME_DEVICE` |
| `hostcache` caps (GiB)     | 5, 5, 5                                                                                                                           | 40, 20, 20                                                                        | defaults: 100, 60, 50                                         |
| `scheduler.warm`           | `{"small": 1, "medium": 0, "large": 0, "fast": 0}`                                                                                | `{"small": 2, "medium": 1, "large": 0, "fast": 0}`                                | defaults                                                      |
| `route_guard.classes`      | `["small"]`                                                                                                                       | `["small", "medium"]`                                                             | `["small", "medium", "large"]`                                |
| Small VMs at once          | 3 to 4 (at 1 vCPU, 2 GiB)                                                                                                         | 6 to 10                                                                           | 25 to 50                                                      |
| Medium VMs at once         | not routed                                                                                                                        | 3 to 4                                                                            | 12 to 25                                                      |
| Large VMs at once          | not routed                                                                                                                        | 1                                                                                 | 6 to 12                                                       |

How the estimates come about:

- **16 GiB.** About 2 to 3 GiB goes to the system, the scheduler and the host caches, and 2 GiB is the reserve, which leaves about 11 GiB for 2 GiB guests. Four vCPUs at one per guest is the other limit. Route only small; a medium guest (16 GiB) does not fit. Do not build an image while jobs run: the builder needs 6 GiB.
- **64 GiB.** About 52 GiB is left for guests after the system and an 8 GiB reserve: six small guests at their full 8 GiB, more when jobs use less. Sixteen vCPUs give eight 2-vCPU guests without contention, and CPU pressure holds new starts after that. The default reserve of 48 GiB would leave almost nothing, so set it.
- **Large server.** About 190 GiB is left after the 48 GiB reserve. CPUs allow about 60 small, 30 medium or 15 large guests, so memory decides first.

The scheduler's `/status` page shows each class's waits, admission's latest refusal and the host's memory. If jobs often wait with `available_memory` or `cpu_pressure`, the host is full: route fewer classes, shrink a class shape, or add a host.

## Disk on a small machine

The first image needs about 25 GB free on the root filesystem: the downloads and the build under `/var/tmp/acme-bootstrap`, the builder's state under `/var/lib/acme-firecracker-build`, fcd's assets under `/var/lib/acme-firecracker-pool`, and the volume. The volume file is sparse, so a 40G volume takes only what VMs write to it, but it can fill the disk if they write a lot; `install-fcd.sh` warns when the disk has less free space than the volume's size.

Keep the volume file on the root filesystem, at the default `/var/lib/fcd.img`. A file under another mount, such as a cloud machine's resource disk at `/mnt`, makes the loop mount depend on that mount.
