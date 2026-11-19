# ec2-job-runner

Launch an EC2 instance, connect to it, and run long jobs on it, from Windows, WSL or macOS.

- **People sign in with AWS SSO.** No IAM users or access keys.
- **Instances get their permissions from an instance profile** (for example, S3 access to the buckets a job needs).
- **Connect in the same terminal** through Session Manager. No VPN, SSH keys, PuTTY or open ports.
- **Jobs run in screen** (or tmux, or in the background: `--multiplexer tmux|none`), so they keep going if your
  connection drops. Reconnect with `ec2-job connect`.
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

This launches a `t3.micro`, connects you to its screen session and prints the instance's AWS identity (its instance
profile's role, not you), then terminates the instance two minutes later. Add `--env S3_TEST_BUCKET=<bucket>` to
also check the role can list a bucket.
Detach with `Ctrl-a d`; the job keeps running.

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

Useful options for `launch` and `run`: `--spot` / `--on-demand`, `--type`, `--max-hours`, `--terminate-when-done`,
`--env KEY=VALUE`, `--multiplexer`, `--owner`, `--project`, `--no-connect`, `--yes`. Run `ec2-job <command> --help` for all of them.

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
   `/ec2-job-runner/`), or pick an existing instance profile. A created role has only
   `AmazonSSMManagedInstanceCore`, which is all hello-world needs. An existing one needs that plus whatever the jobs
   need (for example S3). Use `--create-instance-profile` or `--instance-profile <name>` to skip the question.
3. Saves both to SSM parameters under `/ec2-job-runner/`, which users read. Later runs reuse what's saved; add
   `--reconfigure` to ignore it, choose again and replace it (or `--reconfigure-network` for just the network).
4. **Checks users' access:** asks which SSO permission sets to check (from those assigned to the account; or
   `--permission-set NAME`, repeatable; nothing is saved) and checks each one with IAM's policy simulator: can it
   pass the recipe's role to EC2 (`iam:PassRole`) and do everything else `ec2-job` does? For any that can't pass
   the role, it prints the statement to add to the permission set's inline policy. AWS requires `iam:PassRole` to
   launch an instance with a role; it doesn't let users read or change IAM. For roles setup creates, one statement
   on `role/ec2-job-runner/*` covers every recipe, so it's added once per account. Rerun setup after changing
   the permission set to check again.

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
[hello-world.toml](src/ec2_job_runner/recipes/hello-world.toml) is the template to copy.
