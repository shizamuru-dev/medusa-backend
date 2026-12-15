"""Version management module for Medusa Backend."""

import os
import tomllib
from functools import cache
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@cache
def get_version() -> str:
    if version := os.getenv("APP_VERSION"):
        return version

    with (PROJECT_ROOT / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)["project"]["version"]


def get_git_commit() -> str | None:
    return os.getenv("APP_COMMIT")


def get_git_branch() -> str | None:
    return os.getenv("APP_BRANCH")


def get_build_number() -> str | None:
    return os.getenv("APP_BUILD_NUMBER")
