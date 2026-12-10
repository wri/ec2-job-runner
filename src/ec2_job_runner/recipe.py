"""Loading recipes (built-in TOML files)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from importlib import resources

from .aws import UserError

_RECIPE_PACKAGE = "ec2_job_runner.recipes"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class Latest:
    """Where a variable's value "latest" is looked up: a file in the recipe's bucket, either JSON (`field` is the
    value; its other fields describe it, e.g. a commit's author and subject) or one line of text (the value)."""

    file: str
    field: str = "value"


@dataclass(frozen=True)
class Variable:
    """A setting the recipe's setup script or command reads from the environment, e.g. which branch to check out.
    Launch shows it with its default (or asks, if it has none); users change it with --env NAME=VALUE."""

    label: str
    default: str | None = None
    latest: Latest | None = None  # with this, "latest" is looked up at launch (see cli.resolve_latest)


@dataclass(frozen=True)
class RecipeBucket:
    """A private S3 bucket `ec2-job setup` creates in the recipe's stack, which its role can read and write.
    Instances get its name in EC2_JOB_RUNNER_BUCKET."""

    expire_days: int | None = None  # delete objects this many days after they were last written
    # Prefixes the role may list (s3:ListBucket), e.g. ("package-cache/",). Listing also turns "access denied" for a
    # missing object into "not found".
    list_prefixes: tuple[str, ...] = ()
    # Prefixes the role may write to (s3:PutObject). The role can read the whole bucket either way; empty = write
    # anywhere in it.
    write_prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Recipe:
    name: str
    description: str
    project_tag: str
    instance_types: dict[str, list[str]]  # group name -> instance types
    default_max_hours: float
    arch: str = "amd64"
    root_volume_gb: int | None = None
    ami_param: str | None = None  # SSM parameter holding the image ID; None = Ubuntu 24.04 (UBUNTU_AMI_PARAM)
    setup_script: str = ""
    default_command: str = ""
    terminate_when_done: bool = False  # default for --terminate-when-done / --keep-running
    variables: dict[str, Variable] = field(default_factory=dict)
    role_statements: list[dict] = field(default_factory=list)  # IAM statements for the role setup creates
    bucket: RecipeBucket | None = None  # a private bucket of the recipe's own (its [bucket] section)

    @property
    def all_instance_types(self) -> list[str]:
        return [t for group in self.instance_types.values() for t in group]


def list_recipes() -> list[str]:
    files = resources.files(_RECIPE_PACKAGE).iterdir()
    return sorted(f.name.removesuffix(".toml") for f in files if f.name.endswith(".toml"))


def load_recipe(name: str) -> Recipe:
    if not _NAME_RE.match(name) or name not in list_recipes():
        raise UserError(f"Unknown recipe {name!r}. Available: {', '.join(list_recipes())}")
    root = resources.files(_RECIPE_PACKAGE)
    data = tomllib.loads((root / f"{name}.toml").read_text())

    instance = data.get("instance", {})
    setup = data.get("setup", {})
    if setup.get("script") and setup.get("script_file"):
        raise UserError(f"Recipe {name}: set setup.script or setup.script_file, not both")
    setup_script = setup.get("script", "")
    if setup.get("script_file"):
        setup_script = (root / setup["script_file"]).read_text()

    types = instance.get("types", {})
    if not types or not all(types.values()):
        raise UserError(f"Recipe {name}: instance.types needs at least one non-empty group")

    ami_param = instance.get("ami_param")
    if ami_param is not None and not (isinstance(ami_param, str) and ami_param.startswith("/")):
        raise UserError(f"Recipe {name}: instance.ami_param must be an SSM parameter path starting with /")

    variables = {}
    for var_name, var in data.get("variables", {}).items():
        if not _ENV_KEY_RE.match(var_name):
            raise UserError(f"Recipe {name}: invalid variable name {var_name!r}")
        default = var.get("default")
        latest = None
        if "latest" in var:
            spec = var["latest"] if isinstance(var["latest"], dict) else {}
            file, field_name = spec.get("file"), spec.get("field", "value")
            if not (isinstance(file, str) and file and not file.startswith("/") and isinstance(field_name, str)):
                raise UserError(
                    f'Recipe {name}: variables.{var_name}.latest must be {{ file = "path/in/bucket", field = "..." }}'
                )
            latest = Latest(file=file, field=field_name)
        variables[var_name] = Variable(
            label=var.get("label", var_name), default=None if default is None else str(default), latest=latest
        )

    statements = data.get("role", {}).get("statements", [])
    for statement in statements:
        if not {"Effect", "Action", "Resource"} <= statement.keys():
            raise UserError(f"Recipe {name}: each role statement needs Effect, Action and Resource")

    terminate_when_done = data.get("run", {}).get("terminate_when_done", False)
    if not isinstance(terminate_when_done, bool):
        raise UserError(f"Recipe {name}: [run] terminate_when_done must be true or false")

    bucket = None
    if "bucket" in data:
        expire_days = data["bucket"].get("expire_days")
        if expire_days is not None and not (type(expire_days) is int and expire_days > 0):
            raise UserError(f"Recipe {name}: [bucket] expire_days must be a whole number of days")
        prefixes = {}
        for key in ("list_prefixes", "write_prefixes"):
            value = data["bucket"].get(key, [])
            if not (isinstance(value, list) and all(isinstance(p, str) and p.endswith("/") for p in value)):
                raise UserError(f'Recipe {name}: [bucket] {key} must be a list of prefixes ending in "/"')
            prefixes[key] = tuple(value)
        bucket = RecipeBucket(expire_days=expire_days, **prefixes)

    if bucket is None and any(v.latest for v in variables.values()):
        raise UserError(f"Recipe {name}: a variable's latest file is in the recipe's bucket, so it needs [bucket]")

    return Recipe(
        name=data.get("name", name),
        description=data.get("description", ""),
        project_tag=data.get("project_tag", name),
        instance_types={group: list(ts) for group, ts in types.items()},
        default_max_hours=float(instance.get("default_max_hours", 36)),
        arch=instance.get("arch", "amd64"),
        root_volume_gb=instance.get("root_volume_gb"),
        ami_param=ami_param,
        setup_script=setup_script,
        default_command=data.get("run", {}).get("default_command", "").strip(),
        terminate_when_done=terminate_when_done,
        variables=variables,
        role_statements=statements,
        bucket=bucket,
    )
