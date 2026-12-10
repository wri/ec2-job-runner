"""Per-account settings, stored as JSON in SSM Parameter Store by `ec2-job setup`.

Admins write them; users only need ssm:GetParameter to read them. Nothing account-specific lives in this repo.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields

from botocore.exceptions import ClientError

from .aws import UserError

PARAM_PREFIX = "/ec2-job-runner"
NETWORK_PARAM = f"{PARAM_PREFIX}/network"


def recipe_param(recipe_name: str) -> str:
    return f"{PARAM_PREFIX}/recipes/{recipe_name}"


def recipe_bucket_name(recipe_name: str, account: str, region: str) -> str:
    """The name of the private bucket setup creates for a recipe with a [bucket] section. Bucket names are global, so
    it includes the account and region; launch works it out the same way."""
    name = f"ec2-job-runner-{recipe_name}-{account}-{region}"
    if len(name) > 63:
        raise UserError(f"Recipe {recipe_name}: its name is too long for a bucket name ({name})")
    return name


@dataclass
class NetworkConfig:
    vpc_id: str
    security_group_id: str
    subnets: dict[str, str]  # availability zone -> subnet ID
    stack_name: str | None = None  # set when setup created the VPC with CloudFormation


@dataclass
class RecipeAccountConfig:
    instance_profile: str
    role_arn: str | None = None
    stack_name: str | None = None  # set when setup created the role with CloudFormation
    extra: dict = field(default_factory=dict)


def _from_dict(cls, data: dict):
    """Build a settings dataclass, ignoring keys it doesn't know (written by a newer or older version)."""
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})


def read_param(ssm, name: str) -> dict | None:
    try:
        value = ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ParameterNotFound":
            return None
        raise
    return json.loads(value)


def write_param(ssm, name: str, data: dict, description: str) -> None:
    ssm.put_parameter(
        Name=name,
        Value=json.dumps(data, indent=2, sort_keys=True),
        Type="String",
        Overwrite=True,
        Description=description,
    )


def load_network(ssm) -> NetworkConfig:
    data = read_param(ssm, NETWORK_PARAM)
    if data is None:
        raise UserError(
            f"This account isn't set up for ec2-job-runner yet (no {NETWORK_PARAM} parameter).\n"
            "An admin needs to run: ec2-job setup <recipe>"
        )
    return _from_dict(NetworkConfig, data)


def save_network(ssm, network: NetworkConfig) -> None:
    write_param(ssm, NETWORK_PARAM, asdict(network), "ec2-job-runner network settings (written by ec2-job setup)")


def load_recipe_config(ssm, recipe_name: str) -> RecipeAccountConfig | None:
    data = read_param(ssm, recipe_param(recipe_name))
    return _from_dict(RecipeAccountConfig, data) if data is not None else None


def save_recipe_config(ssm, recipe_name: str, config: RecipeAccountConfig) -> None:
    write_param(
        ssm,
        recipe_param(recipe_name),
        asdict(config),
        f"ec2-job-runner settings for the {recipe_name} recipe (written by ec2-job setup)",
    )
