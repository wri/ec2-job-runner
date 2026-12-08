# ec2-job-runner

Launch an EC2 instance, connect to it, and run long jobs on it, from Windows, WSL or macOS.

- **People sign in with AWS SSO.** No IAM users or access keys.
- **Instances get their permissions from an instance profile** (for example, S3 access to the buckets a job needs).
- **Connect in the same terminal** through Session Manager. No VPN, SSH keys, PuTTY or open ports.
- **Jobs run in screen** (or tmux, or in the background: `--multiplexer tmux|none`), so they keep going if your
  connection drops. Reconnect with `ec2-job connect`.
- **Instances clean up after themselves**: a maximum runtime, and optionally terminate when the job finishes.
- **Pick spot or on-demand and an instance type** from a list with live prices.

Status: early development.

## Install (once)

1. **AWS CLI v2**, signed in with SSO: `aws configure sso`, then `aws sso login --profile <profile>`.
2. **Session Manager plugin** for the AWS CLI:
   [install instructions](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
   (Windows: MSI installer; macOS: `brew install --cask session-manager-plugin`; Ubuntu/WSL: `.deb` package).
3. **uv**: Windows `winget install astral-sh.uv`; macOS/Linux/WSL `curl -LsSf https://astral.sh/uv/install.sh | sh`.
4. **ec2-job-runner**:
   ```
   uv tool install git+https://github.com/wri/ec2-job-runner
   ```
   Update later with `uv tool upgrade ec2-job-runner`.

## Quick start: hello world

```
ec2-job --aws-profile <profile> run hello-world --spot --terminate-when-done
```

This launches a `t3.micro`, connects you to its screen session and prints the instance's AWS identity (its instance
profile's role, not you), then terminates the instance two minutes later. Add `--env S3_TEST_BUCKET=<bucket>` to
also check the role can list a bucket.
Detach with `Ctrl-a d`; the job keeps running.

## Running the carbon flux model

The `carbon-budget` recipe runs [wri/carbon-budget](https://github.com/wri/carbon-budget). At first boot the instance
combines its local NVMe disks into `/mnt/ext` (Docker's data goes there), installs Docker, clones the repo on the
chosen branch (default `master`; change with `--env CARBON_BUDGET_BRANCH=<branch>`) and builds the image. Then
`run-model` runs the model in the container, using the instance profile for S3. Without arguments it opens a shell in
the container.

A quick test that uploads (it preprocesses one tile of tree cover loss from fires, an input to the model):

```
ec2-job run carbon-budget --spot --size small -- \
  run-model python -m data_prep.mp_prep_other_inputs_annual -l 00N_110E -d 20267777 -p tclf -ln "Test run"
```

`-d` replaces the last 8 characters of the output folder, which here is `.../tree_cover_loss_fires/20260317/processed/`,
so the tile lands in `.../tree_cover_loss_fires/20260317/p20267777/`. Compare it with the one in `processed/`.

A two-tile test without uploads:

```
ec2-job run carbon-budget --spot --size small --env CARBON_BUDGET_BRANCH=<branch> -- \
  run-model python -m run_full_model -t std -s all -r -nu -l 00N_000E,00N_010E -ce loss -sp -ln "Two tile test"
```

A full run (on-demand, so it isn't interrupted; replace `-d` with the run's date):

```
ec2-job run carbon-budget --on-demand --size full --env CARBON_BUDGET_BRANCH=<branch> -- \
  run-model python -m run_full_model -t std -s all -l all -r -d 20260302 -ce loss -si -ln "Full model run"
```

Or `ec2-job launch carbon-budget`, then run `run-model` yourself. Everything on the local disks is lost when the
instance terminates, so make sure outputs are uploaded (no `-nu`) before it does. Instances terminate after
`--max-hours` (36 by default).

## Running SOLWEIG-GPU

The `solweig-gpu` recipe runs the SOLWEIG-GPU benchmark (`bench/bench.py` in
[wri/cities-heat-pipeline](https://github.com/wri/cities-heat-pipeline)) on an NVIDIA GPU instance, from AWS's Deep
Learning Base AMI (Ubuntu 24.04 with the NVIDIA driver). The benchmark pins the model,
[wri/SOLWEIG-GPU](https://github.com/wri/SOLWEIG-GPU), to a commit, and its lock (`bench.py.lock`) pins that and
every other package, PyTorch included.

First upload the benchmark as committed, from cities-heat-pipeline (default: its `HEAD`; it refuses uncommitted
changes). It goes to `code/<commit>/` in the recipe's private bucket (`ec2-job-runner-solweig-gpu-<account>-<region>`,
which `ec2-job setup` creates), and `code/latest` then names that commit, with its author, date and subject. It
prints the command to run:

```
export AWS_PROFILE=<your profile>
aws sso login
just bench-upload            # or: just bench-upload <commit>
```

`PIPELINE_COMMIT` picks the commit to run: a full commit, or `latest` (the default), the last one uploaded. With
`latest`, launch shows that commit's author, date and subject and asks you to confirm it (with `--yes` it only shows
them), then gives the instance the commit itself. Instances can read the bucket but write only `package-cache/` and
`measurements/`, so a job can't change the code that others run.

At first boot the instance turns off automatic updates (they can break the driver), downloads the benchmark at that
commit, installs GDAL and uv, builds the locked environment (`uv run --locked`; uv fetches SOLWEIG-GPU at the pinned
commit itself, so there's no checkout), and fails setup unless, in that environment, PyTorch can use and compile for the GPU (`bench.py --check-gpu`). Setup
fails with a clear message if that commit wasn't uploaded. `solweig-bench` runs `bench.py` in the same environment
with the arguments you give it, prints the commits it runs (`PROVENANCE` lines: the cities-heat-pipeline commit, the
lock's SHA-256 and the SOLWEIG-GPU commit from the lock), and uploads each results JSON to
`s3://wri-cities-tcm/benchmarks/solweig-gpu/results/`. It then rebuilds the public report of all runs there
(`index.html` and a page per run in `runs/`), as `bench/publish_report.sh` in cities-heat-pipeline does, and prints
the links. The role can read, write and delete under `benchmarks/solweig-gpu/` (everything there is public). If two
runs finish at the same moment, the report may miss one until the next run.

A quick test (a 400 × 400 px crop of the sample data, 4 hours; the recipe's default command). The instance
terminates when the command finishes (add `--keep-running` to keep it):

```
ec2-job run solweig-gpu --spot --type g4dn.xlarge    # or: --env PIPELINE_COMMIT=<full commit>
```

Setup takes about 5 minutes the first time a lock is used, mostly downloading the Python environment (about 5.7 GB:
PyTorch and NVIDIA's CUDA libraries). To save most of that, setup keeps uv's package cache as a tarball in the
recipe's bucket, one per lock file (its SHA-256), OS, CPU type and Python version. Each instance restores it while apt
runs, and saves it back if there was none, or if uv had to download 500 MB or more. The lock fixes the versions, so
you get the same packages with or without it. If the cache can't be read or written, setup carries on with PyPI.
Objects in the bucket that haven't been written for 90 days expire: a cache, so the next instance saves a fresh one
(to start afresh sooner, delete it), and uploaded code, so run `just bench-upload <commit>` again to benchmark an old
commit:

```
export AWS_PROFILE=<your profile>
aws sso login
aws s3 rm --recursive s3://ec2-job-runner-solweig-gpu-<account>-us-east-1/package-cache/
```

Each setup step checks whether it's already done, logs `SETUP-CHANGED <step>: <why>` when it has to do something,
and `SETUP-STEP <step> <seconds>s` when it ends.

## Commands

| Command | What it does |
|---|---|
| `ec2-job launch RECIPE` | Launch an instance (asks spot or on-demand and the instance type, with prices) and connect |
| `ec2-job run RECIPE [-- COMMAND]` | Same, and run a command (default: the recipe's command) |
| `ec2-job connect [INSTANCE]` | Connect to an instance's job (its screen or tmux session, or a shell) |
| `ec2-job list [--all]` | List your running instances |
| `ec2-job terminate [INSTANCE]` | Terminate an instance |
| `ec2-job recipes` | List the built-in recipes |
| `ec2-job setup RECIPE` | Set up an account for a recipe (admins) |

Useful options for `launch` and `run`: `--spot` / `--on-demand`, `--type`, `--max-hours`,
`--terminate-when-done` / `--keep-running` (the recipe sets the default), `--env KEY=VALUE`, `--multiplexer`,
`--owner`, `--project`, `--no-connect`, `--yes`. Run `ec2-job <command> --help` for all of them.

### Options, defaults and prompts

You don't have to pass any options. For each one, `ec2-job` uses the flag if you gave it. If not, it uses the default
or the only option and prints which flag would change it. Otherwise it asks, listing the default first (for the
instance type, that's the cheapest). `--yes` takes every default and skips the confirmation. It stops with an error
for choices that have no default, such as spot or on-demand.

The AWS profile follows the same rule: `--aws-profile`, else the `AWS_PROFILE` environment variable, else your
`default` profile, else it asks which of your profiles to use.

Before launching, it prints the same command with your choices as flags, so you can rerun it without prompts:

```
To do this again without prompts:
  ec2-job run hello-world --spot --type t3.micro --terminate-when-done
```

Instances are tagged `wri:owner` (your SSO email), `wri:project` (the recipe's, or `--project`), and `Name`.

## Account setup (admins, once per account)

```
ec2-job --aws-profile <admin-profile> setup hello-world
```

Leave out the recipe to pick one from a list.

1. **Network**, shared by all recipes: creates a small VPC with CloudFormation (stack `ec2-job-runner-network`:
   public subnets in each zone, an S3 gateway endpoint, and a security group with no inbound rules), or uses public
   subnets in an existing VPC.
2. **Instance profile** for the recipe: create a role with CloudFormation (stack
   `ec2-job-runner-recipe-<recipe>`, role and instance profile `ec2-job-runner-<recipe>` under the IAM path
   `/ec2-job-runner/`), or pick an existing instance profile. A created role has `AmazonSSMManagedInstanceCore`
   (all hello-world needs) plus the statements in the recipe's `[role]` section (for carbon-budget, S3 access). An
   existing one needs the same; setup checks it with IAM's policy simulator and warns about anything missing. Use
   `--create-instance-profile` or `--instance-profile <name>` to skip the question. If the recipe has a `[bucket]`
   section, the stack also has the recipe's own bucket, which the role can read and write (see Recipes).
3. Saves both to SSM parameters under `/ec2-job-runner/`, which users read. Later runs reuse what's saved; add
   `--reconfigure` to ignore it, choose again and replace it (or `--reconfigure-network` for just the network).
4. **Checks users' access:** asks which SSO permission sets to check (from those assigned to the account; or
   `--permission-set NAME`, repeatable; nothing is saved) and checks each one with IAM's policy simulator: can it
   pass the recipe's role to EC2 (`iam:PassRole`) and do everything else `ec2-job` does? For any that can't pass
   the role, it prints the statement to add to the permission set's inline policy. AWS requires `iam:PassRole` to
   launch an instance with a role; it doesn't let users read or change IAM. For roles setup creates, one statement
   on `role/ec2-job-runner/*` covers every recipe, so it's added once per account. Rerun setup after changing
   the permission set to check again.
5. **Buckets in other accounts:** if the recipe's `[role]` statements name S3 buckets that aren't in this account,
   their bucket policies must let the role in too. Setup asks for AWS CLI profiles in the buckets' accounts (or
   `--bucket-profile PROFILE`, repeatable), reads the bucket policies with them, and checks the role's access with
   IAM's policy simulator. For buckets that don't let the role in, or that no profile could read, it prints the
   statements to add to their bucket policies. For carbon-budget in land-research, `gfw2-data` and `gfw-files` are
   in the WRI management account and need the statements; `gfw-data-lake` (GFW Production) already lets the
   land-research account read it.

To remove a recipe's role, first point the recipe at another instance profile
(`setup <recipe> --instance-profile <name>`), then delete its `ec2-job-runner-recipe-<recipe>` stack. Launches
fail if the saved settings name a role that no longer exists.

## Development

Inside the repo, `uv run` runs the current code with no install:

```
uv run ec2-job --aws-profile <profile> run hello-world --spot --terminate-when-done
```

To use `ec2-job` from any folder, install it as an editable tool, so it's on your PATH and picks up code changes
immediately:

```
git clone https://github.com/wri/ec2-job-runner
uv tool install -e ./ec2-job-runner
```

Rerun with `--reinstall` if dependencies or the command name change. Uninstall with
`uv tool uninstall ec2-job-runner`.

Run the tests and linter from the repo folder:

```
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Recipes

A recipe is a TOML file in [src/ec2_job_runner/recipes](src/ec2_job_runner/recipes).
[hello-world.toml](src/ec2_job_runner/recipes/hello-world.toml) is the template to copy;
[carbon-budget.toml](src/ec2_job_runner/recipes/carbon-budget.toml) shows the rest:

- `[instance] ami_param`: the SSM parameter that holds the machine image ID, e.g. an AWS Deep Learning AMI's
  `/aws/service/deeplearning/ami/...`. Default: the latest Ubuntu 24.04 for `arch`. The image must log in as
  `ubuntu` and use `/dev/sda1` as its root device, like Ubuntu's own images.
- `[variables.NAME]`: settings the setup script or command reads from the environment, with a `label` and a
  `default` (no default means launch asks). Users change them with `--env NAME=VALUE`.
  - `latest = { file = "code/latest", field = "commit" }` (needs `[bucket]`): when the value is `latest`, launch reads
    that file from the recipe's bucket, shows what it names and asks to confirm (with `--yes` or no terminal, it only
    shows it). The job then gets the value itself, so an upload after launch can't change what runs. The file is
    JSON, whose `field` (default `value`) is the value and whose other fields describe it (for a commit: its author,
    date and subject), or a single value as text. Users need to be able to read it (`s3:GetObject`).
- `[setup] script_file`: a setup script next to the TOML file, run as root at first boot with the job's environment.
- `[run] default_command`: what `ec2-job run` runs when no command is given after `--`.
- `[run] terminate_when_done = true`: terminate the instance when the command finishes unless the user adds
  `--keep-running` (default `false`: keep it unless they add `--terminate-when-done`).
- `[[role.statements]]`: IAM statements for the role setup creates.
- `[bucket]`: give the recipe its own S3 bucket, `ec2-job-runner-<recipe>-<account>-<region>`, created with the role
  (so only with `--create-instance-profile`). It blocks public access, is encrypted, is tagged with `wri:owner` and the
  recipe's `wri:project`, and deletes unfinished uploads after a day. The role can read anything in it, and jobs see
  its name in `EC2_JOB_RUNNER_BUCKET`. Empty the bucket before deleting the stack, or CloudFormation can't delete it.
  - `expire_days = N` deletes objects N days after they were last written.
  - `list_prefixes = ["a/", ...]` lets the role list those prefixes (and so get "not found" rather than "access
    denied" for missing objects there).
  - `write_prefixes = ["a/", ...]` lets the role write only under those prefixes, so jobs can't change what's
    elsewhere (code that people upload, say). Without it, the role can write anywhere in the bucket.
