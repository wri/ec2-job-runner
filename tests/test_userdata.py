import base64
import re
import shutil
import subprocess

import pytest

from ec2_job_runner.userdata import render_env_file, render_job_script, render_user_data


def _decoded_blobs(user_data: str) -> list[str]:
    return [base64.b64decode(b).decode() for b in re.findall(r"echo '([A-Za-z0-9+/=]*)' \| base64 -d", user_data)]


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


def test_no_command_means_interactive():
    _, command, _, _ = _decoded_blobs(_render(command=""))
    assert command == ""


def test_terminate_when_done():
    assert "shutdown -h --no-wall +2" in render_job_script(terminate_when_done=True)
    assert "shutdown" not in render_job_script(terminate_when_done=False)
    assert "@@" not in render_job_script(terminate_when_done=True)


def test_no_placeholders_left():
    for multiplexer in ("screen", "tmux", "none"):
        assert "@@" not in _render(multiplexer=multiplexer)


def test_rejects_bad_env_key():
    with pytest.raises(ValueError):
        render_env_file({"BAD-KEY": "x"})


def test_rejects_oversized_user_data():
    with pytest.raises(ValueError):
        _render(command="x" * 20000)


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_scripts_are_valid_bash(tmp_path):
    from ec2_job_runner.recipe import list_recipes, load_recipe

    user_data = _render(terminate_when_done=True) + _render(multiplexer="tmux") + _render(multiplexer="none")
    for name in list_recipes():
        user_data += _render(setup_script=load_recipe(name).setup_script)
    for i, script in enumerate([user_data, *_decoded_blobs(user_data)]):
        path = tmp_path / f"script{i}.sh"
        path.write_text(script)
        subprocess.run(["bash", "-n", str(path)], check=True)
