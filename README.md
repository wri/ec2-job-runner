# ec2-job-runner

Launch an EC2 instance, connect to it, and run long jobs on it, from Windows, WSL or macOS.

- **People sign in with AWS SSO.** No IAM users or access keys.
- **Instances get their permissions from an instance profile** (for example, S3 access to the buckets a job needs).
- **Connect in the same terminal** through Session Manager. No VPN, SSH keys, PuTTY or open ports.
- **Jobs run in tmux**, so they keep going if your connection drops. Reconnect with `ec2-job connect`.
- **Instances clean up after themselves**: a maximum runtime, and optionally terminate when the job finishes.
- **Pick spot or on-demand and an instance type** from a list with live prices.

Status: early development. See [PLAN.md](PLAN.md).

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

This launches a `t3.micro`, connects you to its tmux session, prints the instance's AWS identity (its instance
profile's role, not you) and lists an S3 bucket, then terminates the instance two minutes later.
Detach with `Ctrl-b d`; the job keeps running.

## Commands

| Command | What it does |
|---|---|
| `ec2-job launch PROFILE` | Launch an instance (asks spot or on-demand and the instance type, with prices) and connect |
| `ec2-job run PROFILE [-- COMMAND]` | Same, and run a command in tmux (default: the profile's command) |
| `ec2-job connect [INSTANCE]` | Connect to an instance's tmux session |
| `ec2-job list [--all]` | List your running instances |
| `ec2-job terminate [INSTANCE]` | Terminate an instance |
| `ec2-job profiles` | List the built-in job profiles |
| `ec2-job setup PROFILE` | Set up an account for a profile (admins) |

Useful options for `launch` and `run`: `--spot` / `--on-demand`, `--type`, `--max-hours`, `--terminate-when-done`,
`--env KEY=VALUE`, `--owner`, `--project`, `--no-connect`, `--yes`. Run `ec2-job <command> --help` for all of them.

Instances are tagged `wri:owner` (your SSO email), `wri:project` (the profile's, or `--project`), and `Name`.

## Account setup (admins, once per account)

```
ec2-job --aws-profile <admin-profile> setup hello-world
```

1. **Network**, shared by all profiles: creates a small VPC with CloudFormation (stack `ec2-job-runner-network`:
   public subnets in each zone, an S3 gateway endpoint, and a security group with no inbound rules), or uses public
   subnets in an existing VPC.
2. **Instance profile** for the job profile: pick an existing one. Its role needs `AmazonSSMManagedInstanceCore`
   plus whatever the jobs need (for example S3).
3. Saves both to SSM parameters under `/ec2-job-runner/`, which users read.
4. Prints the `iam:PassRole` statement to add to the users' permission set. AWS requires it to launch an instance
   with a role; it doesn't let users read or change IAM.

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

## Profiles

A job profile is a TOML file in [src/ec2_job_runner/profiles](src/ec2_job_runner/profiles).
[hello-world.toml](src/ec2_job_runner/profiles/hello-world.toml) is the template to copy.
