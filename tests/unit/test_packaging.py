"""Build reproducibility (0.11.0): what the image installs is the hashed lock, the
lock follows requirements.txt, and the base image is pinned by digest. These are
text checks on the repository's own files -- they fail when a pin is changed in
one place and the lock (or pyproject) is not regenerated."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from app import __version__

ROOT = Path(__file__).resolve().parents[2]
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s\\;]+)", re.M)


def pins(name: str) -> dict[str, str]:
    return {m.group(1).lower(): m.group(2) for m in PIN.finditer((ROOT / name).read_text(encoding="utf-8"))}


def test_runtime_lock_covers_and_matches_requirements():
    direct, lock = pins("requirements.txt"), pins("requirements.lock")
    assert direct and {k: lock.get(k) for k in direct} == direct
    assert len(lock) > len(direct)  # transitive packages are pinned too


def test_dev_lock_is_the_runtime_lock_plus_dev_tools():
    lock, dev = pins("requirements.lock"), pins("requirements-dev.lock")
    assert {k: dev.get(k) for k in lock} == lock
    assert {k: dev.get(k) for k in pins("requirements-dev.txt")} == pins("requirements-dev.txt")


@pytest.mark.parametrize("name", ["requirements.lock", "requirements-dev.lock"])
def test_every_locked_package_has_hashes(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", text)
    packages = [b for b in blocks if PIN.match(b)]
    assert packages and all("--hash=sha256:" in b for b in packages)


def test_pyproject_agrees_with_requirements_and_the_package_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == __version__
    declared = dict(d.lower().split("==") for d in project["dependencies"])
    assert declared == pins("requirements.txt")
    dev = dict(d.lower().split("==") for d in project["optional-dependencies"]["dev"])
    assert {k: v for k, v in pins("requirements-dev.txt").items()} == dev


def test_image_installs_the_lock_on_a_digest_pinned_base():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.12-slim@sha256:[0-9a-f]{64}$", dockerfile, re.M)
    assert "pip install --require-hashes -r requirements.lock" in dockerfile
    assert "pip install -r requirements.txt" not in dockerfile
