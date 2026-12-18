# shellcheck shell=bash
# The minimal profile's bake (image_profile.py). guest-setup.sh sources it after the base guest and the profile's
# toolchains are in: Node 26, the active LTS line, from profile.json, whose checksums are the node-v26.15.1-linux-x64.tar.xz
# and node-v26.15.1-linux-arm64.tar.xz rows of the release's SHASUMS256.txt. The minimal image carries nothing else, so there is nothing to bake; it only
# checks what it promises. node_version is guest-setup.sh's (the profile's toolchains.node.version).
# shellcheck disable=SC2154
[[ "$(node --version)" == "v$node_version" ]] || { echo "minimal: node $node_version is not the system Node" >&2; exit 1; }
git --version > /dev/null
