"""`ec2-job setup`: one-time setup of an account for a recipe (admin only).

1. Network (shared by all recipes): create a small dedicated VPC with CloudFormation, or use public subnets in an
   existing VPC plus a security group with no inbound rules.
2. Instance profile for this recipe: create a role with CloudFormation (stack ec2-job-runner-recipe-<recipe>), with
   the recipe's [role] statements, or choose an existing instance profile.
3. Record both in SSM parameters, which users read.
4. Check the SSO permission sets you choose can launch the recipe, and print the iam:PassRole statement for any
   that can't.
5. For buckets in other accounts, check their bucket policies let the role in (with profiles for those accounts), and
   print the statements to add where they don't.
"""

from __future__ import annotations

import json
import re

from botocore.exceptions import BotoCoreError, ClientError, WaiterError
from rich.markup import escape

from . import ui
from .aws import UserError, make_session
from .config import (
    NETWORK_PARAM,
    NetworkConfig,
    RecipeAccountConfig,
    load_recipe_config,
    read_param,
    recipe_param,
    save_network,
    save_recipe_config,
)

NETWORK_STACK = "ec2-job-runner-network"
SECURITY_GROUP_NAME = "ec2-job-runner"
ROLE_PATH = "/ec2-job-runner/"
SSM_CORE_POLICY = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"


# --- Network -----------------------------------------------------------------------------------------------


def network_template(zones: list[str], cidr_prefix: str = "10.42") -> dict:
    """CloudFormation template: a VPC with one public subnet per zone, an S3 gateway endpoint, and a security group
    with no inbound rules."""
    if len(zones) > 16:
        raise ValueError("At most 16 zones fit in the /16 with /20 subnets")
    name = [{"Key": "Name", "Value": "ec2-job-runner"}]
    resources: dict = {
        "Vpc": {
            "Type": "AWS::EC2::VPC",
            "Properties": {
                "CidrBlock": f"{cidr_prefix}.0.0/16",
                "EnableDnsSupport": True,
                "EnableDnsHostnames": True,
                "Tags": name,
            },
        },
        "InternetGateway": {"Type": "AWS::EC2::InternetGateway", "Properties": {"Tags": name}},
        "GatewayAttachment": {
            "Type": "AWS::EC2::VPCGatewayAttachment",
            "Properties": {"VpcId": {"Ref": "Vpc"}, "InternetGatewayId": {"Ref": "InternetGateway"}},
        },
        "PublicRouteTable": {
            "Type": "AWS::EC2::RouteTable",
            "Properties": {"VpcId": {"Ref": "Vpc"}, "Tags": name},
        },
        "DefaultRoute": {
            "Type": "AWS::EC2::Route",
            "DependsOn": "GatewayAttachment",
            "Properties": {
                "RouteTableId": {"Ref": "PublicRouteTable"},
                "DestinationCidrBlock": "0.0.0.0/0",
                "GatewayId": {"Ref": "InternetGateway"},
            },
        },
        "S3Endpoint": {
            "Type": "AWS::EC2::VPCEndpoint",
            "Properties": {
                "VpcId": {"Ref": "Vpc"},
                "ServiceName": {"Fn::Sub": "com.amazonaws.${AWS::Region}.s3"},
                "VpcEndpointType": "Gateway",
                "RouteTableIds": [{"Ref": "PublicRouteTable"}],
            },
        },
        "SecurityGroup": {
            "Type": "AWS::EC2::SecurityGroup",
            "Properties": {
                "GroupName": SECURITY_GROUP_NAME,
                "GroupDescription": "ec2-job-runner instances: no inbound (Session Manager), all outbound",
                "VpcId": {"Ref": "Vpc"},
                "SecurityGroupEgress": [{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0"}],
                "Tags": name,
            },
        },
    }
    outputs: dict = {
        "VpcId": {"Value": {"Ref": "Vpc"}},
        "SecurityGroupId": {"Value": {"Ref": "SecurityGroup"}},
    }
    for i, zone in enumerate(zones):
        resources[f"Subnet{i}"] = {
            "Type": "AWS::EC2::Subnet",
            "Properties": {
                "VpcId": {"Ref": "Vpc"},
                "AvailabilityZone": zone,
                "CidrBlock": f"{cidr_prefix}.{i * 16}.0/20",
                "MapPublicIpOnLaunch": True,
                "Tags": [{"Key": "Name", "Value": f"ec2-job-runner-{zone}"}],
            },
        }
        resources[f"Subnet{i}Routes"] = {
            "Type": "AWS::EC2::SubnetRouteTableAssociation",
            "Properties": {"SubnetId": {"Ref": f"Subnet{i}"}, "RouteTableId": {"Ref": "PublicRouteTable"}},
        }
        outputs[f"Subnet{i}"] = {"Value": {"Ref": f"Subnet{i}"}, "Description": zone}
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "ec2-job-runner network: public subnets with no inbound access (connect via Session Manager)",
        "Resources": resources,
        "Outputs": outputs,
    }


def network_from_stack_outputs(outputs: list[dict]) -> NetworkConfig:
    values = {o["OutputKey"]: o for o in outputs}
    subnets = {
        o["Description"]: o["OutputValue"]
        for key, o in values.items()
        if key.startswith("Subnet") and key[6:].isdigit()
    }
    return NetworkConfig(
        vpc_id=values["VpcId"]["OutputValue"],
        security_group_id=values["SecurityGroupId"]["OutputValue"],
        subnets=dict(sorted(subnets.items())),
        stack_name=NETWORK_STACK,
    )


def available_zones(ec2) -> list[str]:
    response = ec2.describe_availability_zones(
        Filters=[{"Name": "zone-type", "Values": ["availability-zone"]}, {"Name": "state", "Values": ["available"]}]
    )
    return sorted(z["ZoneName"] for z in response["AvailabilityZones"] if z.get("OptInStatus") != "not-opted-in")


def create_network_stack(session, tags: list[dict]) -> NetworkConfig:
    cfn = session.client("cloudformation")
    try:
        stack = cfn.describe_stacks(StackName=NETWORK_STACK)["Stacks"][0]
        ui.info(f"  Using the existing {NETWORK_STACK} stack ({stack['StackStatus']}).")
    except cfn.exceptions.ClientError:
        zones = available_zones(session.client("ec2"))
        cfn.create_stack(StackName=NETWORK_STACK, TemplateBody=json.dumps(network_template(zones)), Tags=tags)
        with ui.status(f"Creating CloudFormation stack {NETWORK_STACK} with public subnets in {', '.join(zones)}..."):
            cfn.get_waiter("stack_create_complete").wait(StackName=NETWORK_STACK)
        ui.info(f"  Created stack {NETWORK_STACK}.")
        stack = cfn.describe_stacks(StackName=NETWORK_STACK)["Stacks"][0]
    if not stack["StackStatus"].endswith("_COMPLETE") or "ROLLBACK" in stack["StackStatus"]:
        raise UserError(f"Stack {NETWORK_STACK} is in state {stack['StackStatus']}; fix or delete it and rerun setup.")
    return network_from_stack_outputs(stack["Outputs"])


def public_subnets(subnets: list[dict], route_tables: list[dict]) -> list[dict]:
    """Subnets whose route table (explicit, or the VPC's main one) sends 0.0.0.0/0 to an internet gateway."""

    def has_igw_route(table: dict) -> bool:
        return any(
            r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("GatewayId", "").startswith("igw-")
            for r in table.get("Routes", [])
        )

    explicit: dict[str, dict] = {}
    main: dict[str, dict] = {}
    for table in route_tables:
        for assoc in table.get("Associations", []):
            if assoc.get("Main"):
                main[table["VpcId"]] = table
            elif assoc.get("SubnetId"):
                explicit[assoc["SubnetId"]] = table
    result = []
    for subnet in subnets:
        table = explicit.get(subnet["SubnetId"]) or main.get(subnet["VpcId"])
        if table and has_igw_route(table):
            result.append(subnet)
    return result


def _name(resource: dict) -> str:
    return next((t["Value"] for t in resource.get("Tags", []) if t["Key"] == "Name"), "")


def choose_existing_network(ec2, tags: list[dict], vpc_id: str | None = None) -> NetworkConfig:
    vpcs = {v["VpcId"]: v for v in ec2.describe_vpcs()["Vpcs"]}
    subnets = ec2.describe_subnets()["Subnets"]
    tables = ec2.describe_route_tables()["RouteTables"]
    public = public_subnets(subnets, tables)
    by_vpc: dict[str, dict[str, str]] = {}
    for subnet in sorted(public, key=lambda s: s["SubnetId"]):
        by_vpc.setdefault(subnet["VpcId"], {}).setdefault(subnet["AvailabilityZone"], subnet["SubnetId"])
    if not by_vpc:
        raise UserError("No VPC in this account has public subnets. Choose the option to create one instead.")
    if vpc_id is not None and vpc_id not in by_vpc:
        raise UserError(f"{vpc_id} has no public subnets (a route to an internet gateway).")
    choices = [
        (f"{v} {_name(vpcs[v])} ({len(zs)} zones: {', '.join(sorted(zs))})", v)
        for v, zs in sorted(by_vpc.items(), key=lambda kv: -len(kv[1]))
    ]
    vpc_id = ui.resolve_choice("VPC", vpc_id, choices, flag="--vpc-id")
    subnet_map = dict(sorted(by_vpc[vpc_id].items()))

    groups = ec2.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "group-name", "Values": [SECURITY_GROUP_NAME]}]
    )["SecurityGroups"]
    if groups:
        group_id = groups[0]["GroupId"]
        if groups[0].get("IpPermissions"):
            ui.warn(f"Existing security group {group_id} has inbound rules; ec2-job-runner doesn't need any.")
        else:
            ui.note("Security group", group_id, "existing")
    else:
        group_id = ec2.create_security_group(
            GroupName=SECURITY_GROUP_NAME,
            Description="ec2-job-runner instances: no inbound (Session Manager), all outbound",
            VpcId=vpc_id,
            TagSpecifications=[
                {"ResourceType": "security-group", "Tags": tags + [{"Key": "Name", "Value": "ec2-job-runner"}]}
            ],
        )["GroupId"]
        ui.note("Security group", group_id, "created; no inbound rules")
    return NetworkConfig(vpc_id=vpc_id, security_group_id=group_id, subnets=subnet_map)


NETWORK_CHOICES = [
    ("Create a dedicated VPC with CloudFormation (recommended)", "create"),
    ("Use public subnets in an existing VPC", "existing"),
]


def saved(what: str, param: str, account: str, region: str) -> None:
    where = f"account {account}, {region}" if account else region
    ui.info(f"  Saved the {what} to SSM Parameter Store in {where}: [bold]{param}[/bold]")


def setup_network(
    session,
    reconfigure: bool,
    tags: list[dict],
    choice: str | None = None,
    vpc_id: str | None = None,
    account: str = "",
) -> tuple[NetworkConfig, bool]:
    """Returns the network settings and whether they were (re)configured in this run."""
    ui.heading("Network")
    ssm = session.client("ssm")
    existing = read_param(ssm, NETWORK_PARAM)
    if existing and not reconfigure:
        network = NetworkConfig(**existing)
        ui.note(
            "Network",
            f"{network.vpc_id}, security group {network.security_group_id}, zones {', '.join(network.subnets)}",
            f"saved in {NETWORK_PARAM}; change with --reconfigure-network",
        )
        return network, False
    if vpc_id and not choice:
        choice = "existing"
    choice = ui.resolve_choice("Network", choice, NETWORK_CHOICES, flag="--network")
    network = (
        create_network_stack(session, tags)
        if choice == "create"
        else choose_existing_network(session.client("ec2"), tags, vpc_id)
    )
    save_network(ssm, network)
    saved("network settings (shared by all recipes)", NETWORK_PARAM, account, session.region_name)
    return network, True


# --- Instance profile --------------------------------------------------------------------------------------


def role_name(recipe_name: str) -> str:
    return f"ec2-job-runner-{recipe_name}"


def recipe_stack_name(recipe_name: str) -> str:
    return f"ec2-job-runner-recipe-{recipe_name}"


def instance_profile_template(recipe_name: str, statements: list[dict] = (), bucket: dict | None = None) -> dict:
    """CloudFormation template: a role and instance profile for one recipe, with what Session Manager needs plus the
    recipe's own statements (its [role] section), if any. With `bucket` ({"name", "expire_days", "tags",
    "list_prefixes", "write_prefixes"}), also a private bucket for the recipe (its [bucket] section) that the role can
    read, write (only under write_prefixes, if any) and list under list_prefixes.

    Both use the path /ec2-job-runner/, so one iam:PassRole statement on role/ec2-job-runner/* covers every recipe."""
    name = role_name(recipe_name)
    template = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": f"ec2-job-runner: instance role for the {recipe_name} recipe",
        "Resources": {
            "Role": {
                "Type": "AWS::IAM::Role",
                "Properties": {
                    "RoleName": name,
                    "Path": ROLE_PATH,
                    "Description": f"ec2-job-runner instances running the {recipe_name} recipe",
                    "AssumeRolePolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Principal": {"Service": "ec2.amazonaws.com"},
                                "Action": "sts:AssumeRole",
                            }
                        ],
                    },
                    "ManagedPolicyArns": [SSM_CORE_POLICY],
                },
            },
            "InstanceProfile": {
                "Type": "AWS::IAM::InstanceProfile",
                "Properties": {"InstanceProfileName": name, "Path": ROLE_PATH, "Roles": [{"Ref": "Role"}]},
            },
        },
        "Outputs": {
            "InstanceProfileName": {"Value": {"Ref": "InstanceProfile"}},
            "RoleArn": {"Value": {"Fn::GetAtt": ["Role", "Arn"]}},
        },
    }
    statements = list(statements)
    if bucket:
        template["Resources"]["Bucket"] = recipe_bucket_resource(bucket)
        template["Outputs"]["BucketName"] = {"Value": {"Ref": "Bucket"}}
        if bucket.get("write_prefixes"):
            statements += [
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
                    "Resource": [{"Fn::Sub": f"${{Bucket.Arn}}/{p}*"} for p in bucket["write_prefixes"]],
                },
            ]
        else:
            statements.append(
                {
                    "Sid": "RecipeBucket",
                    "Effect": "Allow",
                    "Action": ["s3:GetObject", "s3:PutObject"],
                    "Resource": {"Fn::Sub": "${Bucket.Arn}/*"},
                }
            )
        if bucket.get("list_prefixes"):
            statements.append(
                {
                    "Sid": "ListRecipeBucket",
                    "Effect": "Allow",
                    "Action": "s3:ListBucket",
                    "Resource": {"Fn::GetAtt": ["Bucket", "Arn"]},
                    "Condition": {"StringLike": {"s3:prefix": [f"{p}*" for p in bucket["list_prefixes"]]}},
                }
            )
    if statements:
        template["Resources"]["Role"]["Properties"]["Policies"] = [
            {"PolicyName": recipe_name, "PolicyDocument": {"Version": "2012-10-17", "Statement": statements}}
        ]
    return template


def recipe_bucket_resource(bucket: dict) -> dict:
    """A private, encrypted bucket. Incomplete multipart uploads (which S3 bills for) go after a day, and objects
    after `expire_days` days without being rewritten, if set. To delete the stack, empty the bucket first."""
    rules = [
        {
            "Id": "AbortIncompleteUploads",
            "Status": "Enabled",
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
        }
    ]
    if bucket.get("expire_days"):
        rules.append({"Id": "ExpireObjects", "Status": "Enabled", "ExpirationInDays": bucket["expire_days"]})
    return {
        "Type": "AWS::S3::Bucket",
        "Properties": {
            "BucketName": bucket["name"],
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
            "BucketEncryption": {
                "ServerSideEncryptionConfiguration": [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
            },
            "OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]},
            "LifecycleConfiguration": {"Rules": rules},
            "Tags": list(bucket["tags"]),
        },
    }


def _stack_failure(cfn, stack_name: str) -> str:
    """The first failure reason in the stack's events, for error messages."""
    events = cfn.describe_stack_events(StackName=stack_name)["StackEvents"]
    failed = [e for e in reversed(events) if e["ResourceStatus"].endswith("_FAILED") and e.get("ResourceStatusReason")]
    return (
        f"{failed[0]['LogicalResourceId']}: {failed[0]['ResourceStatusReason']}" if failed else "see the stack's events"
    )


def deploy_stack(cfn, stack_name: str, template: dict, tags: list[dict], capabilities: list[str]) -> dict[str, str]:
    """Create the stack, or update it if it exists. Returns its outputs."""
    body = json.dumps(template)
    try:
        status = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]["StackStatus"]
    except ClientError:
        status = None
    if status == "ROLLBACK_COMPLETE":
        raise UserError(f"Stack {stack_name} failed to create earlier. Delete it in CloudFormation and rerun setup.")
    try:
        if status is None:
            cfn.create_stack(StackName=stack_name, TemplateBody=body, Tags=tags, Capabilities=capabilities)
            action, waiter = "Creating", "stack_create_complete"
        else:
            try:
                cfn.update_stack(StackName=stack_name, TemplateBody=body, Tags=tags, Capabilities=capabilities)
            except ClientError as e:
                if "No updates are to be performed" not in str(e):
                    raise
                ui.info(f"  Stack {stack_name} is already up to date.")
                action, waiter = None, None
            else:
                action, waiter = "Updating", "stack_update_complete"
        if waiter:
            with ui.status(f"{action} CloudFormation stack {stack_name}..."):
                cfn.get_waiter(waiter).wait(StackName=stack_name)
            ui.info(f"  {action.replace('ing', 'ed')} stack {stack_name}.")
    except WaiterError as e:
        raise UserError(f"Stack {stack_name} failed: {_stack_failure(cfn, stack_name)}") from e
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def create_instance_profile(
    session, recipe_name: str, tags: list[dict], statements: list[dict] = (), bucket: dict | None = None
) -> str:
    """Create or update the recipe's role stack (and bucket, if any); returns the instance profile name."""
    outputs = deploy_stack(
        session.client("cloudformation"),
        recipe_stack_name(recipe_name),
        instance_profile_template(recipe_name, statements, bucket),
        tags,
        ["CAPABILITY_NAMED_IAM"],
    )
    if bucket:
        ui.note("Bucket", outputs["BucketName"], "private, for the recipe's instances")
    return outputs["InstanceProfileName"]


PROFILE_CHOICES = [
    ("Create a role for this recipe with CloudFormation (recommended)", "create"),
    ("Use an existing instance profile", "existing"),
]


def describe_instance_profile(iam, name: str) -> dict:
    try:
        return iam.get_instance_profile(InstanceProfileName=name)["InstanceProfile"]
    except iam.exceptions.NoSuchEntityException as e:
        raise UserError(f"No instance profile named {name!r} in this account.") from e


def choose_instance_profile(iam, given: str | None, recorded: str | None = None, recorded_in: str = "") -> dict:
    """The --instance-profile value, else the one recorded at the last setup, else pick from the account's list."""
    if given or recorded:
        name = ui.resolve_text(
            "Instance profile",
            given,
            flag="--instance-profile",
            default=recorded,
            default_reason=f"saved in {recorded_in}",
        )
        return describe_instance_profile(iam, name)
    names = sorted(
        p["InstanceProfileName"]
        for page in iam.get_paginator("list_instance_profiles").paginate()
        for p in page["InstanceProfiles"]
    )
    if not names:
        raise UserError("No instance profiles in this account. Create one, then rerun setup.")
    if not ui.can_ask():
        raise UserError("Choose an instance profile with --instance-profile.")
    ui.info(f"  {len(names)} instance profiles in this account. Type to search; Tab completes.")
    name = ui.autocomplete("Instance profile:", names, "instance profile (--instance-profile)")
    ui.note("Instance profile", name, "chosen; next time use --instance-profile")
    return describe_instance_profile(iam, name)


def _as_list(value) -> list:
    return [value] if isinstance(value, str) else list(value)


def _denied(results: list[dict]) -> list[str]:
    """`action on resource` for each denial in simulate_principal_policy results."""
    denied = []
    for result in results:
        decisions = {
            r["EvalResourceName"]: r["EvalResourceDecision"] for r in result.get("ResourceSpecificResults", [])
        }
        decisions = decisions or {result["EvalResourceName"]: result["EvalDecision"]}
        denied += [f"{result['EvalActionName']} on {arn}" for arn, d in decisions.items() if d != "allowed"]
    return denied


def check_role(iam, role: dict, statements: list[dict] = ()) -> list[str]:
    """Warnings about the role (best effort): no Session Manager policy, or missing what the recipe's statements
    allow (by IAM's policy simulator, so only the role's own policies count, not bucket policies). Statements with a
    Condition aren't checked: the simulator would deny them for lack of the request's context (an s3:prefix, say)."""
    warnings = []
    attached = iam.list_attached_role_policies(RoleName=role["RoleName"])["AttachedPolicies"]
    if not any(p["PolicyArn"] == SSM_CORE_POLICY for p in attached):
        warnings.append(
            f"Role {role['RoleName']} doesn't have AmazonSSMManagedInstanceCore attached. Without it (or equivalent "
            "permissions) instances won't register with Session Manager and you won't be able to connect."
        )
    denied = []
    for statement in statements:
        if statement["Effect"] != "Allow" or statement.get("Condition"):
            continue
        try:
            results = iam.simulate_principal_policy(
                PolicySourceArn=role["Arn"],
                ActionNames=_as_list(statement["Action"]),
                ResourceArns=_as_list(statement["Resource"]),
            )["EvaluationResults"]
        except ClientError as e:
            return warnings + [f"Couldn't check the role's permissions ({e.response['Error']['Code']})."]
        denied += _denied(results)
    if denied:
        warnings.append(f"Role {role['RoleName']} isn't allowed what the recipe needs: {'; '.join(denied)}")
    return warnings


def pass_role_statement(role_arn: str, recipe_name: str) -> dict:
    """For a role setup created, one statement covering every role it creates (all under the same path), so the
    permission set only needs changing once. For another role, a statement for just that role."""
    if f":role{ROLE_PATH}" in role_arn:
        sid = "EC2JobRunnerPassRoles"
        resource = role_arn.split(":role/")[0] + f":role{ROLE_PATH}*"
    else:
        sid = "EC2JobRunnerPassRole" + "".join(part.capitalize() for part in recipe_name.split("-"))
        resource = role_arn
    return {
        "Sid": sid,
        "Effect": "Allow",
        "Action": "iam:PassRole",
        "Resource": resource,
        "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}},
    }


def setup_recipe(
    session,
    recipe_name: str,
    instance_profile: str | None,
    create: bool,
    tags: list[dict],
    ignore_saved: bool = False,
    account: str = "",
    role_statements: list[dict] = (),
    bucket: dict | None = None,
) -> RecipeAccountConfig:
    ui.heading(f"{recipe_name} settings")
    ssm = session.client("ssm")
    iam = session.client("iam")
    current = None if ignore_saved else load_recipe_config(ssm, recipe_name)
    recorded = current.instance_profile if current else None
    if not create and not instance_profile and not recorded:
        choice = ui.resolve_choice(
            "Instance profile", None, PROFILE_CHOICES, flag="--create-instance-profile or --instance-profile"
        )
        create = choice == "create"
    stack_name = None
    if create:
        stack_name = recipe_stack_name(recipe_name)
        name = create_instance_profile(session, recipe_name, tags, role_statements, bucket)
        access = (
            "Session Manager and the recipe's [role] permissions" if role_statements else "Session Manager access only"
        )
        ui.note("Instance profile", name, f"in stack {stack_name}; {access}")
        chosen = describe_instance_profile(iam, name)
    else:
        if bucket:
            ui.warn(f"The recipe's bucket, {bucket['name']}, is only created with --create-instance-profile.")
        chosen = choose_instance_profile(iam, instance_profile, recorded, recipe_param(recipe_name))
        if current and current.stack_name and chosen["InstanceProfileName"] == current.instance_profile:
            stack_name = current.stack_name
    roles = chosen.get("Roles", [])
    if not roles:
        raise UserError(f"Instance profile {chosen['InstanceProfileName']} has no role.")
    role = roles[0]
    ui.note("Role", role["Arn"])
    for warning in check_role(iam, role, role_statements):
        ui.warn(warning)
    config = RecipeAccountConfig(
        instance_profile=chosen["InstanceProfileName"],
        role_arn=role["Arn"],
        stack_name=stack_name,
    )
    save_recipe_config(ssm, recipe_name, config)
    saved(f"{recipe_name} settings", recipe_param(recipe_name), account, session.region_name)
    return config


# --- Users' permission sets -------------------------------------------------------------------------------

SSO_ROLE_PATH = "/aws-reserved/sso.amazonaws.com/"

# What users need for launch, run, connect, list and terminate (beyond iam:PassRole, checked separately).
USER_ACTIONS = [
    "ssm:GetParameter",
    "ec2:DescribeInstanceTypeOfferings",
    "ec2:DescribeSpotPriceHistory",
    "pricing:GetProducts",
    "ec2:RunInstances",
    "ec2:CreateTags",
    "ec2:DescribeInstances",
    "ssm:DescribeInstanceInformation",
    "ssm:StartSession",
    "ec2:TerminateInstances",
]


def sso_permission_set_roles(iam) -> dict[str, str]:
    """Permission set name -> ARN of the role Identity Center created for it in this account. Only permission sets
    assigned to this account have one."""
    roles: dict[str, str] = {}
    for page in iam.get_paginator("list_roles").paginate(PathPrefix=SSO_ROLE_PATH):
        for role in page["Roles"]:
            match = re.fullmatch(r"AWSReservedSSO_(.+)_[0-9a-f]{16}", role["RoleName"])
            if match:
                roles[match[1]] = role["Arn"]
    return dict(sorted(roles.items()))


def denied_actions(iam, principal_arn: str, role_arn: str) -> list[str]:
    """The actions in USER_ACTIONS, plus passing role_arn to EC2, that the principal isn't allowed (IAM's policy
    simulator: identity policies, permission boundaries and SCPs)."""
    denied = []
    passing = iam.simulate_principal_policy(
        PolicySourceArn=principal_arn,
        ActionNames=["iam:PassRole"],
        ResourceArns=[role_arn],
        ContextEntries=[
            {
                "ContextKeyName": "iam:PassedToService",
                "ContextKeyValues": ["ec2.amazonaws.com"],
                "ContextKeyType": "string",
            }
        ],
    )
    others = iam.simulate_principal_policy(PolicySourceArn=principal_arn, ActionNames=USER_ACTIONS)
    for result in passing["EvaluationResults"] + others["EvaluationResults"]:
        if result["EvalDecision"] != "allowed":
            denied.append(result["EvalActionName"])
    return denied


def check_access(iam, recipe_name: str, role_arn: str, given: list[str]) -> list[str]:
    """Ask which SSO permission sets to check (from those assigned to this account; nothing is saved), check each
    can launch the recipe, and say what to add where it can't. Returns the permission sets checked."""
    ui.heading(f"Can users launch {recipe_name}?")
    try:
        roles = sso_permission_set_roles(iam)
    except ClientError as e:
        ui.warn(f"Couldn't list this account's permission sets ({e.response['Error']['Code']}), so not checking them.")
        print_pass_role_statement(role_arn, recipe_name, given)
        return []
    unknown = [name for name in given if name not in roles]
    if unknown:
        raise UserError(f"Not assigned to this account: {', '.join(unknown)}. Permission sets here: {', '.join(roles)}")
    permission_sets = ui.resolve_multi("Permission sets to check", given, list(roles), flag="--permission-set")
    if not permission_sets:
        ui.info("  None chosen, so not checking any (choose with --permission-set).")
        print_pass_role_statement(role_arn, recipe_name)
        return []
    needs_pass_role = []
    for name in permission_sets:
        with ui.status(f"Checking {name}..."):
            denied = denied_actions(iam, roles[name], role_arn)
        if not denied:
            ui.info(f"  [green]✓[/green] {name} can launch {recipe_name}.")
        elif denied == ["iam:PassRole"]:
            ui.info(f"  [red]✗[/red] {name} can't pass the role to EC2 (iam:PassRole).")
            needs_pass_role.append(name)
        else:
            ui.info(f"  [red]✗[/red] {name} isn't allowed: {', '.join(denied)}")
            ui.info(
                "    It can't launch or manage instances, so iam:PassRole alone won't help. Users need a permission "
                "set with EC2 and Session Manager access, such as one with PowerUserAccess."
            )
    if needs_pass_role:
        print_pass_role_statement(role_arn, recipe_name, needs_pass_role)
    return permission_sets


def print_pass_role_statement(role_arn: str, recipe_name: str, permission_sets: list[str] | None = None) -> None:
    statement = pass_role_statement(role_arn, recipe_name)
    ui.heading("Next step")
    if permission_sets and len(permission_sets) > 1:
        where = f"the inline policy of each of these permission sets: {', '.join(permission_sets)}"
    elif permission_sets:
        where = f"the inline policy of the {permission_sets[0]} permission set"
    else:
        where = "the inline policy of the permission set your users sign in with"
    ui.info(
        f"Add this statement to {escape(where)}, in IAM Identity Center or wherever you manage permission sets as "
        "code. Then rerun setup to check."
    )
    ui.info(
        "[dim]AWS requires iam:PassRole to attach a role to an instance. It doesn't let users read or change IAM."
        + (
            " It covers every role setup creates, so it only needs adding once."
            if statement["Sid"] == "EC2JobRunnerPassRoles"
            else ""
        )
        + "[/dim]\n"
    )
    print(json.dumps(statement, indent=2))


# --- Buckets in other accounts ----------------------------------------------------------------------------

_S3_ARN = re.compile(r"^arn:aws:s3:::([^/*]+)")


def bucket_policy_statements(role_arn: str, statements: list[dict], skip_buckets: set[str]) -> dict[str, list[dict]]:
    """Bucket name -> the statements its bucket policy needs so the role can do what the recipe's statements allow
    there. For buckets in other accounts: IAM in this account can't grant access to them on its own."""
    by_bucket: dict[str, list[dict]] = {}
    for statement in statements:
        if statement["Effect"] != "Allow":
            continue
        resources: dict[str, list[str]] = {}
        for resource in _as_list(statement["Resource"]):
            match = _S3_ARN.match(resource)
            if match and match[1] not in skip_buckets:
                resources.setdefault(match[1], []).append(resource)
        for bucket, arns in resources.items():
            entry = {"Effect": "Allow", "Principal": {"AWS": role_arn}, "Action": statement["Action"]}
            entry["Resource"] = arns[0] if len(arns) == 1 else arns
            if statement.get("Sid"):
                entry = {"Sid": f"EC2JobRunner{statement['Sid']}", **entry}
            by_bucket.setdefault(bucket, []).append(entry)
    return by_bucket


def find_bucket_policies(sessions: list, buckets: list[str]) -> dict[str, tuple[str, str | None]]:
    """Bucket -> (owner account ID, bucket policy, or None if it has none), for buckets owned by one of the sessions'
    accounts. ExpectedBucketOwner makes S3 refuse a bucket that's in another account."""
    found: dict[str, tuple[str, str | None]] = {}
    for session in sessions:
        account = session.client("sts").get_caller_identity()["Account"]
        s3 = session.client("s3")
        for bucket in buckets:
            if bucket in found:
                continue
            try:
                found[bucket] = (account, s3.get_bucket_policy(Bucket=bucket, ExpectedBucketOwner=account)["Policy"])
            except ClientError as e:
                if e.response["Error"]["Code"] == "NoSuchBucketPolicy":
                    found[bucket] = (account, None)
    return found


def denied_by_bucket(iam, role_arn: str, entries: list[dict], owner: str, policy: str | None) -> list[str]:
    """What the role can't do in a bucket in another account, judging the role's policies and the bucket's policy
    together. Without a bucket policy, nothing is allowed across accounts."""
    if policy is None:
        return [f"{a} on {r}" for e in entries for a in _as_list(e["Action"]) for r in _as_list(e["Resource"])]
    denied = []
    for entry in entries:
        results = iam.simulate_principal_policy(
            PolicySourceArn=role_arn,
            ActionNames=_as_list(entry["Action"]),
            ResourceArns=_as_list(entry["Resource"]),
            ResourcePolicy=policy,
            ResourceOwner=f"arn:aws:iam::{owner}:root",
        )["EvaluationResults"]
        denied += _denied(results)
    return denied


def check_buckets(session, role_arn: str, statements: list[dict], given: list[str]) -> list[str]:
    """For buckets the recipe's statements name that aren't in this account: read their bucket policies with
    profiles for the owners' accounts, check the role can use each bucket, and print the statements to add where it
    can't or where no profile could read the policy. Returns the profiles chosen."""
    if not statements:
        return []
    try:
        own = {b["Name"] for b in session.client("s3").list_buckets()["Buckets"]}
    except ClientError:
        own = set()
    by_bucket = bucket_policy_statements(role_arn, statements, own)
    if not by_bucket:
        return []
    ui.heading("Buckets in other accounts")
    ui.info(f"  Their bucket policies must let the role in too: {', '.join(by_bucket)}")
    profiles = ui.resolve_multi(
        "Profiles in those accounts, to read the bucket policies",
        given,
        sorted(session.available_profiles),
        flag="--bucket-profile",
    )
    sessions = []
    for profile in profiles:
        try:
            other = make_session(profile, session.region_name)
            other.client("sts").get_caller_identity()
            sessions.append(other)
        except (ClientError, BotoCoreError) as e:
            ui.warn(f"Can't use profile {profile}: {e}")
    found = find_bucket_policies(sessions, list(by_bucket))

    iam = session.client("iam")
    to_add: dict[str, list[dict]] = {}
    for bucket, entries in by_bucket.items():
        if bucket not in found:
            ui.info(f"  [yellow]?[/yellow] {escape(bucket)}: not checked (none of the profiles can read its policy)")
            to_add[bucket] = entries
            continue
        owner, policy = found[bucket]
        denied = denied_by_bucket(iam, role_arn, entries, owner, policy)
        if denied:
            ui.info(f"  [red]✗[/red] {escape(bucket)} (account {owner}) doesn't allow: {escape('; '.join(denied))}")
            to_add[bucket] = entries
        else:
            ui.info(f"  [green]✓[/green] {escape(bucket)} (account {owner}) lets the role in.")
    for bucket, entries in to_add.items():
        owner = f" (account {found[bucket][0]})" if bucket in found else ""
        ui.info(
            f"\nAdd to the bucket policy of [bold]{escape(bucket)}[/bold]{owner}, unless it already allows the role:"
        )
        print(json.dumps(entries if len(entries) > 1 else entries[0], indent=2))
    return profiles
