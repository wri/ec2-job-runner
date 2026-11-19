"""`ec2-job setup`: one-time setup of an account for a profile (admin only).

1. Network (shared by all profiles): create a small dedicated VPC with CloudFormation, or use public subnets in an
   existing VPC plus a security group with no inbound rules.
2. Instance profile for this job profile: choose an existing one.
3. Record both in SSM parameters, which users read.
4. Print the iam:PassRole statement the users' permission set needs.
"""

from __future__ import annotations

import json
from dataclasses import asdict

import questionary

from . import ui
from .aws import UserError
from .config import (
    NETWORK_PARAM,
    NetworkConfig,
    ProfileAccountConfig,
    load_profile_config,
    profile_param,
    read_param,
    save_network,
    save_profile_config,
)

NETWORK_STACK = "ec2-job-runner-network"
SECURITY_GROUP_NAME = "ec2-job-runner"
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
        print(f"Using the existing {NETWORK_STACK} stack ({stack['StackStatus']}).")
    except cfn.exceptions.ClientError:
        zones = available_zones(session.client("ec2"))
        print(f"Creating CloudFormation stack {NETWORK_STACK} with public subnets in {', '.join(zones)}...")
        cfn.create_stack(StackName=NETWORK_STACK, TemplateBody=json.dumps(network_template(zones)), Tags=tags)
        cfn.get_waiter("stack_create_complete").wait(StackName=NETWORK_STACK)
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
    choices = [
        questionary.Choice(f"{vpc_id} {_name(vpcs[vpc_id])} ({len(zs)} zones: {', '.join(sorted(zs))})", vpc_id)
        for vpc_id, zs in sorted(by_vpc.items(), key=lambda kv: -len(kv[1]))
    ]
    if vpc_id is None:
        vpc_id = ui.select("Which VPC?", choices, "VPC (--vpc-id)")
    elif vpc_id not in by_vpc:
        raise UserError(f"{vpc_id} has no public subnets (a route to an internet gateway).")
    subnet_map = dict(sorted(by_vpc[vpc_id].items()))

    groups = ec2.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "group-name", "Values": [SECURITY_GROUP_NAME]}]
    )["SecurityGroups"]
    if groups:
        group_id = groups[0]["GroupId"]
        if groups[0].get("IpPermissions"):
            print(f"Warning: existing security group {group_id} has inbound rules; ec2-job-runner doesn't need any.")
    else:
        group_id = ec2.create_security_group(
            GroupName=SECURITY_GROUP_NAME,
            Description="ec2-job-runner instances: no inbound (Session Manager), all outbound",
            VpcId=vpc_id,
            TagSpecifications=[
                {"ResourceType": "security-group", "Tags": tags + [{"Key": "Name", "Value": "ec2-job-runner"}]}
            ],
        )["GroupId"]
        print(f"Created security group {group_id} (no inbound rules).")
    return NetworkConfig(vpc_id=vpc_id, security_group_id=group_id, subnets=subnet_map)


def setup_network(
    session, reconfigure: bool, tags: list[dict], choice: str | None = None, vpc_id: str | None = None
) -> NetworkConfig:
    ssm = session.client("ssm")
    existing = read_param(ssm, NETWORK_PARAM)
    if existing and not reconfigure:
        network = NetworkConfig(**existing)
        print(
            f"Network already set up: {network.vpc_id}, security group {network.security_group_id}, "
            f"zones {', '.join(network.subnets)}. (Use --reconfigure-network to change it.)"
        )
        return network
    if vpc_id and not choice:
        choice = "existing"
    choice = choice or ui.select(
        "Network for job instances:",
        [
            questionary.Choice("Create a dedicated VPC with CloudFormation (recommended)", "create"),
            questionary.Choice("Use public subnets in an existing VPC", "existing"),
        ],
        "network (--network create or --network existing)",
    )
    network = (
        create_network_stack(session, tags)
        if choice == "create"
        else choose_existing_network(session.client("ec2"), tags, vpc_id)
    )
    save_network(ssm, network)
    print(f"Saved network settings to {NETWORK_PARAM}.")
    return network


# --- Instance profile --------------------------------------------------------------------------------------


def describe_instance_profile(iam, name: str) -> dict:
    try:
        return iam.get_instance_profile(InstanceProfileName=name)["InstanceProfile"]
    except iam.exceptions.NoSuchEntityException as e:
        raise UserError(f"No instance profile named {name!r} in this account.") from e


def choose_instance_profile(iam, given: str | None) -> dict:
    if given:
        return describe_instance_profile(iam, given)
    names = sorted(
        p["InstanceProfileName"]
        for page in iam.get_paginator("list_instance_profiles").paginate()
        for p in page["InstanceProfiles"]
    )
    if not names:
        raise UserError("No instance profiles in this account. Create one, then rerun setup.")
    print(f"{len(names)} instance profiles in this account. Type to search; Tab completes.")
    name = ui.autocomplete("Instance profile:", names, "instance profile (--instance-profile)")
    return describe_instance_profile(iam, name)


def check_role(iam, role_name: str) -> list[str]:
    """Warnings about the role (best effort)."""
    attached = iam.list_attached_role_policies(RoleName=role_name)["AttachedPolicies"]
    if not any(p["PolicyArn"] == SSM_CORE_POLICY for p in attached):
        return [
            f"Role {role_name} doesn't have AmazonSSMManagedInstanceCore attached. Without it (or equivalent "
            "permissions) instances won't register with Session Manager and you won't be able to connect."
        ]
    return []


def pass_role_statement(role_arn: str, profile_name: str) -> dict:
    sid = "EC2JobRunnerPassRole" + "".join(part.capitalize() for part in profile_name.split("-"))
    return {
        "Sid": sid,
        "Effect": "Allow",
        "Action": "iam:PassRole",
        "Resource": role_arn,
        "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}},
    }


def setup_profile(session, profile_name: str, instance_profile: str | None) -> ProfileAccountConfig:
    ssm = session.client("ssm")
    iam = session.client("iam")
    current = load_profile_config(ssm, profile_name)
    if current and not instance_profile:
        print(f"The {profile_name} profile currently uses instance profile {current.instance_profile}.")
        if ui.confirm("Keep it?", default=True):
            instance_profile = current.instance_profile
    chosen = choose_instance_profile(iam, instance_profile)
    roles = chosen.get("Roles", [])
    if not roles:
        raise UserError(f"Instance profile {chosen['InstanceProfileName']} has no role.")
    role = roles[0]
    for warning in check_role(iam, role["RoleName"]):
        print(f"Warning: {warning}")
    config = ProfileAccountConfig(instance_profile=chosen["InstanceProfileName"], role_arn=role["Arn"])
    save_profile_config(ssm, profile_name, config)
    print(f"Saved {profile_name} settings to {profile_param(profile_name)}: {asdict(config)}")
    return config


def print_next_steps(config: ProfileAccountConfig, profile_name: str) -> None:
    statement = pass_role_statement(config.role_arn, profile_name)
    print(
        "\nNext step for an Identity Center admin: so users with a power-user permission set can launch with this\n"
        "instance profile, add this statement to their permission set's inline policy (AWS requires iam:PassRole\n"
        "to attach a role to an instance; it doesn't let them read or change IAM):\n"
    )
    print(json.dumps(statement, indent=2))
    print(
        "\nAlso make sure the role can reach the S3 buckets the jobs use (including bucket policies in other\n"
        "accounts)."
    )
