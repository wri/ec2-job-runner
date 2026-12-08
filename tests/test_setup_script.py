"""Runs solweig-gpu-setup.sh for real (bash -euxo pipefail, as at first boot) against stub commands and empty folders:
a fresh instance, the same instance again, a new benchmark commit, and commits that can't be used. Then runs the
solweig-bench it installs."""

import re
import shutil
import subprocess

import pytest

from ec2_job_runner.recipe import load_recipe

COMMIT_1, COMMIT_2, COMMIT_LATEST = "1" * 40, "2" * 40, "3" * 40
# Every command the stubs run is logged to $CALLS, one line each.
STUBS = {
    "sudo": '[ "$1" = -iu ] && shift 2\nexec "$@"',  # as_ubuntu: same user and HOME here
    "install": 'while getopts m:o:g: o; do [ "$o" = m ] && mode=$OPTARG; done\nshift $((OPTIND - 1))\n'
    'cp "$1" "$2" && chmod "$mode" "$2"',
    "chown": "exit 0",
    "dpkg-query": 'case "$*" in *Status-Abbrev*) echo "ii nvidia-driver-570" ;;\n'
    '*) shift 2; for p; do echo "install ok installed $p"; done ;; esac',
    # uv's installer: puts the uv stub in ~/.local/bin.
    "curl": 'echo \'mkdir -p "$HOME/.local/bin" && cp "$STUBS/uv-stub" "$HOME/.local/bin/uv"\'',
    # uv: building the environments installs packages into a cached environment; bench.py writes a results JSON;
    # report.py writes a page for each results JSON.
    "uv-stub": 'echo "uv $*" >> "$CALLS"\n'
    'case "$*" in\n'
    '--version) echo "uv 0.11.6" ;;\n'
    "*--help*|*--check-gpu*|sync*) d=$HOME/.cache/uv/environments-v2/bench/lib/python3.12/site-packages\n"
    '  mkdir -p "$d/torch-2.15.0.dist-info" "$d/numpy-2.5.5.dist-info" ;;\n'
    '*report.py*) site=${@: -1}; mkdir -p "$site/runs"; echo index > "$site/index.html"\n'
    '  for f in "${@: -2:1}"/results/*.json; do echo page > "$site/runs/$(basename "$f" .json).html"; done ;;\n'
    '*bench.py*) sleep 0.1; mkdir -p bench_runs/results; echo "{}" > bench_runs/results/20261204T000000Z_test.json\n'
    '  exit "${BENCH_STATUS:-0}" ;;\n'
    "esac",
    # S3: no package cache; code/latest holds $LATEST; every commit's code is there unless $MISSING; uploads work.
    # The report's results/ holds an older run plus the results in ~/bench_runs; a recursive upload logs its files.
    "aws": 'echo "aws $*" >> "$CALLS"\n'
    '[ "$2" = ls ] && exit 1\n'
    'if [ "$2" = sync ]; then mkdir -p "$5"; case "$4" in */results/) echo "{}" > "$5/20261101T000000Z_old.json"\n'
    '  cp "$HOME"/bench_runs/results/*.json "$5/" ;; esac; exit 0; fi\n'
    'case "$*" in *--recursive*)\n'
    '  (cd "${@: -2:1}" && find . -type f | sort | sed "s|^|uploaded |") >> "$CALLS" ;; esac\n'
    "src=${@: -2:1}; dest=${@: -1}\n"
    'case "$src" in\n'
    '*/code/latest) echo "$LATEST" ;;\n'
    '*/code/*) [ -n "${MISSING:-}" ] && exit 1; c=${src%/*}; c=${c##*/}\n'
    '  printf \'[[package]]\\nname = "solweig-gpu"\\n'
    'source = { git = "https://github.com/wri/SOLWEIG-GPU?rev=%s#%s" }\\n\' "$c" "$c" > "$dest" ;;\n'
    "esac\nexit 0",
    "gdal-config": "echo 3.8.4",
    "systemctl": "exit 0",
    "apt-mark": "exit 0",
    "apt-get": "exit 0",
    "nvidia-smi": "exit 0",
}
STEPS = [
    "driver",
    "code",
    "package-cache-start",
    "apt",
    "uv",
    "scripts",
    "package-cache-wait",
    "python-env",
    "gpu-check",
    "package-cache-save",
]


@pytest.fixture
def instance(tmp_path):
    """A fake instance: run(pipeline_commit, **env) runs setup on it and returns (exit code, output)."""
    stubs, home, bin_dir, done, logs = (tmp_path / d for d in ("stubs", "home", "bin", "done", "log"))
    for d in (stubs, home, bin_dir, done, logs):
        d.mkdir()
    for name, body in STUBS.items():
        (stubs / name).write_text(f"#!/bin/bash\n{body}\n")
        (stubs / name).chmod(0o755)
    script = load_recipe("solweig-gpu").setup_script
    for real, fake in (
        ("/home/ubuntu", home),
        ("/usr/local/bin", bin_dir),
        ("/var/lib/solweig-gpu-setup", done),
        ("/var/log", logs),
    ):
        script = script.replace(real, str(fake))
    path = tmp_path / "setup.sh"
    path.write_text(script)
    calls = tmp_path / "calls"
    env = {
        "PATH": f"{stubs}:{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",  # sha256sum is in /sbin on macOS
        "HOME": str(home),
        "STUBS": str(stubs),
        "CALLS": str(calls),
        "LATEST": COMMIT_LATEST,
        "EC2_JOB_RUNNER_BUCKET": "bucket",
    }

    class Instance:
        def run(self, pipeline_commit: str, **extra: str) -> tuple[int, str]:
            calls.write_text("")
            result = subprocess.run(
                ["bash", "-euxo", "pipefail", str(path)],
                env={**env, "PIPELINE_COMMIT": pipeline_commit, **extra},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
            return result.returncode, result.stdout + result.stderr

        def setup(self, pipeline_commit: str) -> str:
            code, output = self.run(pipeline_commit)
            assert code == 0, output[-3000:]
            assert re.findall(r"^SETUP-STEP (\S+) \d+s$", output, re.M) == STEPS
            return output

        def calls(self) -> list[str]:
            return calls.read_text().splitlines()

    inst = Instance()
    inst.home, inst.bin_dir, inst.env = home, bin_dir, env
    return inst


def changed(output: str) -> list[str]:
    return re.findall(r"^SETUP-CHANGED ([\w-]+):", output, re.M)


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_setup_script_fresh_then_unchanged_then_new_commit(instance):
    # A fresh instance: no code, no uv cache, no markers. Every step does its work.
    fresh = instance.setup(COMMIT_1)
    assert changed(fresh) == ["code", "scripts", "apt", "uv", "uv", "scripts", "python-env"]
    assert (instance.home / "bench" / "COMMIT").read_text() == COMMIT_1 + "\n"
    assert all((instance.home / "bench" / f).is_file() for f in ("bench.py", "bench.py.lock", "report.py"))
    # The cache is keyed on the lock, and nothing was restored, so it's saved.
    assert re.search(r"Package cache: none yet at s3://bucket/package-cache/uv-cache-.*-lock-[0-9a-f]{16}\.tar", fresh)
    assert "installed 2 packages: numpy-2.5.5.dist-info torch-2.15.0.dist-info" in fresh
    # Every uv run uses the lock as it is; the GPU check runs in the job's own environment.
    uv_calls = [c for c in instance.calls() if c.startswith("uv ")]
    assert uv_calls and all("--locked" in c for c in uv_calls)
    assert "uv run --locked --with gdal==3.8.4 bench.py --check-gpu" in uv_calls
    # Again on the same disk: nothing to do.
    again = instance.setup(COMMIT_1)
    assert changed(again) == []
    assert "exists already" in again
    # Another commit: only the code changes (the stub's packages are the same).
    assert re.findall(r"^SETUP-CHANGED .*$", instance.setup(COMMIT_2), re.M) == [
        f"SETUP-CHANGED code: downloading cities-heat-pipeline 2222222 from s3://bucket/code/{COMMIT_2}/"
    ]
    # latest: the commit in code/latest, as just bench-upload writes it (JSON) or as just the commit.
    assert f"cities-heat-pipeline {COMMIT_LATEST}" in instance.setup("latest")
    instance.env["LATEST"] = f'{{"commit": "{COMMIT_1}", "author": "Jane Doe", "subject": "Fix it"}}'
    assert f"cities-heat-pipeline {COMMIT_1}" in instance.setup("latest")


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize(
    ("commit", "extra", "message"),
    [
        (COMMIT_2, {"MISSING": "1"}, "was that commit uploaded? (just bench-upload " + COMMIT_2),
        ("main", {}, "PIPELINE_COMMIT must be a full 40-character commit or latest, not 'main'"),
        ("2222222", {}, "PIPELINE_COMMIT must be a full 40-character commit"),
        (COMMIT_2, {"EC2_JOB_RUNNER_BUCKET": ""}, "no recipe bucket"),
    ],
)
def test_setup_script_fails_clearly_without_the_code(instance, commit, extra, message):
    code, output = instance.run(commit, **extra)
    assert code != 0
    assert "SETUP ERROR: " in output and message in output
    assert not (instance.home / "bench").exists()


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("bench_status", [0, 1])
def test_solweig_bench_runs_locked_and_uploads_results_and_page(instance, bench_status):
    instance.setup(COMMIT_1)
    calls_file = instance.env["CALLS"]
    open(calls_file, "w").close()
    result = subprocess.run(
        [str(instance.bin_dir / "solweig-bench"), "--download", "--crop", "400"],
        env={
            **instance.env,
            "PATH": f"{instance.home}/.local/bin:{instance.env['PATH']}",
            "BENCH_STATUS": str(bench_status),
        },
        cwd=instance.home,
        capture_output=True,
        text=True,
    )
    assert result.returncode == bench_status, result.stdout + result.stderr
    out = result.stdout
    # Provenance: the benchmark's commit, its lock and the model's commit from the lock.
    assert f"PROVENANCE cities-heat-pipeline {COMMIT_1}" in out
    assert re.search(r"^PROVENANCE bench.py.lock sha256 [0-9a-f]{64}$", out, re.M)
    assert f"PROVENANCE solweig-gpu {COMMIT_1} (https://github.com/wri/SOLWEIG-GPU)" in out
    calls = open(calls_file).read().splitlines()
    home = instance.home
    assert f"uv run --locked --with gdal==3.8.4 {home}/bench/bench.py --download --crop 400" in calls
    # The results JSON goes to results/; then the whole report is rebuilt from every run's results (an older run's
    # too) and uploaded: index.html and a page per run in runs/.
    report = "s3://wri-cities-tcm/benchmarks/solweig-gpu/"
    uploads = [c.split()[-2:] for c in calls if c.startswith("aws s3 cp")]
    assert [(src.rsplit("/", 1)[-1], dest) for src, dest in uploads] == [
        ("20261204T000000Z_test.json", report + "results/"),
        ("", report),
    ]
    assert any("text/html" in c and "--recursive" in c for c in calls)
    assert [c for c in calls if c.startswith("uploaded ")] == [
        "uploaded ./index.html",
        "uploaded ./runs/20261101T000000Z_old.html",
        "uploaded ./runs/20261204T000000Z_test.html",
    ]
    assert "uv run --locked --quiet " in "\n".join(calls)
    url = "https://wri-cities-tcm.s3.amazonaws.com/benchmarks/solweig-gpu/"
    assert f"Run page: {url}runs/20261204T000000Z_test.html" in out
    assert f"All runs: {url}index.html" in out
