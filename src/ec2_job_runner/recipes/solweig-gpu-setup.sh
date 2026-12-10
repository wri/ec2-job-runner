# SOLWEIG-GPU instance setup. Runs as root at first boot (with bash -euxo pipefail), after the shared setup.
# Reads SOLWEIG_REF (a recipe variable; change it with --env SOLWEIG_REF=<branch or commit>).
# The Deep Learning AMI has the NVIDIA driver; PyTorch from PyPI brings its own CUDA libraries.

REPO_URL=https://github.com/wri/SOLWEIG-GPU.git
REPO_DIR=/home/ubuntu/SOLWEIG-GPU
APT="apt-get -y -o DPkg::Lock::Timeout=600"   # first boot: unattended-upgrades may hold the lock for a while
export DEBIAN_FRONTEND=noninteractive

# 1. Keep automatic updates from replacing the NVIDIA driver's libraries under the loaded kernel module, which breaks
# the GPU ("Driver/library version mismatch"; happened on the Nairobi run). Then check the GPU.
systemctl disable --now unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer || true
dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' | awk '$1 == "ii" && $2 ~ /nvidia/ {print $2}' |
  xargs -r apt-mark hold
nvidia-smi

# 2. GDAL (the Python bindings are built against the system library), a compiler, git and uv.
$APT update
$APT install gdal-bin libgdal-dev build-essential git
sudo -iu ubuntu bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
# GDAL's Python bindings for Ubuntu's GDAL 3.8 only include gdal_array (which SOLWEIG uses) if numpy is installed
# when they're built, and their source package doesn't ask for it, so uv adds it.
sudo -iu ubuntu bash -c 'mkdir -p ~/.config/uv && printf "[extra-build-dependencies]\ngdal = [\"numpy\"]\n" > ~/.config/uv/uv.toml'

# 3. The code, at the chosen branch or commit.
sudo -iu ubuntu git clone --quiet "$REPO_URL" "$REPO_DIR"
sudo -iu ubuntu git -C "$REPO_DIR" checkout --quiet "$SOLWEIG_REF"
sudo -iu ubuntu git -C "$REPO_DIR" log -1 --format='Checked out %h: %s'

# 4. solweig-bench: runs bench/bench.py, then uploads the results JSON it wrote.
cat > /usr/local/bin/solweig-bench <<'EOF'
#!/bin/bash
# Runs SOLWEIG-GPU's benchmark (~/SOLWEIG-GPU/bench/bench.py; see bench/README.md there for the options) and uploads
# each results JSON it writes to S3.
set -uo pipefail
RESULTS_S3=s3://wri-cities-tcm/benchmarks/solweig-gpu/results/
cd "$HOME/SOLWEIG-GPU" || exit 1
started=$(mktemp)
"$HOME/.local/bin/uv" run --with "gdal==$(gdal-config --version)" bench/bench.py "$@"
status=$?
find bench_runs/results -name '*.json' -newer "$started" 2>/dev/null | while read -r f; do
  aws s3 cp --no-progress "$f" "$RESULTS_S3" || echo "Upload failed; the results are still in $PWD/$f"
done
exit $status
EOF
chmod 755 /usr/local/bin/solweig-bench

# 5. Build the Python environment now, and fail setup unless PyTorch can use the GPU and compile for it (torch.compile
# needs working CUDA headers; without them SOLWEIG falls back to slow code).
sudo -iu ubuntu bash -euxo pipefail <<'EOF'
cd ~/SOLWEIG-GPU
gdal="gdal==$(gdal-config --version)"
~/.local/bin/uv run --with "$gdal" bench/bench.py --help >/dev/null
~/.local/bin/uv run --no-project --with "$gdal" --with-editable . python - <<'PY'
from osgeo import gdal_array  # noqa: F401  (missing if GDAL's bindings were built without numpy)
import torch
print("torch", torch.__version__, "CUDA", torch.version.cuda)
assert torch.cuda.is_available(), "PyTorch can't use the GPU"
print("GPU:", torch.cuda.get_device_name(0))
print(torch.compile(lambda x: x * 2 + 1)(torch.ones(3, device="cuda")))
PY
EOF
