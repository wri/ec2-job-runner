import pytest

from ec2_job_runner import ui
from ec2_job_runner.aws import UserError, validate_owner
from ec2_job_runner.cli import launch_rerun, parse_args, resolve_aws_profile, resolve_recipe, setup_rerun

CHOICES = [("Spot", True), ("On-demand", False)]


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch):
    """Tests never have a terminal, so any attempt to prompt shows up as the no-default error."""
    monkeypatch.setattr(ui, "interactive", lambda: False)
    monkeypatch.setattr(ui, "assume_yes", False)


def test_resolve_choice_uses_flag(capsys):
    assert ui.resolve_choice("Pricing", False, CHOICES, flag="--on-demand") is False
    assert "On-demand  (--on-demand)" in capsys.readouterr().out


def test_resolve_choice_single_choice_needs_no_prompt(capsys):
    assert ui.resolve_choice("Size", None, [("small", "small")], flag="--size") == "small"
    assert "only option" in capsys.readouterr().out


def test_resolve_choice_falls_back_to_default(capsys):
    choice = ui.resolve_choice("Type", None, [("a", 1), ("b", 2)], flag="--type", default=2, default_reason="cheapest")
    assert choice == 2
    assert "cheapest; change with --type" in capsys.readouterr().out


def test_resolve_choice_without_default_names_the_flag():
    with pytest.raises(UserError, match="--spot or --on-demand"):
        ui.resolve_choice("Pricing", None, CHOICES, flag="--spot or --on-demand")


def test_resolve_choice_with_yes_takes_default_even_with_terminal(monkeypatch):
    monkeypatch.setattr(ui, "interactive", lambda: True)
    monkeypatch.setattr(ui, "assume_yes", True)
    assert ui.resolve_choice("Type", None, [("a", 1), ("b", 2)], flag="--type", default=1) == 1


def test_resolve_value(capsys):
    assert ui.resolve_value("Max runtime", None, 4, flag="--max-hours") == 4
    assert ui.resolve_value("Max runtime", 2.5, 4, flag="--max-hours") == 2.5
    out = capsys.readouterr().out
    assert "default; change with --max-hours" in out
    assert "2.5  (--max-hours)" in out


def test_resolve_text_validates_flag_and_requires_value():
    assert ui.resolve_text("Owner", " A@WRI.org ", flag="--owner", validate=validate_owner) == "a@wri.org"
    with pytest.raises(UserError, match="email"):
        ui.resolve_text("Owner", "nope", flag="--owner", validate=validate_owner)
    with pytest.raises(UserError, match="--owner"):
        ui.resolve_text("Owner", None, flag="--owner")
    assert ui.resolve_text("Owner", None, flag="--owner", default="b@wri.org") == "b@wri.org"


def test_confirm_with_yes_skips_prompt(monkeypatch):
    monkeypatch.setattr(ui, "assume_yes", True)
    assert ui.confirm("Launch?") is True


def test_rerun_quotes_and_skips_empty_values():
    rerun = ui.Rerun("ec2-job").flag("--aws-profile", None).add("run").flag("--x", False).flag("--env", "A=b c")
    assert rerun.text() == "ec2-job run --env 'A=b c'"


def test_launch_rerun_includes_choices_but_not_defaults_or_yes():
    args = parse_args(
        [
            "--aws-profile",
            "land",
            "run",
            "hello-world",
            "--env",
            "N=1",
            "--yes",
            "--terminate-when-done",
            "--",
            "echo",
            "hi there",
        ]
    )
    rerun = launch_rerun(args, spot=True, instance_type="t3.micro", owner=None, command_words=args.command)
    assert rerun.text() == (
        "ec2-job --aws-profile land run hello-world --spot --type t3.micro --env N=1 --terminate-when-done "
        "-- echo 'hi there'"
    )


def test_launch_rerun_keeps_keep_running():
    args = parse_args(["run", "solweig-gpu", "--keep-running"])
    rerun = launch_rerun(args, spot=False, instance_type="g4dn.xlarge", owner=None, command_words=args.command)
    assert rerun.text() == "ec2-job run solweig-gpu --on-demand --type g4dn.xlarge --keep-running"


def test_launch_rerun_keeps_overrides():
    args = parse_args(
        ["launch", "hello-world", "--max-hours", "2.0", "--project", "p", "--multiplexer", "none", "--no-connect"]
    )
    rerun = launch_rerun(args, spot=False, instance_type="t3.small", owner="a@wri.org", command_words=[])
    assert rerun.text() == (
        "ec2-job launch hello-world --on-demand --type t3.small --max-hours 2 --owner a@wri.org --project p "
        "--multiplexer none --no-connect"
    )


def test_setup_rerun():
    args = parse_args(["setup", "hello-world", "--region", "us-west-2"])
    rerun = setup_rerun(args, network_flags=["--vpc-id", "vpc-123"], instance_profile="MyProfile")
    assert rerun.text() == "ec2-job --region us-west-2 setup hello-world --vpc-id vpc-123 --instance-profile MyProfile"


def _no_listing():
    raise AssertionError("profiles shouldn't be listed")


def test_aws_profile_flag_wins_and_goes_in_rerun():
    assert resolve_aws_profile("land", {"AWS_PROFILE": "other"}, _no_listing) == ("land", "land")


def test_aws_profile_from_env_is_noted_but_left_out_of_rerun(capsys):
    assert resolve_aws_profile(None, {"AWS_PROFILE": "land"}, _no_listing) == (None, None)
    assert "land" in capsys.readouterr().out


def test_aws_profile_default_or_env_keys_need_no_prompt():
    assert resolve_aws_profile(None, {}, lambda: ["default", "land"]) == (None, None)
    assert resolve_aws_profile(None, {"AWS_ACCESS_KEY_ID": "x"}, _no_listing) == (None, None)


def test_aws_profile_only_profile_is_used_and_goes_in_rerun():
    assert resolve_aws_profile(None, {}, lambda: ["land"]) == ("land", "land")


def test_aws_profile_without_default_or_terminal_names_the_flag():
    with pytest.raises(UserError, match="--aws-profile"):
        resolve_aws_profile(None, {}, lambda: ["land", "land-admin"])
    with pytest.raises(UserError, match="aws configure sso"):
        resolve_aws_profile(None, {}, lambda: [])


def test_setup_recipe_is_optional_and_picked(monkeypatch):
    import ec2_job_runner.cli as cli

    args = parse_args(["setup"])
    assert args.recipe is None
    monkeypatch.setattr(cli, "list_recipes", lambda: ["hello-world"])
    assert resolve_recipe(args).name == "hello-world"
    assert args.recipe == "hello-world"
    monkeypatch.setattr(cli, "list_recipes", lambda: ["carbon-budget", "hello-world"])
    monkeypatch.setattr(cli, "load_recipe", lambda name: type("R", (), {"description": "", "name": name})())
    with pytest.raises(UserError, match="RECIPE"):
        resolve_recipe(parse_args(["setup"]))


def test_setup_rerun_after_creating_the_role():
    args = parse_args(["setup", "hello-world"])
    rerun = setup_rerun(args, network_flags=[], instance_profile="ec2-job-runner-hello-world", created=True)
    assert rerun.text() == "ec2-job setup hello-world --create-instance-profile"


def test_setup_profile_flags_are_exclusive():
    with pytest.raises(SystemExit):
        parse_args(["setup", "hello-world", "--instance-profile", "x", "--create-instance-profile"])


def test_setup_rerun_keeps_reconfigure():
    args = parse_args(["setup", "hello-world", "--reconfigure"])
    rerun = setup_rerun(args, network_flags=["--network", "create"], instance_profile="p", created=True)
    assert rerun.text() == "ec2-job setup hello-world --reconfigure --network create --create-instance-profile"


def test_setup_rerun_lists_permission_sets():
    args = parse_args(["setup", "hello-world", "--permission-set", "A"])
    assert args.permission_set == ["A"]
    rerun = setup_rerun(args, network_flags=[], instance_profile="p", permission_sets=["A", "B"])
    assert rerun.text() == "ec2-job setup hello-world --instance-profile p --permission-set A --permission-set B"


def test_setup_rerun_lists_bucket_profiles():
    args = parse_args(["setup", "carbon-budget", "--bucket-profile", "main"])
    assert args.bucket_profile == ["main"]
    rerun = setup_rerun(args, network_flags=[], instance_profile="p", bucket_profiles=["main", "prod"])
    assert (
        rerun.text() == "ec2-job setup carbon-budget --instance-profile p --bucket-profile main --bucket-profile prod"
    )


def test_resolve_multi_without_terminal_returns_empty():
    assert ui.resolve_multi("Sets", [], ["A", "B"], flag="--x") == []
    assert ui.resolve_multi("Sets", [], ["A", "B"], flag="--x", default=["B"]) == ["B"]


def test_recipe_variables_use_env_flag_else_default(capsys):
    from ec2_job_runner.cli import resolve_env
    from ec2_job_runner.recipe import load_recipe

    recipe = load_recipe("carbon-budget")
    assert resolve_env(recipe, []) == {"CARBON_BUDGET_BRANCH": "master"}
    assert "change with --env CARBON_BUDGET_BRANCH=..." in capsys.readouterr().out
    env = resolve_env(recipe, ["CARBON_BUDGET_BRANCH=v2", "X=1"])
    assert env == {"CARBON_BUDGET_BRANCH": "v2", "X": "1"}
