import { execFile } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";

/**
 * One count of the macOS guests that run on this machine. macOS runs at most
 * two at a time, so this pool and CodePress App each take one of two places
 * before they start one.
 *
 * A place is a kernel lock on a file, held by the process that runs the guest
 * for as long as it lives. The lock is the record: a crash or a kill frees it,
 * and there is no stored number and nothing to clean up.
 *
 * The scripts and the folder must stay equal to CodePress App's copy.
 */

/** The launcher's exit code when both places are taken. It started nothing. */
export const NO_MACOS_GUEST_PLACE = 75;

/**
 * Takes a place, then becomes the command. The second round waits a moment,
 * because a reader holds a free place while it tests it. A lock that fails for
 * another reason than being taken never stops the guest.
 */
export const LAUNCH_SCRIPT = `dir=$1 lockf=$2 pause=$3
shift 3
for wait in 0 "$pause"; do
  for place in 0 1; do
    exec 9>>"$dir/$place"
    "$lockf" -s -t "$wait" 9
    code=$?
    if [ "$code" -eq 0 ]; then exec "$@"; fi
    if [ "$code" -ne 75 ]; then
      echo "macOS guest place $place could not be locked ($code); starting without one" >&2
      exec 9>&-
      exec "$@"
    fi
  done
done
exit 75`;

/**
 * Prints 0 (free) or 75 (taken) for each place. A place that looks taken is
 * tested twice, because another reader may be testing it.
 */
export const READ_SCRIPT = `for place in 0 1; do
  exec 9>>"$1/$place"
  "$2" -s -t 0 9
  code=$?
  if [ "$code" -eq 75 ]; then
    /bin/sleep "$3"
    "$2" -s -t 0 9
    code=$?
  fi
  echo "$code"
done`;

export const macosGuestPlacesDir = (home = os.homedir()) =>
  path.join(home, "Library/Application Support/CodePress/macos-guests");

export class MacosGuestPlaces {
  constructor({
    dir = macosGuestPlacesDir(),
    platform = process.platform,
    log = () => {},
    lockf = "/usr/bin/lockf",
    // Seconds a start waits for a reader to let go, and a reader for another.
    startWait = 1,
    readWait = 0.1,
  } = {}) {
    Object.assign(this, { dir, platform, log, lockf });
    this.startWait = String(startWait);
    this.readWait = String(readWait);
    this.problem = null;
  }

  /**
   * The command that takes a place and then becomes `file`, keeping its pid.
   * It exits with NO_MACOS_GUEST_PLACE, having started nothing, when both are
   * taken. The command comes back unchanged when the locks cannot be used.
   */
  launch(file, args) {
    if (!this.usable()) return { file, args };
    return {
      file: "/bin/sh",
      args: [
        "-c",
        LAUNCH_SCRIPT,
        "macos-guest-place",
        this.dir,
        this.lockf,
        this.startWait,
        file,
        ...args,
      ],
    };
  }

  /** Places nobody holds, or null when that cannot be known. */
  async free() {
    if (!this.usable()) return null;
    try {
      const { stdout } = await promisify(execFile)(
        "/bin/sh",
        [
          "-c",
          READ_SCRIPT,
          "macos-guest-places",
          this.dir,
          this.lockf,
          this.readWait,
        ],
        { timeout: 10_000 },
      );
      const codes = stdout.trim().split("\n");
      if (
        codes.length !== 2 ||
        codes.some((code) => code !== "0" && code !== "75")
      )
        throw new Error(`lockf answered ${codes.join(", ") || "nothing"}`);
      this.report(null);
      return codes.filter((code) => code === "0").length;
    } catch (error) {
      this.report(error.killed ? "the check timed out" : error);
      return null;
    }
  }

  usable() {
    if (this.platform !== "darwin") return false;
    try {
      fs.accessSync(this.lockf, fs.constants.X_OK);
      fs.mkdirSync(this.dir, { recursive: true, mode: 0o700 });
      for (const place of ["0", "1"])
        fs.closeSync(fs.openSync(path.join(this.dir, place), "a", 0o600));
      return true;
    } catch (error) {
      this.report(error);
      return false;
    }
  }

  /** Says a problem once, not at every tick. */
  report(error) {
    const problem = error === null ? null : (error.message ?? String(error));
    if (problem !== null && problem !== this.problem)
      this.log(
        `The shared count of macOS guests cannot be used, so guests start without a place: ${problem}`,
      );
    this.problem = problem;
  }
}
