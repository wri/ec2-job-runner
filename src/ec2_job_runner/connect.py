"""Connecting to an instance's tmux session through Session Manager.

Uses the AWS CLI (`aws ssm start-session`) and the Session Manager plugin, which work the same on Windows,
WSL and macOS. All terminal handling (tmux) happens on the instance.
"""

from __future__ import annotations

import json
import shutil
import subprocess

from .aws import UserError
from .userdata import TMUX_SESSION

PLUGIN_URL = (
    "https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html"
)


def build_start_session_command(instance_id: str, region: str, aws_profile: str | None) -> list[str]:
    # Attach to the job's tmux session, or start a new one if it has ended.
    remote = f"sudo -iu ubuntu tmux new-session -A -s {TMUX_SESSION}"
    command = [
        "aws",
        "ssm",
        "start-session",
        "--target",
        instance_id,
        "--document-name",
        "AWS-StartInteractiveCommand",
        "--parameters",
        json.dumps({"command": [remote]}),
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


def connect(instance_id: str, region: str, aws_profile: str | None, region_flag: str | None = None) -> int:
    """Open the tmux session. `region_flag` is the --region the user gave, for the reconnect hint."""
    from . import ui

    check_prerequisites()
    ui.info(f"\nConnecting to {instance_id}. [bold]Detach with Ctrl-b then d[/bold]; the job keeps running.\n")
    result = subprocess.run(build_start_session_command(instance_id, region, aws_profile))
    ui.base_rerun("connect", aws_profile, region_flag).add(instance_id).show("Reconnect with")
    return result.returncode
