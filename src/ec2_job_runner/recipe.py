"""Loading recipes (built-in TOML files)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from importlib import resources

from .aws import UserError

_RECIPE_PACKAGE = "ec2_job_runner.recipes"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(frozen=True)
class Recipe:
    name: str
    description: str
    project_tag: str
    instance_types: dict[str, list[str]]  # group name -> instance types
    default_max_hours: float
    arch: str = "amd64"
    root_volume_gb: int | None = None
    setup_script: str = ""
    default_command: str = ""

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

    return Recipe(
        name=data.get("name", name),
        description=data.get("description", ""),
        project_tag=data.get("project_tag", name),
        instance_types={group: list(ts) for group, ts in types.items()},
        default_max_hours=float(instance.get("default_max_hours", 36)),
        arch=instance.get("arch", "amd64"),
        root_volume_gb=instance.get("root_volume_gb"),
        setup_script=setup_script,
        default_command=data.get("run", {}).get("default_command", "").strip(),
    )
