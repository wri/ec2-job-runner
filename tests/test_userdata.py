import base64
import gzip
import os
import re
import shutil
import subprocess

import pytest

from ec2_job_runner.userdata import STATE_DIR, render_env_file, render_job_script, render_user_data


def _decoded_blobs(user_data: str) -> list[str]:
    blobs = re.findall(r"echo '([A-Za-z0-9+/=]*)' \| base64 -d \| gunzip", user_data)
    return [gzip.decompress(base64.b64decode(b)).decode() for b in blobs]


def _render(**overrides):
    kwargs = dict(
        recipe_name="hello-world",
        setup_script="",
        command="echo hello",
        env={"S3_TEST_BUCKET": "my bucket"},
        max_hours=1.5,
        terminate_when_done=False,
    )
    kwargs.update(overrides)
    return render_user_data(**kwargs)


def test_max_runtime_timer_and_screen_by_default():
    user_data = _render()
    assert user_data.startswith("#!/bin/bash\n")
    assert "--on-active=5400s /bin/systemctl poweroff" in user_data
    assert "screen -dmS job /home/ubuntu/ec2-job.sh" in user_data
    assert "tmux" not in user_data


def test_tmux_and_none():
    assert "tmux new-session -d -s job /home/ubuntu/ec2-job.sh" in _render(multiplexer="tmux")
    none = _render(multiplexer="none")
    assert "systemd-run --unit=ec2-job --uid=ubuntu" in none
    assert "StandardOutput=append:/home/ubuntu/ec2-job.log" in none
    assert "screen" not in none and "tmux" not in none


def test_command_env_and_setup_are_base64_encoded():
    user_data = _render(command="echo 'quoted' \"$HOME\"", setup_script="apt-get install -y jq")
    job_script, command, env, setup = _decoded_blobs(user_data)
    assert command == "#!/bin/bash\necho 'quoted' \"$HOME\"\n"
    assert env == "export S3_TEST_BUCKET='my bucket'\n"
    assert setup == "apt-get install -y jq\n"
    assert "ec2-job-command.sh" in job_script


def test_setup_script_sees_job_env():
    user_data = _render(setup_script="echo $S3_TEST_BUCKET")
    assert user_data.index(". /home/ubuntu/ec2-job.env") < user_data.index(
        'bash -euxo pipefail "$STATE/recipe-setup.sh"'
    )


def _setup_script(user_data: str) -> str:
    return user_data.split("<<'SETUP_EOF'\n", 1)[1].split("\nSETUP_EOF\n", 1)[0]


def test_setup_files_written_before_the_job_starts():
    for multiplexer in ("screen", "tmux", "none"):
        user_data = _render(multiplexer=multiplexer)
        start = user_data.index("/home/ubuntu/ec2-job.sh", user_data.index("# Start the job"))
        assert user_data.index('> "$STATE/recipe-setup.sh"') < start
        assert user_data.index('cat > "$STATE/setup.sh"') < start


def test_job_runs_setup_in_its_own_session_before_the_command():
    job_script = render_job_script(terminate_when_done=False)
    assert 'setsid --wait sudo bash "$STATE/setup.sh"' in job_script
    assert job_script.index("setup.sh") < job_script.index("ec2-job-command.sh")


def test_setup_script_logs_and_marks_result():
    setup = _setup_script(_render())
    assert "tee -a /var/log/ec2-job-runner.log" in setup
    assert 'touch "$STATE/ready"' in setup and 'touch "$STATE/failed"' in setup
    assert "\n  ( setup )\n" in setup  # not in an if condition, where set -e would be ignored


def test_no_command_means_interactive():
    _, command, _, _ = _decoded_blobs(_render(command=""))
    assert command == ""


def test_terminate_when_done():
    assert "shutdown -h --no-wall +2" in render_job_script(terminate_when_done=True)
    assert "shutdown" not in render_job_script(terminate_when_done=False)
    assert "@@" not in render_job_script(terminate_when_done=True)


@pytest.mark.parametrize("terminate", [True, False])
def test_failed_setup_terminates_when_asked(tmp_path, terminate):
    """Runs the job script after a failed setup, with a stub sudo that records what it was asked to do."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "failed").touch()
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "sudo").write_text(f'#!/bin/bash\necho "$*" >> {tmp_path}/sudo.log\n')
    (stubs / "sudo").chmod(0o755)
    script = render_job_script(terminate_when_done=terminate).replace(STATE_DIR, str(state))
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    result = subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    assert result.returncode == 1 and "setup FAILED" in result.stdout
    sudo_log = (tmp_path / "sudo.log").read_text() if (tmp_path / "sudo.log").exists() else ""
    assert ("shutdown -h --no-wall +2" in sudo_log) == terminate
    assert ("will terminate at" in result.stdout) == terminate


def test_no_placeholders_left():
    for multiplexer in ("screen", "tmux", "none"):
        assert "@@" not in _render(multiplexer=multiplexer)


def test_rejects_bad_env_key():
    with pytest.raises(ValueError):
        render_env_file({"BAD-KEY": "x"})


def test_rejects_oversized_user_data():
    with pytest.raises(ValueError):
        _render(command=base64.b64encode(os.urandom(15000)).decode())  # doesn't compress much


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_scripts_are_valid_bash(tmp_path):
    from ec2_job_runner.recipe import list_recipes, load_recipe

    user_data = _render(terminate_when_done=True) + _render(multiplexer="tmux") + _render(multiplexer="none")
    for name in list_recipes():
        user_data += _render(setup_script=load_recipe(name).setup_script)
    for i, script in enumerate([user_data, _setup_script(user_data), *_decoded_blobs(user_data)]):
        path = tmp_path / f"script{i}.sh"
        path.write_text(script)
        subprocess.run(["bash", "-n", str(path)], check=True)


@pytest.mark.parametrize("multiplexer", ["screen", "tmux", "none"])
def test_marks_job_started_after_starting_it(multiplexer):
    user_data = _render(multiplexer=multiplexer)
    start = {"screen": "screen -dmS job", "tmux": "tmux new-session -d -s job", "none": "systemd-run --unit=ec2-job "}
    assert user_data.index(start[multiplexer]) < user_data.index("touch /var/lib/ec2-job-runner/job-started")
