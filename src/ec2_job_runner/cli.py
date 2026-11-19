"""The `ec2-job` command."""

from __future__ import annotations

import argparse
import shlex
import sys

import questionary
from botocore.exceptions import ClientError, NoCredentialsError, TokenRetrievalError

from . import __version__, ui
from .aws import UserError, get_identity, make_session, owner_from_identity, validate_owner
from .config import load_network, load_profile_config
from .connect import connect
from .instances import (
    build_run_instances_request,
    find_job_instances,
    get_job_instance,
    latest_ubuntu_ami,
    make_tags,
    run_instance,
    wait_until_ready,
)
from .job_profiles import JobProfile, list_profiles, load_profile
from .pricing import LaunchOption, build_options, offered_zones, safe_on_demand_prices, spot_prices
from .userdata import render_user_data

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


def _choose_instance(args, ec2, session, profile: JobProfile, network) -> LaunchOption:
    # Pricing model.
    if args.spot is None:
        args.spot = ui.select(
            "Pricing:",
            [
                questionary.Choice("Spot (cheaper; AWS can reclaim it, losing local data)", True),
                questionary.Choice("On-demand (costs more; won't be interrupted)", False),
            ],
            "pricing (--spot or --on-demand)",
        )

    # Candidate instance types.
    if args.type:
        types = [args.type]
    elif len(profile.instance_types) == 1:
        types = next(iter(profile.instance_types.values()))
    else:
        group = args.size or ui.select("Size:", list(profile.instance_types), "size (--size)")
        if group not in profile.instance_types:
            raise UserError(f"Unknown size {group!r}. Choose from: {', '.join(profile.instance_types)}")
        types = profile.instance_types[group]

    zones = list(network.subnets)
    print("Looking up prices...", flush=True)
    zones_by_type = offered_zones(ec2, types, zones)
    on_demand, warning = safe_on_demand_prices(session, types, session.region_name)
    if warning:
        print(f"Warning: {warning}")
    spot = spot_prices(ec2, types, zones) if args.spot else {}
    options = build_options(types, args.spot, zones_by_type, on_demand, spot)
    if not options:
        raise UserError(f"None of {', '.join(types)} is offered in this account's zones ({', '.join(zones)}).")

    if len(options) == 1 or args.yes or args.type:
        return options[0]
    choices = [questionary.Choice(f"Cheapest: {_option_label(options[0])}", options[0])]
    choices += [questionary.Choice(_option_label(o), o) for o in options]
    return ui.select("Instance type:", choices, "instance type (--type)")


# --- Commands --------------------------------------------------------------------------------------------------


def cmd_profiles(args) -> int:
    for name in list_profiles():
        profile = load_profile(name)
        print(f"{name:<20} {profile.description}")
    return 0


def cmd_launch(args, command: str = "") -> int:
    profile = load_profile(args.job_profile)
    session = make_session(args.aws_profile, args.region)
    ec2 = session.client("ec2")
    ssm = session.client("ssm")

    identity = get_identity(session)
    owner = validate_owner(args.owner) if args.owner else owner_from_identity(identity)
    if not owner:
        owner = validate_owner(ui.text("Owner email for the wri:owner tag:", "owner (--owner)"))
    project = args.project or profile.project_tag

    network = load_network(ssm)
    account_config = load_profile_config(ssm, profile.name)
    instance_profile = args.instance_profile or (account_config.instance_profile if account_config else None)
    if not instance_profile:
        raise UserError(
            f"No instance profile is set up for {profile.name} in this account. "
            f"An admin needs to run: ec2-job setup {profile.name} (or pass --instance-profile)."
        )

    option = _choose_instance(args, ec2, session, profile, network)
    max_hours = args.max_hours or profile.default_max_hours
    env = _parse_env(args.env)

    print()
    print(f"  Profile:          {profile.name}")
    print(
        f"  Instance:         {option.instance_type} in {option.availability_zone}, "
        f"{'spot' if option.spot else 'on-demand'}, {_price(option.price)}"
    )
    if option.price is not None:
        print(f"  Max runtime:      {max_hours:g} hours (at most about ${option.price * max_hours:.2f} at this price)")
    else:
        print(f"  Max runtime:      {max_hours:g} hours")
    print(f"  Instance profile: {instance_profile}")
    print(f"  Tags:             wri:owner={owner}, wri:project={project}")
    if command:
        print(f"  Command:          {command.splitlines()[0]}{' ...' if len(command.splitlines()) > 1 else ''}")
        print(f"  When done:        {'terminate the instance' if args.terminate_when_done else 'keep running'}")
    print()
    if not args.yes and not ui.confirm("Launch?", default=True):
        return 1

    user_data = render_user_data(
        profile_name=profile.name,
        setup_script=profile.setup_script,
        command=command,
        env=env,
        max_hours=max_hours,
        terminate_when_done=args.terminate_when_done,
    )
    request = build_run_instances_request(
        ami_id=latest_ubuntu_ami(ssm, profile.arch),
        instance_type=option.instance_type,
        subnet_id=network.subnets[option.availability_zone],
        security_group_id=network.security_group_id,
        instance_profile=instance_profile,
        user_data=user_data,
        spot=option.spot,
        tags=make_tags(profile.name, owner, project),
        root_volume_gb=profile.root_volume_gb,
    )
    instance_id = run_instance(ec2, request)
    print(f"Launched {instance_id}.")
    if args.no_connect:
        profile_flag = f" --aws-profile {args.aws_profile}" if args.aws_profile else ""
        print(f"Connect with: ec2-job{profile_flag} connect {instance_id}")
        return 0
    wait_until_ready(session, instance_id)
    return connect(instance_id, session.region_name, args.aws_profile)


def cmd_run(args) -> int:
    profile = load_profile(args.job_profile)
    command = command_to_script(args.command) or profile.default_command
    if not command:
        raise UserError(f"No command given and the {profile.name} profile has no default command.")
    return cmd_launch(args, command=command)


def _pick_instance(args, ec2, owner: str | None, action: str):
    if args.instance_id:
        return get_job_instance(ec2, args.instance_id)
    instances = find_job_instances(ec2, owner)
    if not instances:
        raise UserError("You have no running ec2-job-runner instances.")
    if len(instances) == 1:
        return instances[0]
    choices = [questionary.Choice(f"{i.instance_id}  {i.name}  {i.instance_type}  {i.state}", i) for i in instances]
    return ui.select(f"Which instance to {action}?", choices, "instance ID")


def cmd_connect(args) -> int:
    session = make_session(args.aws_profile, args.region)
    ec2 = session.client("ec2")
    instance = _pick_instance(args, ec2, owner_from_identity(get_identity(session)), "connect to")
    return connect(instance.instance_id, session.region_name, args.aws_profile)


def cmd_list(args) -> int:
    session = make_session(args.aws_profile, args.region)
    owner = None if args.all else owner_from_identity(get_identity(session))
    instances = find_job_instances(session.client("ec2"), owner)
    if not instances:
        print("No running ec2-job-runner instances" + ("" if args.all else " owned by you (try --all)") + ".")
        return 0
    header = (
        f"{'INSTANCE':<20} {'PROFILE':<16} {'TYPE':<14} {'PRICING':<9} {'STATE':<9} {'ZONE':<11} {'UPTIME':>7}  OWNER"
    )
    print(header)
    for i in instances:
        print(
            f"{i.instance_id:<20} {i.profile:<16} {i.instance_type:<14} {'spot' if i.spot else 'on-demand':<9} "
            f"{i.state:<9} {i.zone:<11} {i.uptime_hours:>6.1f}h  {i.owner}"
        )
    return 0


def cmd_terminate(args) -> int:
    session = make_session(args.aws_profile, args.region)
    ec2 = session.client("ec2")
    instance = _pick_instance(args, ec2, owner_from_identity(get_identity(session)), "terminate")
    print(
        f"{instance.instance_id}  {instance.name}  {instance.instance_type}  up {instance.uptime_hours:.1f}h  "
        f"owner {instance.owner}"
    )
    if not args.yes and not ui.confirm("Terminate it? Anything on its disks is lost.", default=False):
        return 1
    ec2.terminate_instances(InstanceIds=[instance.instance_id])
    print(f"Terminating {instance.instance_id}.")
    return 0


def cmd_setup(args) -> int:
    from . import setup

    profile = load_profile(args.job_profile)
    session = make_session(args.aws_profile, args.region)
    identity = get_identity(session)
    owner = owner_from_identity(identity) or "unknown"
    print(
        f"Setting up account {identity.account} ({session.region_name}) for the {profile.name} profile "
        f"as {identity.arn}.\n"
    )
    tags = [{"Key": "wri:owner", "Value": owner}, {"Key": "wri:project", "Value": "ec2-job-runner"}]
    setup.setup_network(session, args.reconfigure_network, tags, args.network, args.vpc_id)
    config = setup.setup_profile(session, profile.name, args.instance_profile)
    setup.print_next_steps(config, profile.name)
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
        p.add_argument("job_profile", metavar="PROFILE", help="job profile (see: ec2-job profiles)")
        pricing = p.add_mutually_exclusive_group()
        pricing.add_argument("--spot", dest="spot", action="store_true", default=None, help="use a spot instance")
        pricing.add_argument("--on-demand", dest="spot", action="store_false", help="use an on-demand instance")
        p.add_argument("--type", help="instance type (skips the price list)")
        p.add_argument("--size", help="instance type group from the profile, e.g. small or full")
        p.add_argument("--max-hours", type=float, help="terminate after this many hours (default: the profile's)")
        p.add_argument("--owner", help="email for the wri:owner tag (default: your SSO email)")
        p.add_argument("--project", help="value for the wri:project tag (default: the profile's)")
        p.add_argument("--instance-profile", help="instance profile name (default: the one setup recorded)")
        p.add_argument(
            "--env",
            action="append",
            default=[],
            metavar="KEY=VALUE",
            help="environment variable for the job (repeatable)",
        )
        p.add_argument(
            "--terminate-when-done", action="store_true", help="terminate the instance when the command finishes"
        )
        p.add_argument("--no-connect", action="store_true", help="don't connect after launching")
        p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation; pick the cheapest type")

    p = sub.add_parser("launch", parents=[aws_options], help="launch an instance and connect to it")
    launch_options(p)
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser(
        "run",
        parents=[aws_options],
        usage="ec2-job run PROFILE [options] [-- COMMAND...]",
        help="launch an instance and run a command in tmux",
        description="Launch an instance and run a command in tmux. Everything after -- is the command "
        "(default: the profile's command). Example: ec2-job run hello-world --terminate-when-done -- echo hi",
    )
    launch_options(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("connect", parents=[aws_options], help="connect to an instance's tmux session")
    p.add_argument("instance_id", nargs="?", help="instance ID (default: your only instance, or pick one)")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("list", parents=[aws_options], help="list your running instances")
    p.add_argument("--all", action="store_true", help="include everyone's instances")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("terminate", parents=[aws_options], help="terminate an instance")
    p.add_argument("instance_id", nargs="?", help="instance ID (default: your only instance, or pick one)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.set_defaults(func=cmd_terminate)

    p = sub.add_parser("profiles", parents=[aws_options], help="list the built-in job profiles")
    p.set_defaults(func=cmd_profiles)

    p = sub.add_parser("setup", parents=[aws_options], help="set up an account for a profile (admins)")
    p.add_argument("job_profile", metavar="PROFILE", help="job profile to set up")
    p.add_argument("--instance-profile", help="existing instance profile to use (default: pick from a list)")
    p.add_argument("--reconfigure-network", action="store_true", help="choose the network again")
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
    try:
        return args.func(args)
    except UserError as e:
        print(f"Error: {e}", file=sys.stderr)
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
