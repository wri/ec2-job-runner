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


def _package_cache_script() -> str:
    from ec2_job_runner.recipe import load_recipe

    setup = load_recipe("solweig-gpu").setup_script
    marker = "install_file scripts /usr/local/bin/solweig-package-cache 755 <<'EOF'\n"
    return setup.split(marker, 1)[1].split("\nEOF\n", 1)[0]


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("tar")), reason="needs bash and tar")
def test_package_cache_restores_saves_and_never_fails(tmp_path):
    """solweig-package-cache with a fake `aws` that keeps "S3" in a folder (or fails: everything with FAIL set,
    downloads and uploads with FAIL_CP)."""
    script = tmp_path / "solweig-package-cache"
    script.write_text(_package_cache_script())
    bin_dir, s3, home = tmp_path / "bin", tmp_path / "s3", tmp_path / "home"
    for d in (bin_dir, s3, home):
        d.mkdir()
    (bin_dir / "aws").write_text(
        '#!/bin/bash\n[ -n "${FAIL:-}" ] && exit 1\n[ "$2" = ls ] && { [ -e "$S3/${3##*/}" ]; exit; }\n'
        '[ -n "${FAIL_CP:-}" ] && exit 1\nshift 2; [ "$1" = --no-progress ] && shift\n'
        'if [ "$2" = - ]; then cat "$S3/${1##*/}"; else cp "$1" "$S3/${2##*/}"; fi\n'
    )
    (bin_dir / "du").write_text('#!/bin/bash\n[ -e "${@: -1}" ] && printf "%s\\t%s\\n" "$DU_MB" "${@: -1}"\n')  # MB
    for stub in ("aws", "du"):
        (bin_dir / stub).chmod(0o755)

    def run(action, **env):
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "S3": str(s3), "DU_MB": "5700", **env}
        args = ["bash", str(script), action, "s3://bucket/package-cache"]
        result = subprocess.run(args, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    cache = home / ".cache" / "uv"
    # Nothing in S3 yet: restore leaves no cache, so uv starts empty.
    assert "none yet" in run("restore")
    assert not cache.exists() and not (home / ".cache" / "uv.part").exists()
    # uv fills the cache with 5.7 GB (says the fake du), and save uploads it.
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "archive-v0" / "torch.so").write_text("x")
    assert "saved 5700 MB" in run("save")
    [tarball] = s3.iterdir()
    assert tarball.name.startswith("uv-cache-") and tarball.name.endswith(".tar.gz")
    # A new instance restores it, then has nothing new to save.
    shutil.rmtree(home / ".cache")
    assert "restored 5700 MB" in run("restore")
    assert (cache / "archive-v0" / "torch.so").read_text() == "x"
    assert "up to date" in run("save", DU_MB="6000")
    # It saves again once uv has added 500 MB or more (a new PyTorch, say).
    assert "saved 6200 MB" in run("save", DU_MB="6200")
    # S3 failing doesn't fail setup, and restore doesn't touch a cache that already exists.
    assert "couldn't save" in run("save", DU_MB="6200", FAIL="1")
    shutil.rmtree(home / ".cache")
    assert "none yet" in run("restore", FAIL="1")
    assert "none restored" in run("restore", FAIL_CP="1")  # it's there, but the download fails
    assert not cache.exists() and not (home / ".cache" / "uv.part").exists()
    cache.mkdir(parents=True)
    assert "exists already" in run("restore")
    # The cache is there already: nothing to save unless uv adds to it.
    assert "up to date" in run("save")
    # Without a bucket, it's off.
    result = subprocess.run(["bash", str(script), "restore", ""], capture_output=True, text=True)
    assert result.returncode == 0 and "off" in result.stdout
