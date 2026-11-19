"""AWS session, identity and owner-tag helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass

import boto3

DEFAULT_REGION = "us-east-1"
EMAIL_RE = re.compile(r"^[^@\s/]+@[^@\s/]+\.[^@\s/]+$")


class UserError(Exception):
    """An error to show the user as a plain message, without a traceback."""


def make_session(aws_profile: str | None, region: str | None) -> boto3.Session:
    return boto3.Session(profile_name=aws_profile, region_name=region or DEFAULT_REGION)


@dataclass(frozen=True)
class Identity:
    account: str
    arn: str

    @property
    def session_name(self) -> str | None:
        """The session name of an assumed role. For AWS SSO this is the user's sign-in name (usually an email)."""
        if ":assumed-role/" not in self.arn:
            return None
        return self.arn.rsplit("/", 1)[-1]


def get_identity(session: boto3.Session) -> Identity:
    response = session.client("sts").get_caller_identity()
    return Identity(account=response["Account"], arn=response["Arn"])


def owner_from_identity(identity: Identity) -> str | None:
    """The owner email for the wri:owner tag, taken from the SSO session name, if it looks like an email."""
    name = identity.session_name
    if name and EMAIL_RE.match(name):
        return name.lower()
    return None


def validate_owner(value: str) -> str:
    owner = value.strip().lower()
    if not EMAIL_RE.match(owner):
        raise UserError(f"--owner must be an email address, got {value!r}")
    return owner
