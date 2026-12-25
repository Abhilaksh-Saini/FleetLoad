"""Project config: fleetload.toml in the run folder ties each environment to real hostnames.

    [targets]
    staging    = ["*.staging.example.com", "localhost", "127.0.0.1"]
    production = ["www.example.com", "api.example.com"]

When the file exists, an omitted environment is inferred from the matching hostname. An explicit
label must match its host list. Without the file, the default environment is staging.
"""
from __future__ import annotations

import fnmatch
import tomllib
from pathlib import Path
from urllib.parse import urlparse

CONFIG_NAME = "fleetload.toml"


def _matches(host: str, patterns) -> bool:
    return any(fnmatch.fnmatch(host, str(p).lower()) for p in patterns)


def validate_environment_policy(test, root=".") -> str:
    """Validate an explicit environment label or infer it from the configured target host."""
    path = Path(root) / CONFIG_NAME
    if not path.exists():
        return test.environment or "staging"
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as e:
        raise ValueError(f"cannot read {CONFIG_NAME}: {e}") from None
    targets = cfg.get("targets")
    if not isinstance(targets, dict):
        raise ValueError(f"{CONFIG_NAME} needs a [targets] table")
    host = urlparse(test.target).hostname.lower()
    matched = [env for env, patterns in targets.items()
               if isinstance(patterns, list) and _matches(host, patterns)]
    if test._environment_explicit:
        mine = targets.get(test.environment)
        if not isinstance(mine, list):
            raise ValueError(f"{CONFIG_NAME} has no [targets].{test.environment} list")
        if _matches(host, mine):
            return test.environment
        for env in matched:
            if env != test.environment:
                raise ValueError(f"{host} belongs to environment {env!r} in {CONFIG_NAME}, but "
                                 f"the test says environment={test.environment!r}")
        raise ValueError(f"{host} is not listed in [targets].{test.environment} in {CONFIG_NAME}")
    if len(matched) == 1:
        return matched[0]
    if not matched:
        raise ValueError(f"{host} is not listed in any [targets] environment in {CONFIG_NAME}")
    raise ValueError(f"{host} matches multiple environments in {CONFIG_NAME}; set environment explicitly")


def check_target(test, root=".") -> None:
    """Backward-compatible target-policy validation."""
    validate_environment_policy(test, root)
