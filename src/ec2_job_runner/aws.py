"""AWS session, identity and owner-tag helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError

DEFAULT_REGION = "us-east-1"
SSO_ROLE_RE = re.compile(r":assumed-role/AWSReservedSSO_(?P<permission_set>.+)_[0-9a-f]{16}/")
EMAIL_RE = re.compile(r"^[^@\s/]+@[^@\s/]+\.[^@\s/]+$")


class UserError(Exception):
    """An error to show the user as a plain message, without a traceback."""


def make_session(aws_profile: str | None, region: str | None) -> boto3.Session:
    return boto3.Session(profile_name=aws_profile, region_name=region or DEFAULT_REGION)


@dataclass(frozen=True)
class Identity:
    account: str
    arn: str
    account_name: str | None = None

    @property
    def account_label(self) -> str:
        """`name (number)`, or just the number if the name isn't known."""
        return f"{self.account_name} ({self.account})" if self.account_name else self.account

    @property
    def permission_set(self) -> str | None:
        """The SSO permission set, from a role named AWSReservedSSO_<permission set>_<16 hex digits>."""
        match = SSO_ROLE_RE.search(self.arn)
        return match["permission_set"] if match else None

    @property
    def session_name(self) -> str | None:
        """The session name of an assumed role. For AWS SSO this is the user's sign-in name (usually an email)."""
        if ":assumed-role/" not in self.arn:
            return None
        return self.arn.rsplit("/", 1)[-1]


def get_identity(session: boto3.Session, with_account_name: bool = False) -> Identity:
    response = session.client("sts").get_caller_identity()
    name = account_name(session) if with_account_name else None
    return Identity(account=response["Account"], arn=response["Arn"], account_name=name)


def account_name(session: boto3.Session) -> str | None:
    """The account's name, best effort. account:GetAccountInformation is allowed by PowerUserAccess."""
    try:
        return session.client("account").get_account_information().get("AccountName")
    except (ClientError, BotoCoreError):
        return None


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
