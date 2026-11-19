"""Launching, finding, waiting for and terminating job instances."""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from .aws import UserError
from .userdata import UBUNTU_AMI_PARAM

PROFILE_TAG = "ec2-job-runner:profile"
OWNER_TAG = "wri:owner"
PROJECT_TAG = "wri:project"
ACTIVE_STATES = ["pending", "running", "stopping"]


def make_tags(profile_name: str, owner: str, project: str, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(UTC)
    user = owner.split("@", 1)[0]
    return [
        {"Key": "Name", "Value": f"{profile_name}-{user}-{now:%Y%m%d-%H%M}"},
        {"Key": OWNER_TAG, "Value": owner},
        {"Key": PROJECT_TAG, "Value": project},
        {"Key": PROFILE_TAG, "Value": profile_name},
    ]


def latest_ubuntu_ami(ssm, arch: str) -> str:
    return ssm.get_parameter(Name=UBUNTU_AMI_PARAM.format(arch=arch))["Parameter"]["Value"]


def build_run_instances_request(
    *,
    ami_id: str,
    instance_type: str,
    subnet_id: str,
    security_group_id: str,
    instance_profile: str,
    user_data: str,
    spot: bool,
    tags: list[dict],
    root_volume_gb: int | None = None,
) -> dict:
    request = {
        "ImageId": ami_id,
        "InstanceType": instance_type,
        "MinCount": 1,
        "MaxCount": 1,
        "IamInstanceProfile": {"Name": instance_profile},
        "NetworkInterfaces": [
            {
                "DeviceIndex": 0,
                "SubnetId": subnet_id,
                "Groups": [security_group_id],
                "AssociatePublicIpAddress": True,  # outbound internet without a NAT gateway; no inbound rules
                "DeleteOnTermination": True,
            }
        ],
        "UserData": user_data,
        # IMDSv2 only. Hop limit 2 lets Docker containers on the instance reach the instance profile credentials.
        "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 2, "HttpEndpoint": "enabled"},
        "InstanceInitiatedShutdownBehavior": "terminate",
        "TagSpecifications": [
            {"ResourceType": "instance", "Tags": tags},
            {"ResourceType": "volume", "Tags": tags},
        ],
    }
    if spot:
        request["InstanceMarketOptions"] = {
            "MarketType": "spot",
            "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"},
        }
    if root_volume_gb:
        request["BlockDeviceMappings"] = [
            {"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": root_volume_gb, "VolumeType": "gp3"}}
        ]
    return request


def run_instance(ec2, request: dict) -> str:
    from botocore.exceptions import ClientError

    try:
        response = ec2.run_instances(**request)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        message = e.response["Error"]["Message"]
        if code in {"InsufficientInstanceCapacity", "SpotMaxPriceTooLow", "MaxSpotInstanceCountExceeded"}:
            raise UserError(f"{code}: {message}\nTry another instance type, or on-demand.") from e
        if code == "UnauthorizedOperation" or "iam:PassRole" in message:
            raise UserError(
                f"{code}: {message}\n"
                "If this mentions iam:PassRole, your permission set needs iam:PassRole on the instance profile's "
                "role. Ask an admin (ec2-job setup prints the statement to add)."
            ) from e
        raise
    return response["Instances"][0]["InstanceId"]


def wait_until_ready(session, instance_id: str, timeout: int = 600) -> None:
    """Wait for the instance to run and register with Session Manager."""
    ec2 = session.client("ec2")
    ssm = session.client("ssm")
    print(f"Waiting for {instance_id} to start...", flush=True)
    ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
    print("Running. Waiting for Session Manager to connect to it", end="", flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [instance_id]}])
        items = info.get("InstanceInformationList", [])
        if items and items[0].get("PingStatus") == "Online":
            print(" ready.", flush=True)
            return
        print(".", end="", flush=True)
        time.sleep(5)
    print(file=sys.stderr)
    raise UserError(
        f"{instance_id} didn't register with Session Manager within {timeout // 60} minutes.\n"
        "Check that the instance profile has AmazonSSMManagedInstanceCore and the subnet has internet access."
    )


@dataclass(frozen=True)
class JobInstance:
    instance_id: str
    name: str
    profile: str
    owner: str
    project: str
    instance_type: str
    state: str
    spot: bool
    zone: str
    launch_time: datetime

    @property
    def uptime_hours(self) -> float:
        return (datetime.now(UTC) - self.launch_time).total_seconds() / 3600


def _from_description(instance: dict) -> JobInstance:
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    return JobInstance(
        instance_id=instance["InstanceId"],
        name=tags.get("Name", ""),
        profile=tags.get(PROFILE_TAG, ""),
        owner=tags.get(OWNER_TAG, ""),
        project=tags.get(PROJECT_TAG, ""),
        instance_type=instance["InstanceType"],
        state=instance["State"]["Name"],
        spot=instance.get("InstanceLifecycle") == "spot",
        zone=instance["Placement"]["AvailabilityZone"],
        launch_time=instance["LaunchTime"],
    )


def find_job_instances(ec2, owner: str | None) -> list[JobInstance]:
    filters = [
        {"Name": "tag-key", "Values": [PROFILE_TAG]},
        {"Name": "instance-state-name", "Values": ACTIVE_STATES},
    ]
    if owner:
        filters.append({"Name": f"tag:{OWNER_TAG}", "Values": [owner]})
    found = []
    for page in ec2.get_paginator("describe_instances").paginate(Filters=filters):
        for reservation in page["Reservations"]:
            found.extend(_from_description(i) for i in reservation["Instances"])
    return sorted(found, key=lambda i: i.launch_time)


def get_job_instance(ec2, instance_id: str) -> JobInstance:
    response = ec2.describe_instances(InstanceIds=[instance_id])
    instances = [i for r in response["Reservations"] for i in r["Instances"]]
    if not instances:
        raise UserError(f"No instance {instance_id}")
    job = _from_description(instances[0])
    if not job.profile:
        raise UserError(f"{instance_id} wasn't launched by ec2-job-runner (no {PROFILE_TAG} tag)")
    return job
