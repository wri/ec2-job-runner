"""Connecting to an instance's job through Session Manager.

Uses the AWS CLI (`aws ssm start-session`) and the Session Manager plugin, which work the same on Windows,
WSL and macOS. All terminal handling (screen or tmux) happens on the instance.
"""

from __future__ import annotations

import json
import shutil
import subprocess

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


def connect(
    instance_id: str, region: str, aws_profile: str | None, multiplexer: str, region_flag: str | None = None
) -> int:
    """Connect to the job. `region_flag` is the --region the user gave, for the reconnect hint."""
    from . import ui

    check_prerequisites()
    ui.info(f"\nConnecting to {instance_id}. {HINTS[multiplexer]}\n")
    result = subprocess.run(build_start_session_command(instance_id, region, aws_profile, multiplexer))
    ui.base_rerun("connect", aws_profile, region_flag).add(instance_id).show("Reconnect with")
    return result.returncode
