"""The install manifests must agree with the package they install.

Four files carry the version and the role list by hand. A mismatch only
shows up on a stranger's Mac, so it is checked here.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from mailshepherd_mcp.permissions import DEFAULT_ROLE, ROLES

ROOT = Path(__file__).parent.parent


def _json(path: str) -> dict:
    return json.loads((ROOT / path).read_text())


BUNDLE = _json("manifest.json")
PLUGIN = _json(".claude-plugin/plugin.json")
REGISTRY = _json("server.json")
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]


def test_every_manifest_has_the_package_version() -> None:
    versions = {
        "manifest.json": BUNDLE["version"],
        "plugin.json": PLUGIN["version"],
        "server.json": REGISTRY["version"],
        "server.json package": REGISTRY["packages"][0]["version"],
    }
    assert versions == dict.fromkeys(versions, PROJECT["version"])


def test_registry_entry_matches_the_package() -> None:
    """The registry reads the name from the README on PyPI to prove ownership."""
    assert REGISTRY["packages"][0]["identifier"] == PROJECT["name"]
    readme = (ROOT / "README.md").read_text()
    assert re.search(rf"mcp-name: {re.escape(REGISTRY['name'])}\s", readme)
    assert len(REGISTRY["description"]) <= 100


def test_every_install_offers_the_real_roles_and_starts_read_only() -> None:
    plugin_role = PLUGIN["userConfig"]["role"]
    [registry_role] = REGISTRY["packages"][0]["environmentVariables"]
    bundle_role = BUNDLE["user_config"]["role"]

    assert plugin_role["options"] == registry_role["choices"] == list(ROLES)
    assert all(role in bundle_role["description"] for role in ROLES)
    for field in (plugin_role, registry_role, bundle_role):
        assert field["default"] == DEFAULT_ROLE == "reader"


@pytest.mark.parametrize(
    "server",
    [BUNDLE["server"]["mcp_config"], PLUGIN["mcpServers"]["mailshepherd"]],
    ids=["bundle", "plugin"],
)
def test_bundled_server_runs_the_locked_package(server: dict) -> None:
    assert server["command"] == "uv"
    assert "--frozen" in server["args"]
    assert server["args"][-1] in PROJECT["scripts"]
    assert server["env"] == {"MAILSHEPHERD_MCP_ROLE": "${user_config.role}"}


def test_entry_point_runs_as_a_plain_file() -> None:
    """A bundle host may run the file directly, without ``-m``."""
    done = subprocess.run(
        [sys.executable, ROOT / BUNDLE["server"]["entry_point"], "--version"],
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == PROJECT["version"], done.stderr


def test_skill_names_only_things_the_server_has() -> None:
    """A tool, argument or reason that was renamed must not live on here."""
    [skill] = (ROOT / "skills").glob("*/SKILL.md")
    text = skill.read_text()
    assert f"\nname: {skill.parent.name}\n" in text

    source = "\n".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
    names = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text))
    assert "find_buried_important" in names
    assert {n for n in names if not re.search(rf"\b{n}\b", source)} == set()
