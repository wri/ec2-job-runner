import io
import json
from datetime import UTC, datetime

import pytest
from botocore.exceptions import ClientError

from ec2_job_runner.aws import Identity, UserError, owner_from_identity, validate_owner
from ec2_job_runner.cli import (
    build_parser,
    command_to_script,
    launch_in_zones,
    parse_args,
    parse_latest,
    resolve_latest,
)
from ec2_job_runner.config import recipe_bucket_name
from ec2_job_runner.connect import build_start_session_command
from ec2_job_runner.instances import build_run_instances_request, latest_ami, make_tags
from ec2_job_runner.pricing import LaunchOption, build_options, parse_on_demand_price, zone_order
from ec2_job_runner.recipe import Latest, RecipeBucket, list_recipes, load_recipe
from ec2_job_runner.setup import (
    bucket_policy_statements,
    check_role,
    denied_by_bucket,
    find_bucket_policies,
    instance_profile_template,
    network_from_stack_outputs,
    network_template,
    pass_role_statement,
    public_subnets,
)

SSO_ARN = "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_LandResearchUser_abc/Jane.Doe@example.org"


# --- Identity and tags ---


def test_owner_from_sso_session():
    assert owner_from_identity(Identity("111111111111", SSO_ARN)) == "jane.doe@example.org"


def test_owner_not_email():
    arn = "arn:aws:sts::111111111111:assumed-role/SomeRole/botocore-session-1"
    assert owner_from_identity(Identity("111111111111", arn)) is None
    assert owner_from_identity(Identity("111111111111", "arn:aws:iam::111111111111:user/bob")) is None


def test_validate_owner():
    assert validate_owner(" Jane.Doe@Example.org ") == "jane.doe@example.org"
    with pytest.raises(UserError):
        validate_owner("jane")


def test_tags():
    tags = {
        t["Key"]: t["Value"]
        for t in make_tags(
            "hello-world", "jane.doe@example.org", "proj", "screen", now=datetime(2026, 11, 18, 9, 5, tzinfo=UTC)
        )
    }
    assert tags == {
        "Name": "hello-world-jane.doe-20261118-0905",
        "wri:owner": "jane.doe@example.org",
        "wri:project": "proj",
        "ec2-job-runner:recipe": "hello-world",
        "ec2-job-runner:multiplexer": "screen",
    }


# --- Recipes ---


def test_builtin_recipes_load():
    assert "hello-world" in list_recipes()
    for name in list_recipes():
        load_recipe(name)


def test_hello_world_recipe():
    recipe = load_recipe("hello-world")
    assert recipe.default_max_hours == 1
    assert "t3.micro" in recipe.all_instance_types
    assert "aws sts get-caller-identity" in recipe.default_command


def test_carbon_budget_recipe():
    recipe = load_recipe("carbon-budget")
    assert set(recipe.instance_types) == {"small", "full"}
    assert all(t.split(".")[0].endswith("d") for t in recipe.all_instance_types)  # local disks
    assert recipe.variables["CARBON_BUDGET_BRANCH"].default == "master"
    assert "CARBON_BUDGET_BRANCH" in recipe.setup_script and "run-model" in recipe.setup_script
    assert recipe.role_statements and not recipe.default_command


def test_solweig_gpu_recipe():
    recipe = load_recipe("solweig-gpu")
    assert recipe.project_tag == "solweig-gpu"
    assert recipe.ami_param.startswith("/aws/service/deeplearning/ami/x86_64/")
    assert all(t.startswith(("g4dn.", "g5.", "g6.")) for t in recipe.all_instance_types)  # NVIDIA GPU types
    assert recipe.variables["PIPELINE_COMMIT"].default == "latest"
    assert "PIPELINE_COMMIT" in recipe.setup_script and "/usr/local/bin/solweig-bench" in recipe.setup_script
    assert "SOLWEIG-GPU.git" not in recipe.setup_script  # uv fetches the model at the commit the lock pins
    assert recipe.default_command.startswith("solweig-bench ")
    # The public report: read, write and delete under it, and list it.
    report, listing = recipe.role_statements
    assert report["Action"] == ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    assert report["Resource"] == ["arn:aws:s3:::wri-cities-tcm/benchmarks/solweig-gpu/*"]
    assert listing["Action"] == ["s3:ListBucket"] and listing["Resource"] == ["arn:aws:s3:::wri-cities-tcm"]
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["benchmarks/solweig-gpu/*"]}}
    assert recipe.terminate_when_done is True


def test_solweig_gpu_setup_steps():
    recipe = load_recipe("solweig-gpu")
    prefixes = ("package-cache/", "measurements/")
    assert recipe.bucket == RecipeBucket(expire_days=90, list_prefixes=prefixes, write_prefixes=prefixes)
    assert recipe.variables["PIPELINE_COMMIT"].latest == Latest(file="code/latest", field="commit")
    assert all("package-cache" not in str(s["Resource"]) for s in recipe.role_statements)  # the recipe's bucket
    script = recipe.setup_script
    # The code comes first (the cache is keyed on its lock). The cache restores in the background from then on, and
    # uv waits for it; saved only after the GPU check.
    order = [
        'aws s3 cp --only-show-errors "$code_url/$commit/$f"',
        'lock_hash=$(sha256sum "$CODE_DIR/bench.py.lock"',
        'as_ubuntu solweig-package-cache restore "$package_cache_url" "$lock_hash"',
        "$APT update",
        'wait "$package_cache"',
        "~/.local/bin/uv run --locked --with",
        "bench.py --check-gpu",
        "as_ubuntu solweig-package-cache save",
    ]
    assert [script.index(s) for s in order] == sorted(script.index(s) for s in order)
    # Every step is timed, and every step that does something says so.
    steps = ["driver", "code", "apt", "uv", "scripts", "python-env", "gpu-check", "package-cache-save"]
    assert all(f"\nstep {s}\n" in script for s in steps)
    assert all(f"changed {s} " in script for s in ["code", "apt", "uv", "python-env"])


def test_unknown_recipe():
    with pytest.raises(UserError):
        load_recipe("../etc/passwd")


def _recipe_from_toml(monkeypatch, tmp_path, instance_toml: str):
    (tmp_path / "custom.toml").write_text(f'[instance]\n{instance_toml}\n[instance.types]\nsmall = ["t3.micro"]\n')
    monkeypatch.setattr("ec2_job_runner.recipe.resources.files", lambda package: tmp_path)
    return load_recipe("custom")


def test_recipe_ami_param(monkeypatch, tmp_path):
    param = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id"
    assert _recipe_from_toml(monkeypatch, tmp_path, f'ami_param = "{param}"').ami_param == param
    assert _recipe_from_toml(monkeypatch, tmp_path, "").ami_param is None
    with pytest.raises(UserError, match="ami_param"):
        _recipe_from_toml(monkeypatch, tmp_path, 'ami_param = "ami-0123456789abcdef0"')


def test_recipe_terminate_when_done(monkeypatch, tmp_path):
    assert load_recipe("hello-world").terminate_when_done is False
    assert _recipe_from_toml(monkeypatch, tmp_path, "[run]\nterminate_when_done = true").terminate_when_done is True
    with pytest.raises(UserError, match="terminate_when_done"):
        _recipe_from_toml(monkeypatch, tmp_path, '[run]\nterminate_when_done = "yes"')


@pytest.mark.parametrize(
    "flags, expected",
    [([], None), (["--terminate-when-done"], True), (["--keep-running"], False)],
)
def test_terminate_flags(flags, expected):
    assert parse_args(["run", "hello-world", *flags]).terminate_when_done is expected


def test_terminate_flags_conflict():
    with pytest.raises(SystemExit):
        parse_args(["run", "hello-world", "--terminate-when-done", "--keep-running"])


def test_latest_ami_uses_recipe_param_else_ubuntu():
    class FakeSsm:
        def get_parameter(self, Name):
            self.name = Name
            return {"Parameter": {"Value": "ami-123"}}

    ssm = FakeSsm()
    assert latest_ami(ssm, "arm64") == "ami-123"
    assert ssm.name == "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
    latest_ami(ssm, "amd64", "/custom/ami-id")
    assert ssm.name == "/custom/ami-id"


# --- Launch request ---


def test_run_instances_request_spot():
    request = build_run_instances_request(
        ami_id="ami-1",
        instance_type="t3.micro",
        subnet_id="subnet-1",
        security_group_id="sg-1",
        instance_profile="my-recipe",
        user_data="#!/bin/bash",
        spot=True,
        tags=[{"Key": "a", "Value": "b"}],
    )
    assert request["MetadataOptions"] == {
        "HttpTokens": "required",
        "HttpPutResponseHopLimit": 2,
        "HttpEndpoint": "enabled",
    }
    assert request["InstanceInitiatedShutdownBehavior"] == "terminate"
    assert request["InstanceMarketOptions"]["SpotOptions"]["SpotInstanceType"] == "one-time"
    assert request["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is True
    assert request["IamInstanceProfile"] == {"Name": "my-recipe"}
    assert "BlockDeviceMappings" not in request
    tagged = {spec["ResourceType"] for spec in request["TagSpecifications"]}
    assert tagged == {"instance", "volume", "network-interface", "spot-instances-request"}
    assert all(spec["Tags"] == [{"Key": "a", "Value": "b"}] for spec in request["TagSpecifications"])


def test_run_instances_request_on_demand_with_root_volume():
    request = build_run_instances_request(
        ami_id="ami-1",
        instance_type="r5d.xlarge",
        subnet_id="subnet-1",
        security_group_id="sg-1",
        instance_profile="p",
        user_data="",
        spot=False,
        tags=[],
        root_volume_gb=50,
    )
    assert "InstanceMarketOptions" not in request
    assert request["BlockDeviceMappings"][0]["Ebs"]["VolumeSize"] == 50
    assert {spec["ResourceType"] for spec in request["TagSpecifications"]} == {
        "instance",
        "volume",
        "network-interface",
    }


def test_start_session_command():
    command = build_start_session_command("i-123", "us-east-1", "land", "screen")
    assert command[:5] == ["aws", "ssm", "start-session", "--target", "i-123"]
    remote = json.loads(command[command.index("--parameters") + 1])["command"][0]
    # Waits for the job's session before attaching, so it doesn't start a second one.
    assert remote.startswith("n=0; until [ -e /var/lib/ec2-job-runner/job-started ]")
    assert remote.endswith("done; exec sudo -iu ubuntu screen -d -R -S job")
    assert command[-2:] == ["--profile", "land"]
    tmux = build_start_session_command("i-123", "us-east-1", None, "tmux")
    assert json.loads(tmux[tmux.index("--parameters") + 1])["command"][0].endswith(
        "done; exec sudo -iu ubuntu tmux new-session -A -s job"
    )
    none = build_start_session_command("i-123", "us-east-1", None, "none")
    assert json.loads(none[none.index("--parameters") + 1]) == {"command": ["sudo -iu ubuntu"]}


# --- Pricing ---


def test_parse_on_demand_price():
    product = {"terms": {"OnDemand": {"x": {"priceDimensions": {"y": {"pricePerUnit": {"USD": "0.0104000000"}}}}}}}
    assert parse_on_demand_price(product) == pytest.approx(0.0104)
    assert parse_on_demand_price({"terms": {}}) is None


def test_build_options_spot_picks_cheapest_zone():
    options = build_options(
        ["t3.micro", "t3.small"],
        spot=True,
        zones_by_type={"t3.micro": ["us-east-1a", "us-east-1b"], "t3.small": ["us-east-1a"]},
        on_demand={"t3.micro": 0.0104, "t3.small": 0.0208},
        spot_by_type_zone={
            ("t3.micro", "us-east-1a"): 0.004,
            ("t3.micro", "us-east-1b"): 0.003,
            ("t3.small", "us-east-1a"): 0.007,
        },
    )
    assert [(o.instance_type, o.availability_zone, o.price) for o in options] == [
        ("t3.micro", "us-east-1b", 0.003),
        ("t3.small", "us-east-1a", 0.007),
    ]
    assert options[0].savings == pytest.approx(1 - 0.003 / 0.0104)


def test_build_options_on_demand_skips_unoffered_types():
    options = build_options(
        ["t3.micro", "x9.huge"],
        spot=False,
        zones_by_type={"t3.micro": ["us-east-1c", "us-east-1d"], "x9.huge": []},
        on_demand={"t3.micro": 0.0104},
        spot_by_type_zone={},
    )
    assert [(o.instance_type, o.availability_zone, o.price) for o in options] == [("t3.micro", "us-east-1c", 0.0104)]


# --- Setup ---


def test_zone_order_starts_with_chosen_zone_then_cheapest():
    option = LaunchOption("r5ad.xlarge", "us-east-1a", True, 0.05, 0.3)
    spot = {
        ("r5ad.xlarge", "us-east-1a"): 0.05,
        ("r5ad.xlarge", "us-east-1b"): 0.08,
        ("r5ad.xlarge", "us-east-1c"): 0.06,
    }
    zones = ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d"]
    assert zone_order(option, zones, spot) == [
        ("us-east-1a", 0.05),
        ("us-east-1c", 0.06),
        ("us-east-1b", 0.08),
        ("us-east-1d", None),
    ]
    on_demand = LaunchOption("r5ad.xlarge", "us-east-1b", False, 0.3, 0.3)
    assert zone_order(on_demand, ["us-east-1a", "us-east-1b"], {}) == [("us-east-1b", 0.3), ("us-east-1a", 0.3)]


class FakeEc2:
    """run_instances with no capacity in some zones (identified by subnet)."""

    def __init__(self, full: set[str]):
        self.full, self.tried = full, []

    def run_instances(self, SubnetId, **kw):
        self.tried.append(SubnetId)
        if SubnetId in self.full:
            error = {"Code": "InsufficientInstanceCapacity", "Message": "none"}
            raise ClientError({"Error": error}, "RunInstances")
        return {"Instances": [{"InstanceId": f"i-{SubnetId}"}]}


def test_launch_falls_back_to_other_zones(capsys):
    option = LaunchOption("r5ad.xlarge", "a", True, 0.05, 0.3)
    zones = [("a", 0.05), ("b", 0.06), ("c", None)]
    ec2 = FakeEc2(full={"a"})
    assert launch_in_zones(ec2, option, zones, lambda z: {"SubnetId": z}) == "i-b"
    assert ec2.tried == ["a", "b"]
    assert "No r5ad.xlarge capacity in a right now. Trying b ($0.0600/h)." in capsys.readouterr().out
    with pytest.raises(UserError, match="No spot r5ad.xlarge capacity in any of this account's zones \\(a, b, c\\)"):
        launch_in_zones(FakeEc2(full={"a", "b", "c"}), option, zones, lambda z: {"SubnetId": z})


def test_network_template_and_outputs():
    template = network_template(["us-east-1a", "us-east-1b"])
    resources = template["Resources"]
    assert resources["Subnet1"]["Properties"]["CidrBlock"] == "10.42.16.0/20"
    assert resources["SecurityGroup"]["Properties"].get("SecurityGroupIngress") is None
    outputs = [
        {"OutputKey": "VpcId", "OutputValue": "vpc-1"},
        {"OutputKey": "SecurityGroupId", "OutputValue": "sg-1"},
        {"OutputKey": "Subnet0", "OutputValue": "subnet-a", "Description": "us-east-1a"},
        {"OutputKey": "Subnet1", "OutputValue": "subnet-b", "Description": "us-east-1b"},
    ]
    network = network_from_stack_outputs(outputs)
    assert network.subnets == {"us-east-1a": "subnet-a", "us-east-1b": "subnet-b"}
    assert network.security_group_id == "sg-1"


def test_public_subnets_uses_explicit_then_main_table():
    subnets = [
        {"SubnetId": "s-explicit-public", "VpcId": "v1"},
        {"SubnetId": "s-explicit-private", "VpcId": "v1"},
        {"SubnetId": "s-main", "VpcId": "v1"},
    ]
    tables = [
        {
            "VpcId": "v1",
            "Associations": [{"Main": True}],
            "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1"}],
        },
        {
            "VpcId": "v1",
            "Associations": [{"SubnetId": "s-explicit-public"}],
            "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1"}],
        },
        {
            "VpcId": "v1",
            "Associations": [{"SubnetId": "s-explicit-private"}],
            "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"}],
        },
    ]
    assert [s["SubnetId"] for s in public_subnets(subnets, tables)] == ["s-explicit-public", "s-main"]


def test_pass_role_statement():
    statement = pass_role_statement("arn:aws:iam::111111111111:role/r", "hello-world")
    assert statement["Sid"] == "EC2JobRunnerPassRoleHelloWorld"
    assert statement["Condition"] == {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}


# --- CLI parsing ---


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["run", "hello-world", "--terminate-when-done", "--", "echo", "a b"], ["echo", "a b"]),
        (["run", "hello-world", "--", "cd x && make"], ["cd x && make"]),
        (["run", "hello-world"], []),
    ],
)
def test_run_command_parsing(argv, expected):
    args = parse_args(argv)
    assert args.command == expected
    assert args.recipe == "hello-world"


def test_run_options_after_recipe():
    args = parse_args(["run", "hello-world", "--terminate-when-done", "--spot", "--", "echo"])
    assert args.terminate_when_done is True
    assert args.spot is True


def test_command_only_for_run():
    with pytest.raises(SystemExit):
        parse_args(["launch", "hello-world", "--", "echo"])


def test_command_to_script():
    assert command_to_script(["echo", "a b"]) == "echo 'a b'"
    assert command_to_script(["cd x && make"]) == "cd x && make"
    assert command_to_script([]) == ""


def test_aws_profile_before_or_after_subcommand():
    assert build_parser().parse_args(["--aws-profile", "land", "list"]).aws_profile == "land"
    assert build_parser().parse_args(["list", "--aws-profile", "land"]).aws_profile == "land"


def test_account_label():
    assert Identity("111111111111", SSO_ARN).account_label == "111111111111"
    assert Identity("111111111111", SSO_ARN, "land-research").account_label == "land-research (111111111111)"


def test_permission_set():
    arn = "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_My_Admin_Set_87bdc7cadd56d679/jane@example.org"
    assert Identity("111111111111", arn).permission_set == "My_Admin_Set"
    assert Identity("111111111111", "arn:aws:iam::111111111111:user/bob").permission_set is None


def test_instance_profile_template():
    template = instance_profile_template("hello-world")
    role = template["Resources"]["Role"]["Properties"]
    assert role["RoleName"] == "ec2-job-runner-hello-world"
    assert role["Path"] == "/ec2-job-runner/"
    assert role["ManagedPolicyArns"] == ["arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"]
    assert "Policies" not in role
    profile = template["Resources"]["InstanceProfile"]["Properties"]
    assert profile["InstanceProfileName"] == "ec2-job-runner-hello-world"
    assert profile["Roles"] == [{"Ref": "Role"}]


def test_instance_profile_template_with_recipe_statements():
    statements = load_recipe("carbon-budget").role_statements
    role = instance_profile_template("carbon-budget", statements)["Resources"]["Role"]["Properties"]
    assert role["Policies"] == [
        {"PolicyName": "carbon-budget", "PolicyDocument": {"Version": "2012-10-17", "Statement": statements}}
    ]


def test_instance_profile_template_with_recipe_bucket():
    tags = [{"Key": "wri:owner", "Value": "jane.doe@example.org"}, {"Key": "wri:project", "Value": "x"}]
    bucket = {"name": "ec2-job-runner-x-111111111111-us-east-1", "expire_days": 90, "tags": tags}
    template = instance_profile_template("x", [], bucket)
    props = template["Resources"]["Bucket"]["Properties"]
    assert props["BucketName"] == bucket["name"] and props["Tags"] == tags
    assert all(props["PublicAccessBlockConfiguration"].values()) and len(props["PublicAccessBlockConfiguration"]) == 4
    assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"] == {
        "SSEAlgorithm": "AES256"
    }
    rules = {r["Id"]: r for r in props["LifecycleConfiguration"]["Rules"]}
    assert rules["ExpireObjects"]["ExpirationInDays"] == 90
    assert rules["AbortIncompleteUploads"]["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}
    [policy] = template["Resources"]["Role"]["Properties"]["Policies"]
    assert policy["PolicyDocument"]["Statement"] == [
        {
            "Sid": "RecipeBucket",
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:PutObject"],
            "Resource": {"Fn::Sub": "${Bucket.Arn}/*"},
        }
    ]
    assert template["Outputs"]["BucketName"] == {"Value": {"Ref": "Bucket"}}
    # Without expire_days, only the rule for unfinished uploads.
    no_expiry = instance_profile_template("x", [], {**bucket, "expire_days": None})["Resources"]["Bucket"]
    assert [r["Id"] for r in no_expiry["Properties"]["LifecycleConfiguration"]["Rules"]] == ["AbortIncompleteUploads"]
    assert "Bucket" not in instance_profile_template("x")["Resources"]
    # With list_prefixes, listing limited to them.
    listing = instance_profile_template("x", [], {**bucket, "list_prefixes": ["cache/", "logs/"]})
    [policy] = listing["Resources"]["Role"]["Properties"]["Policies"]
    assert policy["PolicyDocument"]["Statement"][1] == {
        "Sid": "ListRecipeBucket",
        "Effect": "Allow",
        "Action": "s3:ListBucket",
        "Resource": {"Fn::GetAtt": ["Bucket", "Arn"]},
        "Condition": {"StringLike": {"s3:prefix": ["cache/*", "logs/*"]}},
    }
    # With write_prefixes, reads anywhere but writes only there.
    writing = instance_profile_template("x", [], {**bucket, "write_prefixes": ["cache/", "logs/"]})
    [policy] = writing["Resources"]["Role"]["Properties"]["Policies"]
    assert policy["PolicyDocument"]["Statement"] == [
        {
            "Sid": "ReadRecipeBucket",
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": {"Fn::Sub": "${Bucket.Arn}/*"},
        },
        {
            "Sid": "WriteRecipeBucket",
            "Effect": "Allow",
            "Action": "s3:PutObject",
            "Resource": [{"Fn::Sub": "${Bucket.Arn}/cache/*"}, {"Fn::Sub": "${Bucket.Arn}/logs/*"}],
        },
    ]


def test_recipe_bucket(monkeypatch, tmp_path):
    assert load_recipe("hello-world").bucket is None
    assert _recipe_from_toml(monkeypatch, tmp_path, "[bucket]").bucket == RecipeBucket()
    assert _recipe_from_toml(monkeypatch, tmp_path, "[bucket]\nexpire_days = 7").bucket == RecipeBucket(7)
    listing = _recipe_from_toml(monkeypatch, tmp_path, '[bucket]\nlist_prefixes = ["a/"]').bucket
    assert listing == RecipeBucket(list_prefixes=("a/",))
    writing = _recipe_from_toml(monkeypatch, tmp_path, '[bucket]\nwrite_prefixes = ["a/", "b/"]').bucket
    assert writing == RecipeBucket(write_prefixes=("a/", "b/"))
    for key in ("list_prefixes", "write_prefixes"):
        for bad in ('"a/"', '["a"]', "[1]"):
            with pytest.raises(UserError, match=key):
                _recipe_from_toml(monkeypatch, tmp_path, f"[bucket]\n{key} = {bad}")
    for bad in ("0", "1.5", '"7"'):
        with pytest.raises(UserError, match="expire_days"):
            _recipe_from_toml(monkeypatch, tmp_path, f"[bucket]\nexpire_days = {bad}")
    assert recipe_bucket_name("solweig-gpu", "540362055257", "us-east-1") == (
        "ec2-job-runner-solweig-gpu-540362055257-us-east-1"
    )
    with pytest.raises(UserError, match="too long"):
        recipe_bucket_name("a-very-long-recipe-name-indeed", "540362055257", "ap-southeast-2")


LATEST_TOML = '[bucket]\n[variables.COMMIT]\ndefault = "latest"\nlatest = { file = "code/latest", field = "commit" }'


def test_recipe_variable_latest(monkeypatch, tmp_path):
    recipe = _recipe_from_toml(monkeypatch, tmp_path, LATEST_TOML)
    assert recipe.variables["COMMIT"].latest == Latest(file="code/latest", field="commit")
    plain = _recipe_from_toml(monkeypatch, tmp_path, '[bucket]\n[variables.X]\nlatest = { file = "x" }')
    assert plain.variables["X"].latest == Latest(file="x", field="value")
    with pytest.raises(UserError, match="needs \\[bucket\\]"):
        _recipe_from_toml(monkeypatch, tmp_path, LATEST_TOML.removeprefix("[bucket]\n"))
    for bad in ('"code/latest"', "{ field = 'commit' }", '{ file = "/code/latest" }', '{ file = "" }'):
        with pytest.raises(UserError, match="latest must be"):
            _recipe_from_toml(monkeypatch, tmp_path, f"[bucket]\n[variables.X]\nlatest = {bad}")


def test_parse_latest():
    latest = Latest(file="code/latest", field="commit")
    text = '{"author": "Jane Doe", "commit": " abc123 ", "date": "2026-12-08", "subject": "Fix it"}'
    assert list(parse_latest(text, latest, "s3://b/code/latest").items()) == [
        ("commit", "abc123"),
        ("author", "Jane Doe"),
        ("date", "2026-12-08"),
        ("subject", "Fix it"),
    ]
    assert parse_latest("abc123\n", latest, "s3://b/code/latest") == {"commit": "abc123"}  # one line of text
    for bad in ("two words", "", '{"author": "x"}', '{"commit": ""}', '["abc123"]'):
        with pytest.raises(UserError, match="s3://b/code/latest"):
            parse_latest(bad, latest, "s3://b/code/latest")


class _FakeS3:
    def __init__(self, objects: dict[str, str]):
        self.objects = objects

    def get_object(self, Bucket, Key):  # noqa: N803 (boto3's names)
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key].encode())}


def test_resolve_latest(monkeypatch, tmp_path, capsys):
    recipe = _recipe_from_toml(monkeypatch, tmp_path, LATEST_TOML)
    s3 = _FakeS3({"code/latest": '{"commit": "abc123", "author": "Jane Doe", "subject": "Fix it"}'})
    # No terminal (or --yes): shows what "latest" is and uses it, without asking.
    monkeypatch.setattr("ec2_job_runner.ui.can_ask", lambda: False)
    env = {"COMMIT": "latest", "OTHER": "latest"}
    resolve_latest(recipe, env, s3, "bucket")
    assert env == {"COMMIT": "abc123", "OTHER": "latest"}
    out = capsys.readouterr().out
    assert "abc123" in out and "s3://bucket/code/latest" in out and "author: Jane Doe" in out
    # A value that isn't "latest" is left alone, and nothing is read.
    env = {"COMMIT": "def456"}
    resolve_latest(recipe, env, _FakeS3({}), "bucket")
    assert env == {"COMMIT": "def456"}
    # With a terminal, it asks; no stops the launch.
    monkeypatch.setattr("ec2_job_runner.ui.can_ask", lambda: True)
    monkeypatch.setattr("ec2_job_runner.ui.confirm", lambda message, default=True: False)
    with pytest.raises(UserError, match="--env COMMIT="):
        resolve_latest(recipe, {"COMMIT": "latest"}, s3, "bucket")
    monkeypatch.setattr("ec2_job_runner.ui.confirm", lambda message, default=True: True)
    env = {"COMMIT": "latest"}
    resolve_latest(recipe, env, s3, "bucket")
    assert env == {"COMMIT": "abc123"}
    # Nothing uploaded yet.
    with pytest.raises(UserError, match="NoSuchKey.*--env COMMIT="):
        resolve_latest(recipe, {"COMMIT": "latest"}, _FakeS3({}), "bucket")


def test_bucket_policy_statements_only_for_other_accounts_buckets():
    role = "arn:aws:iam::1:role/ec2-job-runner/ec2-job-runner-x"
    statements = [
        {
            "Sid": "List",
            "Effect": "Allow",
            "Action": ["s3:ListBucket"],
            "Resource": ["arn:aws:s3:::a", "arn:aws:s3:::b"],
        },
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::a/*"},
        {"Effect": "Allow", "Action": "ec2:DescribeInstances", "Resource": "*"},
    ]
    assert bucket_policy_statements(role, statements, skip_buckets={"b"}) == {
        "a": [
            {
                "Sid": "EC2JobRunnerList",
                "Effect": "Allow",
                "Principal": {"AWS": role},
                "Action": ["s3:ListBucket"],
                "Resource": "arn:aws:s3:::a",
            },
            {"Effect": "Allow", "Principal": {"AWS": role}, "Action": "s3:GetObject", "Resource": "arn:aws:s3:::a/*"},
        ]
    }


class FakeRoleIam:
    def __init__(self, denied: set[tuple[str, str]], ssm_core: bool = True):
        self.denied, self.ssm_core = denied, ssm_core

    def list_attached_role_policies(self, RoleName):
        arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore" if self.ssm_core else "arn:aws:iam::1:policy/x"
        return {"AttachedPolicies": [{"PolicyArn": arn}]}

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ResourceArns, **kw):
        def decision(action, arn):
            return "implicitDeny" if (action, arn) in self.denied else "allowed"

        return {
            "EvaluationResults": [
                {
                    "EvalActionName": a,
                    "EvalResourceName": "*",
                    "EvalDecision": "n/a",
                    "ResourceSpecificResults": [
                        {"EvalResourceName": r, "EvalResourceDecision": decision(a, r)} for r in ResourceArns
                    ],
                }
                for a in ActionNames
            ]
        }


def test_check_role_reports_missing_recipe_permissions():
    role = {"RoleName": "r", "Arn": "arn:aws:iam::1:role/r"}
    statements = [{"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": ["arn:aws:s3:::a/*", "arn:aws:s3:::b/*"]}]
    assert check_role(FakeRoleIam(set()), role, statements) == []
    [warning] = check_role(FakeRoleIam({("s3:GetObject", "arn:aws:s3:::b/*")}), role, statements)
    assert "s3:GetObject on arn:aws:s3:::b/*" in warning
    [warning] = check_role(FakeRoleIam(set(), ssm_core=False), role, [])
    assert "AmazonSSMManagedInstanceCore" in warning
    # A statement with a condition isn't checked: the simulator lacks the request's context.
    listing = {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": ["arn:aws:s3:::b"], "Condition": {"x": {}}}
    assert check_role(FakeRoleIam({("s3:ListBucket", "arn:aws:s3:::b")}), role, [listing]) == []


class FakeOwnerSession:
    """sts and s3 for an account that owns some buckets; S3 refuses others because of ExpectedBucketOwner."""

    def __init__(self, account: str, policies: dict[str, str | None]):
        self.account, self.policies = account, policies

    def client(self, name):
        return self

    def get_caller_identity(self):
        return {"Account": self.account}

    def get_bucket_policy(self, Bucket, ExpectedBucketOwner):
        assert ExpectedBucketOwner == self.account
        if Bucket not in self.policies:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetBucketPolicy")
        if self.policies[Bucket] is None:
            raise ClientError({"Error": {"Code": "NoSuchBucketPolicy"}}, "GetBucketPolicy")
        return {"Policy": self.policies[Bucket]}


def test_find_bucket_policies_uses_the_owning_account():
    main = FakeOwnerSession("1", {"a": "{policy a}", "b": None})
    prod = FakeOwnerSession("2", {"c": "{policy c}"})
    assert find_bucket_policies([main, prod], ["a", "b", "c", "d"]) == {
        "a": ("1", "{policy a}"),
        "b": ("1", None),
        "c": ("2", "{policy c}"),
    }


def test_denied_by_bucket():
    entries = [{"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "arn:aws:s3:::b/*"}]
    # No bucket policy: nothing is allowed across accounts, so no need to simulate.
    assert denied_by_bucket(None, "arn:aws:iam::1:role/r", entries, "2", None) == ["s3:GetObject on arn:aws:s3:::b/*"]
    iam = FakeRoleIam({("s3:GetObject", "arn:aws:s3:::b/*")})
    assert denied_by_bucket(iam, "arn:aws:iam::1:role/r", entries, "2", "{}") == ["s3:GetObject on arn:aws:s3:::b/*"]
    assert denied_by_bucket(FakeRoleIam(set()), "arn:aws:iam::1:role/r", entries, "2", "{}") == []


def test_pass_role_statement_covers_all_created_roles():
    arn = "arn:aws:iam::111111111111:role/ec2-job-runner/ec2-job-runner-hello-world"
    statement = pass_role_statement(arn, "hello-world")
    assert statement["Resource"] == "arn:aws:iam::111111111111:role/ec2-job-runner/*"
    assert statement["Sid"] == "EC2JobRunnerPassRoles"


# --- Permission set check ---


class FakeIam:
    """list_roles and simulate_principal_policy, with LandResearchUser missing iam:PassRole."""

    def __init__(self, denied: dict[str, set[str]]):
        self.denied = denied
        self.roles = [
            {"RoleName": f"AWSReservedSSO_{name}_0123456789abcdef", "Arn": f"arn:aws:iam::1:role/sso/{name}"}
            for name in denied
        ] + [{"RoleName": "not-a-permission-set", "Arn": "arn:aws:iam::1:role/x"}]

    def get_paginator(self, name):
        assert name == "list_roles"
        roles = self.roles
        return type("P", (), {"paginate": lambda self, **kw: [{"Roles": roles}]})()

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, **kw):
        name = PolicySourceArn.rsplit("/", 1)[-1]
        return {
            "EvaluationResults": [
                {"EvalActionName": a, "EvalDecision": "implicitDeny" if a in self.denied[name] else "allowed"}
                for a in ActionNames
            ]
        }


def test_sso_permission_set_roles():
    from ec2_job_runner.setup import sso_permission_set_roles

    iam = FakeIam({"LandResearchUser": set(), "My_Set": set()})
    assert list(sso_permission_set_roles(iam)) == ["LandResearchUser", "My_Set"]


def test_check_access_reports_missing_pass_role(capsys):
    from ec2_job_runner.setup import check_access

    iam = FakeIam({"LandResearchUser": {"iam:PassRole"}, "Admin": set()})
    role = "arn:aws:iam::111111111111:role/ec2-job-runner/ec2-job-runner-hello-world"
    assert check_access(iam, "hello-world", role, ["LandResearchUser", "Admin"]) == ["LandResearchUser", "Admin"]
    out = capsys.readouterr().out
    assert "✓ Admin can launch hello-world" in out
    assert "✗ LandResearchUser can't pass the role to EC2" in out
    assert "the LandResearchUser permission set" in out
    assert '"Resource": "arn:aws:iam::111111111111:role/ec2-job-runner/*"' in out


def test_check_access_rejects_unknown_and_skips_without_choice(capsys):
    from ec2_job_runner.setup import check_access

    iam = FakeIam({"LandResearchUser": set()})
    with pytest.raises(UserError, match="Not assigned to this account: Nope"):
        check_access(iam, "hello-world", "arn:r", ["Nope"])
    assert check_access(iam, "hello-world", "arn:r", []) == []  # no terminal to ask in
    assert "None chosen" in capsys.readouterr().out


def test_settings_ignore_unknown_keys():
    from ec2_job_runner.config import RecipeAccountConfig, _from_dict

    config = _from_dict(RecipeAccountConfig, {"instance_profile": "p", "permission_sets": ["A"]})
    assert config == RecipeAccountConfig(instance_profile="p")


# --- Closing the session when the instance shuts down ---


class _FakeEC2:
    def __init__(self, states):
        self.states = list(states)

    def describe_instances(self, InstanceIds):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(state, Exception):
            raise state
        return {"Reservations": [{"Instances": [{"State": {"Name": state}}]}]}


def _sleeper():
    import subprocess
    import sys

    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])


def test_watch_instance_ends_session_when_instance_shuts_down(monkeypatch):
    import threading

    from ec2_job_runner import connect as connect_module

    monkeypatch.setattr(connect_module, "WATCH_SECONDS", 0.01)
    ec2 = _FakeEC2(["running", RuntimeError("expired sign-in"), "running", "shutting-down"])
    process = _sleeper()
    state = connect_module.watch_instance(ec2, "i-123", process, threading.Event())
    assert state == "shutting-down"
    assert process.wait(timeout=5) != 0


def test_watch_instance_stops_when_session_ends(monkeypatch):
    import threading

    from ec2_job_runner import connect as connect_module

    monkeypatch.setattr(connect_module, "WATCH_SECONDS", 0.01)
    done = threading.Event()
    done.set()
    process = _sleeper()
    try:
        assert connect_module.watch_instance(_FakeEC2(["shutting-down"]), "i-123", process, done) is None
        assert process.poll() is None
    finally:
        process.kill()


@pytest.mark.skipif(__import__("os").name == "nt", reason="uses ps")
def test_end_session_stops_child_processes():
    import subprocess
    import sys
    import time

    from ec2_job_runner.connect import end_session

    # Like the AWS CLI running the Session Manager plugin: a parent that waits on a child.
    parent = subprocess.Popen(
        [sys.executable, "-c", "import subprocess; subprocess.run(['sleep', '30'])"],
    )
    time.sleep(0.5)
    children = subprocess.run(["pgrep", "-P", str(parent.pid)], capture_output=True, text=True).stdout.split()
    assert children
    end_session(parent)
    parent.wait(timeout=5)
    time.sleep(0.2)
    assert subprocess.run(["ps", "-p", children[0]], capture_output=True).returncode != 0


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (0, "0m"),
        (59, "0m"),
        (45 * 60, "45m"),
        (3600, "1h 00m"),
        (2 * 3600 + 5 * 60 + 30, "2h 05m"),
        (36 * 3600, "36h 00m"),
    ],
)
def test_format_duration(seconds, expected):
    from ec2_job_runner.instances import format_duration

    assert format_duration(seconds) == expected
