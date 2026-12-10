# SOLWEIG-GPU benchmark instance setup. Runs as root at first boot (with bash -euxo pipefail), after the shared setup.
# Reads PIPELINE_COMMIT (a recipe variable: the wri/cities-heat-pipeline commit whose benchmark to run, or "latest";
# change it with --env PIPELINE_COMMIT=<full commit>) and EC2_JOB_RUNNER_BUCKET (the recipe's own bucket, which holds
# the benchmark code that cities-heat-pipeline's `just bench-upload` puts in code/<commit>/, and the package cache).
# The benchmark (bench/bench.py there) pins solweig-gpu to a commit of wri/SOLWEIG-GPU, and its lock (bench.py.lock)
# pins that and every other package, so uv fetches the model itself: there's no SOLWEIG-GPU checkout here.
# The Deep Learning AMI has the NVIDIA driver; PyTorch from PyPI brings its own CUDA libraries.
#
# Each step checks first whether it's already done, so the same script sets up a fresh Deep Learning AMI (it does
# everything), an instance with the package cache (it restores the cache, then does the rest) and an instance that's
# already set up (it does almost nothing). A step that had to do something logs "SETUP-CHANGED <step>: <why>".
# Every step logs "SETUP-STEP <step> <seconds>s".

CODE_DIR=/home/ubuntu/bench
CODE_FILES="bench.py bench.py.lock report.py report.py.lock"
APT_PACKAGES="gdal-bin libgdal-dev build-essential git"  # git: uv fetches solweig-gpu from GitHub
DONE=/var/lib/solweig-gpu-setup  # what the steps did, for "already done?" checks; built images keep it
APT="apt-get -y -o DPkg::Lock::Timeout=600"   # first boot: unattended-upgrades may hold the lock for a while
export DEBIAN_FRONTEND=noninteractive
mkdir -p "$DONE"

changed() { echo "SETUP-CHANGED $1: $2"; }
fail() { echo "SETUP ERROR: $*" >&2; exit 1; }
t=$SECONDS
step() { echo "SETUP-STEP $1 $((SECONDS - t))s"; t=$SECONDS; }
as_ubuntu() { sudo -iu ubuntu "$@"; }
# install_file STEP PATH MODE [OWNER] < content: installs the file if it's missing or different.
install_file() {
  local new
  new=$(mktemp)
  cat > "$new"
  if ! cmp -s "$new" "$2"; then
    changed "$1" "$2 is new or changed"
    install -m "$3" -o "${4:-root}" -g "${4:-root}" "$new" "$2"
  fi
  rm -f "$new"
}

# 1. Keep automatic updates from replacing the NVIDIA driver's libraries under the loaded kernel module, which breaks
# the GPU ("Driver/library version mismatch"; happened on the Nairobi run). Then check the GPU.
systemctl disable --now unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer || true
dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' | awk '$1 == "ii" && $2 ~ /nvidia/ {print $2}' |
  xargs -r apt-mark hold
nvidia-smi
step driver

# 2. The benchmark code, as committed: s3://$EC2_JOB_RUNNER_BUCKET/code/<commit>/{bench.py,report.py} and their locks.
# Launch normally passes the commit itself (it looks "latest" up and asks to confirm it). PIPELINE_COMMIT=latest
# here still takes the commit in code/latest (JSON with "commit", or just the commit), the last one uploaded.
[ -n "${EC2_JOB_RUNNER_BUCKET:-}" ] ||
  fail "no recipe bucket (EC2_JOB_RUNNER_BUCKET), so no benchmark code: an admin reruns ec2-job setup solweig-gpu"
code_url=s3://$EC2_JOB_RUNNER_BUCKET/code
commit=${PIPELINE_COMMIT:-latest}
if [ "$commit" = latest ]; then
  latest=$(aws s3 cp --only-show-errors "$code_url/latest" -) ||
    fail "can't read $code_url/latest: upload the benchmark first (just bench-upload, in cities-heat-pipeline)"
  commit=$(python3 -c 'import json, sys
text = sys.argv[1]
try:
    print(json.loads(text)["commit"])
except Exception:
    print(text.strip())' "$latest")
fi
[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "PIPELINE_COMMIT must be a full 40-character commit or latest, not '$commit'"
have=$(cat "$CODE_DIR/COMMIT" 2>/dev/null || true)
for f in $CODE_FILES; do [ -f "$CODE_DIR/$f" ] || have=; done
if [ "$have" != "$commit" ]; then
  changed code "downloading cities-heat-pipeline ${commit:0:7} from $code_url/$commit/"
  new=$(mktemp -d)
  for f in $CODE_FILES; do
    # A missing object reads as 403 (the role can't list code/), so say what's likely.
    aws s3 cp --only-show-errors "$code_url/$commit/$f" "$new/$f" ||
      fail "can't read $code_url/$commit/$f: was that commit uploaded? (just bench-upload $commit, in cities-heat-pipeline)"
  done
  echo "$commit" > "$new/COMMIT"
  rm -rf "$CODE_DIR"
  mv "$new" "$CODE_DIR"
  chmod 755 "$CODE_DIR"
  chown -R ubuntu:ubuntu "$CODE_DIR"
fi
# The package cache is keyed on the lock, so a new lock starts a new cache.
lock_hash=$(sha256sum "$CODE_DIR/bench.py.lock" | cut -c1-16)
echo "Benchmark code: cities-heat-pipeline $commit, bench.py.lock sha256 $lock_hash..."
step code

# 3. Start restoring the Python packages from S3 while the next steps run: about 5.7 GB, mostly PyTorch and NVIDIA's
# CUDA libraries, which take 2-9 minutes to download from PyPI. They're uv's cache: uv installs exactly what the lock
# says with or without it, and anything missing comes from PyPI.
install_file scripts /usr/local/bin/solweig-package-cache 755 <<'EOF'
#!/bin/bash
# Keeps uv's cache as a tarball in S3, one per lock file, OS, CPU and Python version. Run as ubuntu. Never fails:
# without the cache, uv downloads from PyPI as usual. To start afresh, delete the tarball; the next instance saves a
# new one.
#   solweig-package-cache restore S3_PREFIX LOCK_HASH   before uv first runs (only into an empty cache)
#   solweig-package-cache save S3_PREFIX LOCK_HASH      after: uploads the cache if uv added 500 MB or more to it
set -uo pipefail
[ -n "${2:-}" ] || { echo "Package cache: off (no bucket; an admin reruns ec2-job setup)"; exit 0; }
key="$(. /etc/os-release 2>/dev/null; echo "${ID:-linux}${VERSION_ID:-}")-$(uname -m)-py$(python3 -c \
  'import sys; print("%d.%d" % sys.version_info[:2])')-lock-${3:-none}"
url=$2/uv-cache-$key.tar.gz
cache=$HOME/.cache/uv
baseline=$HOME/.cache/uv-baseline-mb  # the cache's size before uv ran
mb() { du -sm "$cache" 2>/dev/null | cut -f1; }
case "$1" in
restore)
  if [ -e "$cache" ]; then
    echo "Package cache: $cache exists already, so not restoring"
  else
    # Into another folder first, so a failed download can't leave uv a half-restored cache.
    rm -rf "$cache.part" && mkdir -p "$cache.part"
    if ! aws s3 ls "$url" >/dev/null 2>&1; then
      rm -rf "$cache.part"
      echo "Package cache: none yet at $url (or it can't be read); uv downloads from PyPI"
    elif aws s3 cp --no-progress "$url" - | tar -xz -C "$cache.part"; then
      mv "$cache.part" "$cache"
      echo "Package cache: restored $(mb) MB from $url in ${SECONDS}s ($(date -u +%T))"
    else
      rm -rf "$cache.part"
      echo "Package cache: none restored from $url (${SECONDS}s); uv downloads from PyPI"
    fi
  fi
  mb > "$baseline" ;;
save)
  before=$(cat "$baseline" 2>/dev/null)
  after=$(mb)
  [ $((${after:-0} - ${before:-0})) -lt 500 ] && { echo "Package cache: up to date (${after:-0} MB)"; exit 0; }
  tarball=$(mktemp)
  if tar -c -C "$cache" . | gzip -1 > "$tarball" && aws s3 cp --no-progress "$tarball" "$url"; then
    echo "Package cache: saved $after MB ($(du -m "$tarball" | cut -f1) MB compressed) to $url in ${SECONDS}s"
  else
    echo "Package cache: couldn't save it to $url"
  fi
  rm -f "$tarball" ;;
*) echo "Usage: solweig-package-cache restore|save S3_PREFIX LOCK_HASH" >&2 ;;
esac
exit 0
EOF
package_cache_url=s3://$EC2_JOB_RUNNER_BUCKET/package-cache
as_ubuntu solweig-package-cache restore "$package_cache_url" "$lock_hash" > /var/log/ec2-job-runner-package-cache.log 2>&1 &
package_cache=$!
step package-cache-start

# 4. GDAL (the Python bindings are built against the system library), a compiler and git.
missing=$(dpkg-query -W -f='${Status} ${Package}\n' $APT_PACKAGES 2>&1 | grep -v '^install ok installed ' || true)
if [ "$(cat "$DONE/apt" 2>/dev/null)" != "$APT_PACKAGES" ] || [ -n "$missing" ]; then
  changed apt "installing $APT_PACKAGES${missing:+ (missing: $(echo $missing))}"
  $APT update
  $APT install $APT_PACKAGES
  echo "$APT_PACKAGES" > "$DONE/apt"
fi
step apt

# 5. uv. GDAL's Python bindings for Ubuntu's GDAL 3.8 only include gdal_array (which SOLWEIG uses) if numpy is
# installed when they're built, and their source package doesn't ask for it, so uv adds it.
if [ ! -x /home/ubuntu/.local/bin/uv ]; then
  changed uv "installing uv"
  as_ubuntu bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi
as_ubuntu mkdir -p /home/ubuntu/.config/uv
printf '[extra-build-dependencies]\ngdal = ["numpy"]\n' | install_file uv /home/ubuntu/.config/uv/uv.toml 644 ubuntu
step uv

# 6. solweig-bench: runs bench.py, uploads the results JSON it wrote, and rebuilds the public report with it.
install_file scripts /usr/local/bin/solweig-bench 755 <<'EOF'
#!/bin/bash
# Runs the SOLWEIG-GPU benchmark of wri/cities-heat-pipeline (~/bench/bench.py, as committed at ~/bench/COMMIT; see
# bench/README.md there for the options) with exactly the packages in its lock, uploads each results JSON it writes
# to S3, then rebuilds the report of all runs there (index.html and every run's page), as bench/publish_report.sh in
# cities-heat-pipeline does.
set -uo pipefail
S3=s3://wri-cities-tcm/benchmarks/solweig-gpu
URL=https://wri-cities-tcm.s3.amazonaws.com/benchmarks/solweig-gpu
code=$HOME/bench
uv=$HOME/.local/bin/uv
gdal="gdal==$(gdal-config --version)"  # GDAL's bindings must match the system library, so they're not in the lock
PIPELINE_COMMIT=$(cat "$code/COMMIT") || exit 1
export PIPELINE_COMMIT  # bench.py records it in the results
solweig=$(awk '/^name = "solweig-gpu"$/ {p = 1} p && /^source = / {print; exit}' "$code/bench.py.lock" |
  sed 's/.*git = "\([^"]*\)".*/\1/')
echo "PROVENANCE cities-heat-pipeline $PIPELINE_COMMIT"
echo "PROVENANCE bench.py.lock sha256 $(sha256sum "$code/bench.py.lock" | cut -d' ' -f1)"
echo "PROVENANCE solweig-gpu ${solweig##*#} (${solweig%%\?*})"
echo "PROVENANCE $("$uv" --version), $gdal"
mkdir -p "$HOME/bench_runs" && cd "$HOME" || exit 1
started=$(mktemp)
"$uv" run --locked --with "$gdal" "$code/bench.py" "$@"
status=$?
uploaded=()
while read -r f; do
  if aws s3 cp --no-progress --content-type application/json "$f" "$S3/results/"; then
    uploaded+=("$(basename "$f" .json)")
  else
    echo "Upload failed; the results are still in $HOME/$f"
  fi
done < <(find bench_runs/results -name '*.json' -newer "$started" 2>/dev/null)
rm -f "$started"
if [ ${#uploaded[@]} -gt 0 ]; then
  # The whole report, from every run's results and the findings notes. Runs that finish at the same time may each
  # miss the other's; the next run (or bench/publish_report.sh) puts it right.
  report=$(mktemp -d)
  if aws s3 sync --only-show-errors "$S3/results/" "$report/src/results/" --exclude '*' --include '*.json' &&
    aws s3 sync --only-show-errors "$S3/findings/" "$report/src/findings/" --exclude '*' --include '*.md' &&
    "$uv" run --locked --quiet "$code/report.py" "$report/src" "$report/site" >/dev/null &&
    aws s3 cp --only-show-errors --recursive --content-type 'text/html; charset=utf-8' "$report/site/" "$S3/"; then
    for name in "${uploaded[@]}"; do echo "Run page: $URL/runs/${name// /%20}.html"; done
    echo "All runs: $URL/index.html"
  else
    echo "Couldn't rebuild the report (the results JSON is uploaded): run bench/publish_report.sh in cities-heat-pipeline"
  fi
  rm -rf "$report"
fi
exit "$status"
EOF
step scripts

# 7. The Python environments, exactly as locked (uv's own check is quick when nothing changed), once the package
# cache is in. --with adds GDAL's bindings for the system library on top (built once, then cached).
wait "$package_cache" || true
cat /var/log/ec2-job-runner-package-cache.log
step package-cache-wait
# The packages in uv's cached environments. A fresh instance has none (and no folder yet).
installed() {
  local envs=/home/ubuntu/.cache/uv/environments-v2
  [ -d "$envs" ] || return 0
  find "$envs" -maxdepth 5 -name '*.dist-info' | sed 's|.*/||' | sort -u
}
packages_before=$(installed)
as_ubuntu bash -euxo pipefail <<'EOF'
cd ~/bench
~/.local/bin/uv run --locked --with "gdal==$(gdal-config --version)" bench.py --help >/dev/null
~/.local/bin/uv sync --locked --script report.py
EOF
new_packages=$(comm -13 <(echo "$packages_before") <(installed))
[ -z "$new_packages" ] ||
  changed python-env "installed $(grep -c . <<< "$new_packages") packages: $(echo $new_packages | cut -c1-400)"
step python-env

# 8. Fail setup unless, in the job's own environment, GDAL's bindings have gdal_array, solweig_gpu imports, and
# PyTorch can use the GPU and compile for it (torch.compile needs working CUDA headers; without them SOLWEIG falls
# back to slow code).
as_ubuntu bash -euxo pipefail <<'EOF'
cd ~/bench
~/.local/bin/uv run --locked --with "gdal==$(gdal-config --version)" bench.py --check-gpu
EOF
step gpu-check

# 9. Save the package cache for the next instance, if uv had to download a lot.
as_ubuntu solweig-package-cache save "$package_cache_url" "$lock_hash"
step package-cache-save
