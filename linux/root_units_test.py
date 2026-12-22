"""The systemd units that run as root set a fixed PATH.

Without one, systemd's default PATH puts /usr/local/sbin and /usr/local/bin first, so a command such a unit (or a
script it starts) runs by bare name could resolve to whatever was put there. Each unit in ROOT_UNITS is a system unit
with no User=, and its [Service] section sets PATH once, to exactly ROOT_PATH.

The image builder's guest-setup.sh installs tools into /usr/local/bin and runs them by name, so it sets its own fixed
BAKE_PATH before the first of them, rather than extending the PATH it was given.
"""

from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve().parent
ROOT_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
ROOT_UNITS = (
    "ci-server-uplink-watch.service",
    "install_expected/tree/etc/systemd/system/ci-server-uplink-watch.service",
    "ec2_spot/agent/ci-spot-agent.service",
    "firecracker-image-builder.service",
)


def root_unit_problem(text):
    """Why a root unit's text does not run with the fixed PATH, or None when it does."""
    section, user, paths = None, False, []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Service]" and line.startswith("User="):
            user = True
        elif section == "[Service]" and line.startswith("Environment="):
            value = line[len("Environment=") :].strip('"')
            if value.startswith("PATH="):
                paths.append(value[len("PATH=") :])
    if user:
        return "not a root unit (User=)"
    if paths != [ROOT_PATH]:
        return f"PATH set {paths!r}, not once to {ROOT_PATH}"
    return None


BAKE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# A bare run of a tool the bake puts in /usr/local/bin, or the profile's bake.sh that runs them.
RUNS_LOCAL_TOOL = re.compile(
    r"(^|[\s;(&|`]|\$\()(node|pnpm|npm|uv|gh|aws)\s|profile/bake\.sh"
)


def bake_path_problem(text):
    """Why guest-setup.sh does not set BAKE_PATH before it runs a /usr/local tool, or None when it does."""
    lines = text.splitlines()
    fixed = [
        i for i, line in enumerate(lines) if line.strip() == "export PATH=" + BAKE_PATH
    ]
    uses = [
        i
        for i, line in enumerate(lines)
        if not line.lstrip().startswith("#") and RUNS_LOCAL_TOOL.search(line)
    ]
    if not fixed:
        return "no export PATH=" + BAKE_PATH
    if uses and uses[0] < fixed[0]:
        return f"line {uses[0] + 1} runs a /usr/local tool before the fixed PATH (line {fixed[0] + 1})"
    return None


class RootUnitPathTest(unittest.TestCase):
    def test_every_root_unit_sets_the_fixed_path_once(self):
        for name in ROOT_UNITS:
            with self.subTest(unit=name):
                self.assertIsNone(root_unit_problem((HERE / name).read_text()))

    def test_a_unit_without_it_or_with_another_fails(self):
        text = (HERE / ROOT_UNITS[0]).read_text()
        self.assertIsNone(root_unit_problem(text))
        line = "Environment=PATH=" + ROOT_PATH
        for planted in (
            text.replace(line, ""),
            text.replace(line, "Environment=PATH=/usr/local/bin:/usr/bin:/bin"),
            text.replace(line, line + "\n" + line),
            text.replace("[Service]", "[Service]\nUser=nobody"),
        ):
            self.assertIsNotNone(root_unit_problem(planted))


class GuestSetupPathTest(unittest.TestCase):
    def test_guest_setup_sets_its_own_fixed_path_before_any_usr_local_tool(self):
        self.assertIsNone(bake_path_problem((HERE / "guest-setup.sh").read_text()))

    def test_a_missing_inherited_or_late_path_fails(self):
        text = (HERE / "guest-setup.sh").read_text()
        line = "export PATH=" + BAKE_PATH
        for planted in (
            text.replace(line, ""),
            text.replace(line, 'export PATH="/usr/local/bin:$PATH"'),
            text.replace(line, "") + "\n" + line + "\n",
        ):
            self.assertIsNotNone(bake_path_problem(planted))


if __name__ == "__main__":
    unittest.main()
