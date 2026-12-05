"""Fail when a Python package installed in the image is not the version uv.lock pins.

``uv pip install`` resolves against the pyproject ranges and ignores uv.lock,
so an image can silently ship versions nobody tested. That happened once: an
image built from a commit whose lock pinned fastapi 0.136.3 and
opentelemetry-api 1.45.2 shipped fastapi 0.165.1 with opentelemetry-api 1.46.0,
and every request failed with a TypeError inside fastapi's telemetry
middleware.

Usage (inside the image, stdlib only)::

    python check_lock_pins.py /build/uv.lock

Every installed distribution that uv.lock knows is checked. A package the lock
lists at several versions (conflicting extras resolve in separate forks) passes
when the installed version is any of them. Local packages (editable, path,
directory or virtual sources) are skipped: they are this repo's own code, not
dependencies. Installed packages the lock does not list (pip in the venv) are
skipped too.
"""

from __future__ import annotations

import re
import sys
import tomllib
from importlib import metadata
from pathlib import Path

_LOCAL_SOURCES = frozenset({"editable", "path", "directory", "virtual"})


def normalize(name: str) -> str:
    """PEP 503 name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_versions(lock: dict) -> dict[str, set[str]]:
    """Map each non-local package in a parsed uv.lock to its locked versions."""
    pins: dict[str, set[str]] = {}
    for pkg in lock.get("package", []):
        if _LOCAL_SOURCES & set(pkg.get("source", {})):
            continue
        if "version" not in pkg:
            continue
        pins.setdefault(normalize(pkg["name"]), set()).add(pkg["version"])
    return pins


def installed_versions() -> dict[str, str]:
    """Map each installed distribution to its version."""
    return {normalize(d.metadata["Name"]): d.version for d in metadata.distributions()}


def mismatches(pins: dict[str, set[str]], installed: dict[str, str]) -> list[str]:
    """Describe each installed package whose version the lock does not pin."""
    return [
        f"{name} {version} installed, uv.lock pins {', '.join(sorted(pins[name]))}"
        for name, version in sorted(installed.items())
        if name in pins and version not in pins[name]
    ]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} <path to uv.lock>", file=sys.stderr)
        return 2
    pins = locked_versions(tomllib.loads(Path(argv[1]).read_text()))
    installed = installed_versions()
    bad = mismatches(pins, installed)
    if bad:
        print(f"{len(bad)} installed package(s) differ from uv.lock:", file=sys.stderr)
        for line in bad:
            print(f"  {line}", file=sys.stderr)
        return 1
    checked = sum(1 for name in installed if name in pins)
    print(f"{checked} installed packages match uv.lock")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
