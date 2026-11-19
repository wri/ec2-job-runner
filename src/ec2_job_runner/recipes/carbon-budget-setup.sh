# carbon-budget instance setup. Runs as root at first boot (with bash -euxo pipefail), after the shared setup.
# Reads CARBON_BUDGET_BRANCH (a recipe variable; change it with --env CARBON_BUDGET_BRANCH=...).

REPO_URL=https://github.com/wri/carbon-budget.git
REPO_DIR=/home/ubuntu/carbon-budget
IMAGE=gfw/carbon-budget
APT="apt-get -y -o DPkg::Lock::Timeout=600"   # first boot: unattended-upgrades may hold the lock for a while
export DEBIAN_FRONTEND=noninteractive

# 1. Combine the instance's local NVMe disks (instance store) into /mnt/ext: RAID 0 if there's more than one.
# The same disk can have several links, so resolve and dedupe them. Everything here is lost when the instance stops.
mapfile -t disks < <(
  for link in /dev/disk/by-id/nvme-Amazon_EC2_NVMe_Instance_Storage_*; do
    [ -e "$link" ] && readlink -f "$link"
  done | grep -Ev 'p[0-9]+$' | sort -u || true
)
mkdir -p /mnt/ext
if [ "${#disks[@]}" -eq 0 ]; then
  echo "WARNING: no local disks, so Docker and the model's data go on the small root volume." \
    "Use an instance type with local disks (the d in r5d) for real runs."
else
  device=${disks[0]}
  if [ "${#disks[@]}" -gt 1 ]; then
    command -v mdadm >/dev/null || $APT install mdadm
    mdadm --create /dev/md0 --run --level=0 --raid-devices="${#disks[@]}" "${disks[@]}"
    device=/dev/md0
  fi
  mkfs.ext4 -F -m 0 -E nodiscard "$device"
  mount -o noatime "$device" /mnt/ext
fi
lsblk
df -h /mnt/ext

# 2. Docker, with its data (images and containers, so the model's working files too) on /mnt/ext.
mkdir -p /etc/docker /mnt/ext/docker
echo '{"data-root": "/mnt/ext/docker"}' > /etc/docker/daemon.json
$APT update
$APT install docker.io docker-buildx git
systemctl enable --now docker

# 3. The model's code, on the chosen branch.
sudo -u ubuntu git clone --branch "$CARBON_BUDGET_BRANCH" "$REPO_URL" "$REPO_DIR"
sudo -u ubuntu git -C "$REPO_DIR" log -1 --format='Checked out %h: %s'

# 4. run-model: builds the image and runs the container with the instance profile's credentials.
cat > /usr/local/bin/run-model <<'EOF'
#!/bin/bash
# Builds the carbon-budget image from ~/carbon-budget (quick when nothing changed) and runs it.
#   run-model                                  a shell in the container
#   run-model python -m run_full_model ...     runs that command in the container
#
# Credentials: the model's check_aws_creds() only checks that AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY exist,
# and turns uploads off if they don't. Passing them empty keeps uploads on, and the AWS CLI in the container skips
# empty keys and uses the instance profile (IMDSv2 with a hop limit of 2 lets the container reach it).
set -eo pipefail
echo "Building the gfw/carbon-budget image from ~/carbon-budget (quick unless the code changed)..."
sudo docker build -q -t gfw/carbon-budget "$HOME/carbon-budget" >/dev/null
tty=()
[ -t 0 ] && tty=(-it)
command=()
[ $# -gt 0 ] && command=(-c "$(printf '%q ' "$@")")   # the image's entrypoint is bash
exec sudo docker run --rm "${tty[@]}" -e AWS_ACCESS_KEY_ID= -e AWS_SECRET_ACCESS_KEY= gfw/carbon-budget \
  "${command[@]}"
EOF
chmod 755 /usr/local/bin/run-model

# 5. Build the image now, so it's ready when the job starts (and a broken build shows up as a setup failure).
docker build -t "$IMAGE" "$REPO_DIR"
