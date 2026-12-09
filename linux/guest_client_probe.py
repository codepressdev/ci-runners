#!/usr/bin/env python3
"""Check PostgreSQL clients and the GitHub CLI through the caller's job-user PATH; print versions."""

import json
import re
import shutil
import subprocess


def client_versions():
    versions = {}
    for command in ("pg_isready", "psql"):
        executable = shutil.which(command)
        if executable is None:
            raise RuntimeError(f"required PostgreSQL client unavailable: {command}")
        try:
            result = subprocess.run(
                [executable, "--version"],
                check=True,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.CalledProcessError, UnicodeError):
            raise RuntimeError(
                f"required PostgreSQL client version command failed: {command}"
            ) from None
        version = result.stdout.strip()
        if not re.fullmatch(
            rf"{command} \(PostgreSQL\) [0-9]+(?:\.[0-9]+)+(?: [^\r\n]+)?",
            version,
        ):
            raise RuntimeError(
                f"required PostgreSQL client returned an unusable version: {command}"
            )
        versions[command] = version
    return versions


def github_cli_version():
    # Workflows call `gh`; GitHub-hosted and Blacksmith images ship it implicitly.
    executable = shutil.which("gh")
    if executable is None:
        raise RuntimeError("required GitHub CLI unavailable: gh")
    try:
        result = subprocess.run(
            [executable, "--version"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        raise RuntimeError("required GitHub CLI version command failed: gh") from None
    # `gh --version` prints a version line, then the release URL for that tag.
    match = re.fullmatch(
        r"(gh version ([0-9]+\.[0-9]+\.[0-9]+) \([0-9]{4}-[0-9]{2}-[0-9]{2}\))\n"
        r"https://github\.com/cli/cli/releases/tag/v\2\n?",
        result.stdout,
    )
    if match is None:
        raise RuntimeError("required GitHub CLI returned an unusable version: gh")
    return match.group(1)


if __name__ == "__main__":
    try:
        versions = {**client_versions(), "gh": github_cli_version()}
        print(json.dumps(versions, sort_keys=True))
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
