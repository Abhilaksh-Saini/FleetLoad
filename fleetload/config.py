"""Project config: fleetload.toml in the run folder ties each environment to real hostnames.

    [targets]
    staging    = ["*.staging.example.com", "localhost", "127.0.0.1"]
    production = ["www.example.com", "api.example.com"]

When the file exists, a test must name a host that belongs to its declared environment. A host
that belongs to the other environment is refused with a specific message. Without the file,
nothing is enforced; create one to stop a wrong `environment=` label from bypassing the
production guardrails.
"""
from __future__ import annotations

import fnmatch
import tomllib
from pathlib import Path
from urllib.parse import urlparse

CONFIG_NAME = "fleetload.toml"


def _matches(host: str, patterns) -> bool:
    return any(fnmatch.fnmatch(host, str(p).lower()) for p in patterns)


def check_target(test, root=".") -> None:
    path = Path(root) / CONFIG_NAME
    if not path.exists():
        return
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as e:
        raise ValueError(f"cannot read {CONFIG_NAME}: {e}") from None
    targets = cfg.get("targets")
    if not isinstance(targets, dict):
        raise ValueError(f"{CONFIG_NAME} needs a [targets] table")
    mine = targets.get(test.environment)
    if not isinstance(mine, list):
        raise ValueError(f"{CONFIG_NAME} has no [targets].{test.environment} list")
    host = urlparse(test.target).hostname.lower()
    if _matches(host, mine):
        return
    for env, patterns in targets.items():
        if env != test.environment and isinstance(patterns, list) and _matches(host, patterns):
            raise ValueError(f"{host} belongs to environment {env!r} in {CONFIG_NAME}, but the "
                             f"test says environment={test.environment!r}")
    raise ValueError(f"{host} is not listed in [targets].{test.environment} in {CONFIG_NAME}")
