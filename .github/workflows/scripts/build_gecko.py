import os
import signal
import subprocess
import sys
import time

JOB_TIME_LIMIT = 360 * 60
CHECKPOINT_TIME = 45 * 60
SHUTDOWN_GRACE = 120
KILL_REAP_GRACE = 30

def build_command():
    if os.environ["GECKO_RESUME"] == "true":
        return ["./engine/firefox/mach", "build"]

    command = ["./tools/development/build-gecko.sh"]
    if os.environ["GECKO_VARIANT"] == "nojemalloc":
        command.append("--disable-jemalloc")
    return command

def stop(build):
    try:
        os.killpg(build.pid, signal.SIGTERM)
    except ProcessLookupError:
        return

    deadline = time.monotonic() + SHUTDOWN_GRACE
    while time.monotonic() < deadline:
        build.poll()
        try:
            os.killpg(build.pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(1)

    try:
        os.killpg(build.pid, signal.SIGKILL)
    except ProcessLookupError:
        return

    deadline = time.monotonic() + KILL_REAP_GRACE
    while time.monotonic() < deadline:
        build.poll()
        try:
            os.killpg(build.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.25)
    sys.exit("Gecko build process group survived SIGKILL; refusing an unsafe checkpoint.")

def main():
    build = subprocess.Popen(build_command(), start_new_session=True)

    if os.environ["GECKO_FINAL_STAGE"] == "true":
        return build.wait()

    deadline = int(os.environ["JOB_STARTED"]) + JOB_TIME_LIMIT - CHECKPOINT_TIME
    try:
        return build.wait(timeout=deadline - time.time())
    except subprocess.TimeoutExpired:
        stop(build)

    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write("timed_out=true\n")
    return 0

if __name__ == "__main__":
    sys.exit(main())
