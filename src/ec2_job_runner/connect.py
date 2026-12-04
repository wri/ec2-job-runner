"""Connecting to an instance's job through Session Manager.

Uses the AWS CLI (`aws ssm start-session`) and the Session Manager plugin, which work the same on Windows,
WSL and macOS. All terminal handling (screen or tmux) happens on the instance.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading

from .aws import UserError
from .userdata import JOB_LOG, JOB_STARTED, SESSION_NAME, STATE_DIR

PLUGIN_URL = (
    "https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html"
)

# Session Manager can connect before the user data has started the job's session (installing screen or tmux takes
# a while). Attaching then would start a second, empty session, so first wait until the job has started: its marker,
# or, on instances from before the marker, setup having finished. Gives up after WAIT_FOR_JOB_SECONDS and attaches
# anyway. Session Manager runs the command with `sh -c`.
WAIT_FOR_JOB_SECONDS = 600

# When the instance shuts down, the Session Manager plugin keeps waiting to reconnect and passes Ctrl-C on to the
# instance, so the terminal looks frozen. While connected, check the instance this often and close the session
# once it's in one of these states.
WATCH_SECONDS = 10
ENDED_STATES = ("shutting-down", "terminated", "stopping", "stopped")
WAIT_FOR_JOB = (
    f"n=0; until [ -e {JOB_STARTED} ] || [ -e {STATE_DIR}/ready ] || [ -e {STATE_DIR}/failed ]"
    f" || [ $n -ge {WAIT_FOR_JOB_SECONDS // 2} ]; do"
    ' [ $n = 0 ] && echo "Waiting for the job to start..."; n=$((n+1)); sleep 2; done; '
)

# What to run on the instance for each multiplexer: attach to the job's session, or start a new one if it has
# ended. With "none", the job runs in the background, so just open a shell.
REMOTE_COMMANDS = {
    "screen": f"{WAIT_FOR_JOB}exec sudo -iu ubuntu screen -d -R -S {SESSION_NAME}",
    "tmux": f"{WAIT_FOR_JOB}exec sudo -iu ubuntu tmux new-session -A -s {SESSION_NAME}",
    "none": "sudo -iu ubuntu",
}

HINTS = {
    "screen": "[bold]Detach with Ctrl-a then d[/bold]; the job keeps running.",
    "tmux": "[bold]Detach with Ctrl-b then d[/bold]; the job keeps running.",
    "none": f"The job runs in the background; follow its output with [bold]tail -f {JOB_LOG}[/bold].",
}


def build_start_session_command(instance_id: str, region: str, aws_profile: str | None, multiplexer: str) -> list[str]:
    command = [
        "aws",
        "ssm",
        "start-session",
        "--target",
        instance_id,
        "--document-name",
        "AWS-StartInteractiveCommand",
        "--parameters",
        json.dumps({"command": [REMOTE_COMMANDS[multiplexer]]}),
        "--region",
        region,
    ]
    if aws_profile:
        command += ["--profile", aws_profile]
    return command


def check_prerequisites() -> None:
    if not shutil.which("aws"):
        raise UserError("The AWS CLI (v2) isn't installed or isn't on your PATH.")
    if not shutil.which("session-manager-plugin"):
        raise UserError(f"The Session Manager plugin isn't installed or isn't on your PATH. Install it: {PLUGIN_URL}")


def instance_state(ec2, instance_id: str) -> str | None:
    """The instance's state, or None if it can't be read right now (e.g. the sign-in expired)."""
    try:
        response = ec2.describe_instances(InstanceIds=[instance_id])
        return response["Reservations"][0]["Instances"][0]["State"]["Name"]
    except Exception:  # noqa: BLE001 - a failed check must never end the session
        return None


def end_session(process: subprocess.Popen) -> None:
    """Stop the AWS CLI and the Session Manager plugin it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        subprocess.run(["pkill", "-TERM", "-P", str(process.pid)], capture_output=True)
        process.terminate()


def watch_instance(ec2, instance_id: str, process: subprocess.Popen, done: threading.Event) -> str | None:
    """Until `done` is set, check the instance; if it's shutting down, end the session and return its state."""
    while not done.wait(WATCH_SECONDS):
        state = instance_state(ec2, instance_id)
        if state in ENDED_STATES:
            end_session(process)
            return state
    return None


def _save_terminal():
    """The terminal's settings, to restore if the plugin is stopped while it has the terminal in raw mode."""
    if os.name == "nt" or not sys.stdin.isatty():
        return None
    import termios

    return termios.tcgetattr(sys.stdin)


def _restore_terminal(saved) -> None:
    if saved is not None:
        import termios

        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)


def connect(
    instance_id: str,
    region: str,
    aws_profile: str | None,
    multiplexer: str,
    region_flag: str | None = None,
    ec2=None,
) -> int:
    """Connect to the job. `region_flag` is the --region the user gave, for the reconnect hint. With `ec2`, close the
    session if the instance shuts down."""
    from . import ui

    check_prerequisites()
    ui.info(f"\nConnecting to {instance_id}. {HINTS[multiplexer]}\n")
    saved_terminal = _save_terminal()
    process = subprocess.Popen(build_start_session_command(instance_id, region, aws_profile, multiplexer))
    done = threading.Event()
    ended: list[str] = []
    if ec2 is not None:
        watcher = threading.Thread(
            target=lambda: ended.append(watch_instance(ec2, instance_id, process, done)), daemon=True
        )
        watcher.start()
    try:
        returncode = process.wait()
    finally:
        done.set()
    if ended and ended[0]:
        _restore_terminal(saved_terminal)
        ui.info(f"\n{instance_id} is {ended[0]}, so the session was closed.")
        return 0
    state = instance_state(ec2, instance_id) if ec2 is not None else None
    if state in ENDED_STATES:  # the session ended because the instance is shutting down
        ui.info(f"\n{instance_id} is {state}.")
        return 0
    ui.base_rerun("connect", aws_profile, region_flag).add(instance_id).show("Reconnect with")
    return returncode
