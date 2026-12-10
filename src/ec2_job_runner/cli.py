"""The `ec2-job` command.

Every option follows the rule in ui.py: use the flag if given, else the default (saying so), else ask. Launches and
setup end by printing the same command with every choice as a flag, so it can be rerun without prompts.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from collections.abc import Callable, Mapping

import boto3
from botocore.exceptions import ClientError, NoCredentialsError, ProfileNotFound, TokenRetrievalError
from rich.markup import escape
from rich.table import Table

from . import __version__, ui
from .aws import UserError, get_identity, make_session, owner_from_identity, validate_owner
from .config import load_network, load_recipe_config, recipe_bucket_name, recipe_param
from .connect import connect
from .instances import (
    NoCapacity,
    build_run_instances_request,
    find_job_instances,
    get_job_instance,
    latest_ami,
    make_tags,
    run_instance,
    wait_until_ready,
)
from .pricing import LaunchOption, build_options, offered_zones, safe_on_demand_prices, spot_prices, zone_order
from .recipe import Latest, Recipe, list_recipes, load_recipe
from .userdata import DEFAULT_MULTIPLEXER, MULTIPLEXERS, TERMINATE_GRACE_MINUTES, render_user_data

PRICING_CHOICES = [
    ("Spot (cheaper; AWS can reclaim it, losing local data)", True),
    ("On-demand (costs more; won't be interrupted)", False),
]

# --- Helpers ---------------------------------------------------------------------------------------------------


def _price(value: float | None) -> str:
    return f"${value:.4f}/h" if value is not None else "price n/a"


def _option_label(option: LaunchOption) -> str:
    label = f"{option.instance_type:<14} {_price(option.price):>14}  {option.availability_zone}"
    if option.spot:
        on_demand = f"on-demand {_price(option.on_demand_price)}" if option.on_demand_price else ""
        savings = f", {option.savings:.0%} less" if option.savings is not None else ""
        label += f"  ({on_demand}{savings})" if on_demand else ""
    return label


def command_to_script(words: list[str]) -> str:
    """A single argument is used as a shell script as-is (`-- "cd x && make"`); several are quoted word by word
    (`-- echo "a b"`)."""
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    return shlex.join(words)


def _parse_env(pairs: list[str]) -> dict[str, str]:
    env = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise UserError(f"--env expects KEY=VALUE, got {pair!r}")
        env[key] = value
    return env


def resolve_env(recipe: Recipe, pairs: list[str]) -> dict[str, str]:
    """The job's environment: --env values, plus each of the recipe's variables (from --env, else its default, else
    ask)."""
    env = _parse_env(pairs)
    for name, variable in recipe.variables.items():
        env[name] = ui.resolve_text(variable.label, env.get(name), flag=f"--env {name}=...", default=variable.default)
    extra = [name for name in env if name not in recipe.variables]
    if extra:
        ui.note("Environment", ", ".join(extra), "--env")
    return env


def parse_latest(text: str, latest: Latest, url: str) -> dict[str, str]:
    """A "latest" file's contents as {field: value, ...}, the variable's own field first. JSON, or one line of text."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        words = text.split()
        if len(words) != 1:
            raise UserError(f"{url} isn't JSON or a single value") from None
        return {latest.field: words[0]}
    if not (isinstance(data, dict) and isinstance(data.get(latest.field), str) and data[latest.field].strip()):
        raise UserError(f"{url} has no {latest.field!r}")
    value = data[latest.field].strip()
    return {latest.field: value, **{k: str(v) for k, v in data.items() if k != latest.field}}


def resolve_latest(recipe: Recipe, env: dict[str, str], s3, bucket: str) -> None:
    """For each variable set to "latest" that says where to look that up, read the file from the recipe's bucket,
    show what it names, and (when it can ask) ask to confirm. The job gets the value itself, not "latest", so an
    upload after this can't change what runs."""
    for name, variable in recipe.variables.items():
        if variable.latest is None or env.get(name) != "latest":
            continue
        url = f"s3://{bucket}/{variable.latest.file}"
        try:
            text = s3.get_object(Bucket=bucket, Key=variable.latest.file)["Body"].read().decode()
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "error")
            raise UserError(
                f"{name}=latest, but {url} can't be read ({code}): has anything been uploaded yet? "
                f"Or pass --env {name}=<value>."
            ) from e
        details = parse_latest(text, variable.latest, url)
        value = details[variable.latest.field]
        ui.note(name, value, f"latest, from {url}")
        for key, detail in details.items():
            if key != variable.latest.field:
                ui.info(f"    {escape(key)}: {escape(detail)}")
        if ui.can_ask() and not ui.confirm(f"Use this {variable.label}?", default=True):
            raise UserError(f"Not launched. Pass the one you want with --env {name}=<value>.")
        env[name] = value


def _first_line(script: str) -> str:
    lines = script.strip().splitlines() or [""]
    return lines[0] + (" ..." if len(lines) > 1 else "")


def _choose_instance(args, ec2, session, recipe: Recipe, network) -> tuple[LaunchOption, list]:
    """The instance type, pricing and zone, plus the zones to fall back on if that zone has no capacity."""
    pricing_flag = {True: "--spot", False: "--on-demand"}.get(args.spot, "--spot or --on-demand")
    spot = ui.resolve_choice("Pricing", args.spot, PRICING_CHOICES, flag=pricing_flag)

    if args.type:
        types = [args.type]
    else:
        if args.size and args.size not in recipe.instance_types:
            raise UserError(f"Unknown size {args.size!r}. Choose from: {', '.join(recipe.instance_types)}")
        sizes = [(f"{group}: {', '.join(types)}", group) for group, types in recipe.instance_types.items()]
        size = ui.resolve_choice("Size", args.size, sizes, flag="--size", default=sizes[0][1])
        types = recipe.instance_types[size]

    zones = list(network.subnets)
    with ui.status(f"Looking up {'spot' if spot else 'on-demand'} prices for {', '.join(types)}..."):
        zones_by_type = offered_zones(ec2, types, zones)
        on_demand, warning = safe_on_demand_prices(session, types, session.region_name)
        spot_by_type_zone = spot_prices(ec2, types, zones) if spot else {}
    if warning:
        ui.warn(warning)
    options = build_options(types, spot, zones_by_type, on_demand, spot_by_type_zone)
    if not options:
        raise UserError(f"None of {', '.join(types)} is offered in this account's zones ({', '.join(zones)}).")

    if args.type:
        ui.note("Instance type", _option_label(options[0]), "--type")
        option = options[0]
    else:
        choices = [(_option_label(o), o) for o in options]  # cheapest first
        option = ui.resolve_choice(
            "Instance type", None, choices, flag="--type", default=options[0], default_reason="cheapest"
        )
    return option, zone_order(option, zones_by_type[option.instance_type], spot_by_type_zone)


def launch_in_zones(ec2, option: LaunchOption, zones: list, request_for: Callable[[str], dict]) -> str:
    """Launch in the first of `zones` ((zone, price) pairs) that has capacity for the instance type."""
    for i, (zone, _) in enumerate(zones):
        try:
            with ui.status(f"Launching in {zone}..."):
                return run_instance(ec2, request_for(zone))
        except NoCapacity:
            retry = f" Trying {zones[i + 1][0]} ({_price(zones[i + 1][1])})." if i + 1 < len(zones) else ""
            ui.info(f"  No {option.instance_type} capacity in {zone} right now.{retry}")
    what = f"{'spot ' if option.spot else ''}{option.instance_type}"
    raise UserError(
        f"No {what} capacity in any of this account's zones ({', '.join(z for z, _ in zones)}) right now. "
        "Try another instance type" + (", or on-demand." if option.spot else ", or later.")
    )


def launch_rerun(args, *, spot: bool, instance_type: str, owner: str | None, command_words: list[str]) -> ui.Rerun:
    """The launch/run command with every choice as a flag. Options left at their defaults are left out, except
    pricing and instance type, which are always included because prices change. `owner` is passed only when it
    didn't come from the SSO session."""
    rerun = ui.base_rerun(args.cmd, args.aws_profile, args.region).add(args.recipe)
    rerun.flag("--spot" if spot else "--on-demand").flag("--type", instance_type)
    rerun.flag("--max-hours", f"{args.max_hours:g}" if args.max_hours else None)
    rerun.flag("--owner", owner).flag("--project", args.project).flag("--instance-profile", args.instance_profile)
    for pair in args.env:
        rerun.flag("--env", pair)
    rerun.flag("--multiplexer", args.multiplexer)
    rerun.flag("--terminate-when-done", args.terminate_when_done is True)
    rerun.flag("--keep-running", args.terminate_when_done is False).flag("--no-connect", args.no_connect)
    if command_words:
        rerun.add("--", *command_words)
    return rerun


def resolve_aws_profile(
    given: str | None, environ: Mapping[str, str], list_profiles: Callable[[], list[str]]
) -> tuple[str | None, str | None]:
    """Which AWS CLI profile to use: --aws-profile, else AWS_PROFILE, else the default profile (or credentials in
    the environment), else ask. Returns (profile, value for the rerun command); the rerun value is set only when
    the profile came from a flag or a prompt, so a rerun works in a new terminal."""
    if given:
        return given, given
    if environ.get("AWS_PROFILE"):
        ui.note("AWS profile", environ["AWS_PROFILE"], "AWS_PROFILE; change with --aws-profile")
        return None, None
    if environ.get("AWS_ACCESS_KEY_ID"):
        return None, None
    available = list_profiles()
    if "default" in available:
        return None, None
    if not available:
        raise UserError("No AWS CLI profiles found. Set one up with: aws configure sso")
    profile = ui.resolve_choice("AWS profile", None, [(p, p) for p in sorted(available)], flag="--aws-profile")
    return profile, profile


def make_args_session(args) -> boto3.Session:
    """The AWS session for a command, resolving the profile first. Stores a chosen profile in args.aws_profile so
    rerun commands and `aws ssm start-session` use it too."""
    profile, args.aws_profile = resolve_aws_profile(
        args.aws_profile, os.environ, lambda: boto3.Session().available_profiles
    )
    return make_session(profile, args.region)


def resolve_recipe(args) -> Recipe:
    """The RECIPE argument, else the only recipe, else ask. Stores the choice in args.recipe for the rerun."""
    choices = [(f"{name}: {load_recipe(name).description}", name) for name in list_recipes()]
    args.recipe = ui.resolve_choice("Recipe", args.recipe, choices, flag="the RECIPE argument")
    return load_recipe(args.recipe)


# --- Commands --------------------------------------------------------------------------------------------------


def cmd_recipes(args) -> int:
    table = Table(box=None, pad_edge=False)
    table.add_column("RECIPE", style="bold")
    table.add_column("DESCRIPTION")
    for name in list_recipes():
        table.add_row(name, load_recipe(name).description)
    ui.console.print(table)
    return 0


def cmd_launch(args, command: str = "", command_source: str = "") -> int:
    recipe = load_recipe(args.recipe)
    session = make_args_session(args)
    ec2 = session.client("ec2")
    ssm = session.client("ssm")

    with ui.status("Checking your AWS session..."):
        identity = get_identity(session, with_account_name=True)
    ui.heading(f"Launching {recipe.name} in account {identity.account_label}, {session.region_name}")
    ui.note("Recipe", f"{recipe.name}: {recipe.description}")

    sso_owner = owner_from_identity(identity)
    owner = ui.resolve_text(
        "Owner (wri:owner tag)",
        args.owner,
        flag="--owner",
        default=sso_owner,
        default_reason="your SSO email",
        validate=validate_owner,
    )
    project = ui.resolve_value("Project (wri:project tag)", args.project, recipe.project_tag, flag="--project")

    network = load_network(ssm)
    account_config = load_recipe_config(ssm, recipe.name)
    recorded_profile = account_config.instance_profile if account_config else None
    if not args.instance_profile and not recorded_profile:
        raise UserError(
            f"No instance profile is set up for {recipe.name} in account {identity.account_label}. "
            f"An admin needs to run: ec2-job setup {recipe.name} (or pass --instance-profile)."
        )
    instance_profile = ui.resolve_text(
        "Instance profile",
        args.instance_profile,
        flag="--instance-profile",
        default=recorded_profile,
        default_reason=f"saved in {recipe_param(recipe.name)}",
    )

    option, zones = _choose_instance(args, ec2, session, recipe, network)

    def hours(h: float) -> str:
        cost = f", at most about ${option.price * h:.2f} at this price" if option.price is not None else ""
        return f"{h:g} hours{cost}"

    max_hours = ui.resolve_value("Max runtime", args.max_hours, recipe.default_max_hours, flag="--max-hours", fmt=hours)
    env = resolve_env(recipe, args.env)
    if recipe.bucket:
        env["EC2_JOB_RUNNER_BUCKET"] = recipe_bucket_name(recipe.name, identity.account, session.region_name)
        ui.note("Bucket", env["EC2_JOB_RUNNER_BUCKET"], "the recipe's own, in EC2_JOB_RUNNER_BUCKET")
        resolve_latest(recipe, env, session.client("s3"), env["EC2_JOB_RUNNER_BUCKET"])
    terminate_when_done = False
    if command:
        ui.note("Command", _first_line(command), command_source)
        # The flag that was given, or else the one that changes the recipe's default.
        flip = not recipe.terminate_when_done if args.terminate_when_done is None else args.terminate_when_done
        terminate_when_done = ui.resolve_value(
            "When it finishes",
            args.terminate_when_done,
            recipe.terminate_when_done,
            flag="--terminate-when-done" if flip else "--keep-running",
            fmt=lambda t: (
                f"terminate the instance ({TERMINATE_GRACE_MINUTES} minutes later)"
                if t
                else "keep the instance running"
            ),
        )
    multiplexer = ui.resolve_value(
        "Run the job in",
        args.multiplexer,
        DEFAULT_MULTIPLEXER,
        flag="--multiplexer",
        fmt=lambda m: "the background (no screen or tmux)" if m == "none" else m,
    )
    ui.resolve_value(
        "After launch",
        True if args.no_connect else None,
        False,
        flag="--no-connect",
        fmt=lambda n: "don't connect" if n else "connect",
    )

    launch_rerun(
        args,
        spot=option.spot,
        instance_type=option.instance_type,
        owner=owner if owner != sso_owner else None,
        command_words=args.command,
    ).show()
    ui.info("")
    if not ui.confirm("Launch?", default=True):
        return 1

    user_data = render_user_data(
        recipe_name=recipe.name,
        setup_script=recipe.setup_script,
        command=command,
        env=env,
        max_hours=max_hours,
        terminate_when_done=terminate_when_done,
        multiplexer=multiplexer,
    )
    ami_id = latest_ami(ssm, recipe.arch, recipe.ami_param)

    def request_for(zone: str) -> dict:
        return build_run_instances_request(
            ami_id=ami_id,
            instance_type=option.instance_type,
            subnet_id=network.subnets[zone],
            security_group_id=network.security_group_id,
            instance_profile=instance_profile,
            user_data=user_data,
            spot=option.spot,
            tags=make_tags(recipe.name, owner, project, multiplexer),
            root_volume_gb=recipe.root_volume_gb,
        )

    instance_id = launch_in_zones(ec2, option, zones, request_for)
    ui.info(f"[green]Launched {instance_id}.[/green]")
    connect_rerun = ui.base_rerun("connect", args.aws_profile, args.region).add(instance_id)
    if args.no_connect:
        connect_rerun.show("Connect with")
        return 0
    wait_until_ready(session, instance_id)
    return connect(instance_id, session.region_name, args.aws_profile, multiplexer, args.region, ec2=ec2)


def cmd_run(args) -> int:
    recipe = load_recipe(args.recipe)
    command = command_to_script(args.command)
    source = "after --"
    if not command:
        command, source = recipe.default_command, "recipe default; change with -- COMMAND"
    if not command:
        raise UserError(f"No command given and the {recipe.name} recipe has no default command.")
    return cmd_launch(args, command=command, command_source=source)


def _instance_title(i) -> str:
    return f"{i.instance_id}  {i.recipe}  {i.instance_type}  {i.state}  up {i.uptime}"


def _pick_instance(args, ec2, owner: str | None):
    if args.instance_id:
        instance = get_job_instance(ec2, args.instance_id)
        ui.note("Instance", _instance_title(instance))
        return instance
    instances = find_job_instances(ec2, owner)
    if not instances:
        raise UserError("You have no running ec2-job-runner instances.")
    choices = [(_instance_title(i), i) for i in instances]
    if len(choices) == 1:
        ui.note("Instance", choices[0][0], "your only instance")
        return instances[0]
    return ui.resolve_choice("Instance", None, choices, flag="the INSTANCE_ID argument")


def cmd_connect(args) -> int:
    session = make_args_session(args)
    ec2 = session.client("ec2")
    instance = _pick_instance(args, ec2, owner_from_identity(get_identity(session)))
    return connect(
        instance.instance_id, session.region_name, args.aws_profile, instance.multiplexer, args.region, ec2=ec2
    )


def cmd_list(args) -> int:
    session = make_args_session(args)
    owner = None if args.all else owner_from_identity(get_identity(session))
    instances = find_job_instances(session.client("ec2"), owner)
    if not instances:
        ui.info("No running ec2-job-runner instances" + ("" if args.all else " owned by you (try --all)") + ".")
        return 0
    table = Table(box=None, pad_edge=False)
    for column in ("INSTANCE", "RECIPE", "TYPE", "PRICING", "STATE", "ZONE", "UPTIME", "OWNER"):
        table.add_column(column, justify="right" if column == "UPTIME" else "left")
    for i in instances:
        table.add_row(
            i.instance_id,
            i.recipe,
            i.instance_type,
            "spot" if i.spot else "on-demand",
            i.state,
            i.zone,
            i.uptime,
            i.owner,
        )
    ui.console.print(table)
    return 0


def cmd_terminate(args) -> int:
    session = make_args_session(args)
    ec2 = session.client("ec2")
    instance = _pick_instance(args, ec2, owner_from_identity(get_identity(session)))
    ui.note("Owner", instance.owner)
    if not ui.confirm("Terminate it? Anything on its disks is lost.", default=False):
        return 1
    ec2.terminate_instances(InstanceIds=[instance.instance_id])
    ui.info(f"Terminating {instance.instance_id}.")
    return 0


def setup_rerun(
    args,
    *,
    network_flags: list[str],
    instance_profile: str,
    created: bool = False,
    permission_sets: list[str] = (),
    bucket_profiles: list[str] = (),
) -> ui.Rerun:
    rerun = ui.base_rerun("setup", args.aws_profile, args.region).add(args.recipe)
    rerun.flag("--reconfigure", args.reconfigure).add(*network_flags)
    if created:
        rerun.flag("--create-instance-profile")
    else:
        rerun.flag("--instance-profile", instance_profile)
    for name in permission_sets:
        rerun.flag("--permission-set", name)
    for name in bucket_profiles:
        rerun.flag("--bucket-profile", name)
    return rerun


def recipe_bucket(recipe: Recipe, account: str, region: str, owner: str) -> dict | None:
    """What setup needs to create the recipe's bucket, tagged with its project rather than ec2-job-runner's."""
    if not recipe.bucket:
        return None
    return {
        "name": recipe_bucket_name(recipe.name, account, region),
        "expire_days": recipe.bucket.expire_days,
        "list_prefixes": list(recipe.bucket.list_prefixes),
        "write_prefixes": list(recipe.bucket.write_prefixes),
        "tags": [{"Key": "wri:owner", "Value": owner}, {"Key": "wri:project", "Value": recipe.project_tag}],
    }


def cmd_setup(args) -> int:
    from . import setup

    recipe = resolve_recipe(args)
    session = make_args_session(args)
    with ui.status("Checking your AWS session..."):
        identity = get_identity(session, with_account_name=True)
    ui.heading(f"Setting up account {identity.account_label}, {session.region_name}, for the {recipe.name} recipe")
    if identity.permission_set:
        ui.note("Permission set", identity.permission_set)
    else:
        ui.note("Signed in as", identity.arn)
    owner = owner_from_identity(identity) or "unknown"
    tags = [{"Key": "wri:owner", "Value": owner}, {"Key": "wri:project", "Value": "ec2-job-runner"}]
    if args.reconfigure:
        ui.note("Saved settings", "ignored; asking again and replacing them", "--reconfigure")
    network, configured = setup.setup_network(
        session,
        args.reconfigure or args.reconfigure_network,
        tags,
        args.network,
        args.vpc_id,
        account=identity.account_label,
    )
    config = setup.setup_recipe(
        session,
        recipe.name,
        args.instance_profile,
        args.create_instance_profile,
        tags,
        ignore_saved=args.reconfigure,
        account=identity.account_label,
        role_statements=recipe.role_statements,
        bucket=recipe_bucket(recipe, identity.account, session.region_name, owner),
    )
    checked = setup.check_access(session.client("iam"), recipe.name, config.role_arn, args.permission_set)
    bucket_profiles = setup.check_buckets(session, config.role_arn, recipe.role_statements, args.bucket_profile)

    network_flags: list[str] = []
    if configured:
        network_flags = ["--reconfigure-network"] if args.reconfigure_network and not args.reconfigure else []
        network_flags += ["--network", "create"] if network.stack_name else ["--vpc-id", network.vpc_id]
    created = bool(config.stack_name) and (args.create_instance_profile or not args.instance_profile)
    setup_rerun(
        args,
        network_flags=network_flags,
        instance_profile=config.instance_profile,
        created=created,
        permission_sets=checked,
        bucket_profiles=bucket_profiles,
    ).show()
    return 0


# --- Argument parsing ------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    # AWS options are accepted before or after the subcommand.
    aws_options = argparse.ArgumentParser(add_help=False)
    aws_options.add_argument("--aws-profile", default=argparse.SUPPRESS, help="AWS CLI profile (SSO) to use")
    aws_options.add_argument("--region", default=argparse.SUPPRESS, help="AWS region (default us-east-1)")

    parser = argparse.ArgumentParser(
        prog="ec2-job",
        description="Launch, connect to and run jobs on EC2 instances using AWS SSO.",
        parents=[aws_options],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def launch_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("recipe", metavar="RECIPE", help="recipe (see: ec2-job recipes)")
        pricing = p.add_mutually_exclusive_group()
        pricing.add_argument("--spot", dest="spot", action="store_true", default=None, help="use a spot instance")
        pricing.add_argument("--on-demand", dest="spot", action="store_false", help="use an on-demand instance")
        p.add_argument("--type", help="instance type (skips the price list)")
        p.add_argument("--size", help="instance type group from the recipe, e.g. small or full")
        p.add_argument("--max-hours", type=float, help="terminate after this many hours (default: the recipe's)")
        p.add_argument("--owner", help="email for the wri:owner tag (default: your SSO email)")
        p.add_argument("--project", help="value for the wri:project tag (default: the recipe's)")
        p.add_argument("--instance-profile", help="instance profile name (default: the one setup recorded)")
        p.add_argument(
            "--env",
            action="append",
            default=[],
            metavar="KEY=VALUE",
            help="environment variable for the job (repeatable)",
        )
        when_done = p.add_mutually_exclusive_group()
        when_done.add_argument(
            "--terminate-when-done",
            action="store_true",
            default=None,
            help="terminate the instance when the command finishes (some recipes do by default)",
        )
        when_done.add_argument(
            "--keep-running",
            dest="terminate_when_done",
            action="store_false",
            help="keep the instance running when the command finishes",
        )
        p.add_argument(
            "--multiplexer",
            choices=MULTIPLEXERS,
            help=f"keep the job's terminal alive while you're disconnected with screen or tmux, or run the job in "
            f"the background with none (default: {DEFAULT_MULTIPLEXER})",
        )
        p.add_argument("--no-connect", action="store_true", help="don't connect after launching")
        p.add_argument(
            "-y", "--yes", action="store_true", help="don't ask: take defaults (cheapest type) and skip confirmation"
        )

    p = sub.add_parser("launch", parents=[aws_options], help="launch an instance and connect to it")
    launch_options(p)
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser(
        "run",
        parents=[aws_options],
        usage="ec2-job run RECIPE [options] [-- COMMAND...]",
        help="launch an instance and run a command",
        description="Launch an instance and run a command. Everything after -- is the command "
        "(default: the recipe's command). Example: ec2-job run hello-world --terminate-when-done -- echo hi",
    )
    launch_options(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("connect", parents=[aws_options], help="connect to an instance's job")
    p.add_argument(
        "instance_id", nargs="?", metavar="INSTANCE_ID", help="instance ID (default: your only instance, or pick one)"
    )
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("list", parents=[aws_options], help="list your running instances")
    p.add_argument("--all", action="store_true", help="include everyone's instances")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("terminate", parents=[aws_options], help="terminate an instance")
    p.add_argument(
        "instance_id", nargs="?", metavar="INSTANCE_ID", help="instance ID (default: your only instance, or pick one)"
    )
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.set_defaults(func=cmd_terminate)

    p = sub.add_parser("recipes", parents=[aws_options], help="list the built-in recipes")
    p.set_defaults(func=cmd_recipes)

    p = sub.add_parser("setup", parents=[aws_options], help="set up an account for a recipe (admins)")
    p.add_argument("recipe", nargs="?", metavar="RECIPE", help="recipe to set up (default: pick from a list)")
    profile = p.add_mutually_exclusive_group()
    profile.add_argument(
        "--instance-profile",
        help="existing instance profile to use (default: the one recorded last time, else ask)",
    )
    profile.add_argument(
        "--create-instance-profile",
        action="store_true",
        help="create (or update) a role for the recipe with CloudFormation, with Session Manager access only",
    )
    p.add_argument(
        "--permission-set",
        action="append",
        default=[],
        metavar="NAME",
        help="SSO permission set to check can launch the recipe (repeatable; default: ask)",
    )
    p.add_argument(
        "--bucket-profile",
        action="append",
        default=[],
        metavar="PROFILE",
        help="AWS CLI profile in the account that owns a bucket the recipe uses, to check its bucket policy lets the "
        "role in (repeatable; default: ask)",
    )
    p.add_argument(
        "--reconfigure",
        action="store_true",
        help="ignore the saved network and instance profile, ask again, and replace them",
    )
    p.add_argument("--reconfigure-network", action="store_true", help="choose the network again (shared by recipes)")
    p.add_argument(
        "--network",
        choices=["create", "existing"],
        help="create a dedicated VPC with CloudFormation, or use an existing VPC (default: ask)",
    )
    p.add_argument("--vpc-id", help="existing VPC to use (implies --network existing)")
    p.set_defaults(func=cmd_setup)

    return parser


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse arguments; everything after the first `--` is the job command (for `run`)."""
    command: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1 :]
    parser = build_parser()
    args = parser.parse_args(argv)
    if command and args.cmd != "run":
        parser.error("only `run` takes a command after --")
    args.command = command
    args.aws_profile = getattr(args, "aws_profile", None)
    args.region = getattr(args, "region", None)
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    ui.assume_yes = getattr(args, "yes", False)
    try:
        return args.func(args)
    except UserError as e:
        ui.err_console.print(f"[red]Error:[/red] {escape(str(e))}")
    except ProfileNotFound as e:
        print(f"Error: {e}. List your profiles with: aws configure list-profiles", file=sys.stderr)
    except (NoCredentialsError, TokenRetrievalError) as e:
        login = f"aws sso login --profile {args.aws_profile}" if args.aws_profile else "aws sso login"
        print(f"Error: {e}\nSign in first: {login}", file=sys.stderr)
    except ClientError as e:
        error = e.response.get("Error", {})
        print(f"AWS error ({error.get('Code')}): {error.get('Message')}", file=sys.stderr)
        if error.get("Code") in {"ExpiredToken", "ExpiredTokenException", "UnrecognizedClientException"}:
            print("Your SSO session may have expired: run aws sso login", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
