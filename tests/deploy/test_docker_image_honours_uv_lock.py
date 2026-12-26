"""The Docker image's Python packages must be the versions uv.lock pins.

``uv pip install`` ignores uv.lock. An image built that way shipped fastapi
0.165.1 with opentelemetry-api 1.46.0 against a lock pinning 0.136.3 / 1.45.2,
and every request returned 500. The Dockerfile now constrains each install to
uv.lock and runs ``deploy/docker/check_lock_pins.py`` to fail the build on any
drift. These tests cover the checker and that the Dockerfile keeps using it.
"""

from __future__ import annotations

import re
from pathlib import Path

from deploy.docker.check_lock_pins import locked_versions, mismatches

_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _ROOT / "deploy/docker/Dockerfile"

_PYPI = {"registry": "https://pypi.org/simple"}
_LOCK = {
    "package": [
        {"name": "fastapi", "version": "0.136.3", "source": _PYPI},
        {"name": "opentelemetry-api", "version": "1.45.2", "source": _PYPI},
        # Conflicting extras resolve in separate forks, so one name can carry two versions.
        {"name": "protobuf", "version": "6.33.6", "source": _PYPI},
        {"name": "protobuf", "version": "7.35.1", "source": _PYPI},
        {"name": "omnigent", "version": "0.1.0", "source": {"editable": "."}},
        {"name": "Typing_Extensions", "version": "4.15.0", "source": _PYPI},
    ]
}


def test_production_skew_is_reported() -> None:
    installed = {"fastapi": "0.165.1", "opentelemetry-api": "1.46.0"}
    assert mismatches(locked_versions(_LOCK), installed) == [
        "fastapi 0.165.1 installed, uv.lock pins 0.136.3",
        "opentelemetry-api 1.46.0 installed, uv.lock pins 1.45.2",
    ]


def test_locked_versions_pass() -> None:
    installed = {
        "fastapi": "0.136.3",
        "opentelemetry-api": "1.45.2",
        "protobuf": "7.35.1",
        "typing-extensions": "4.15.0",
    }
    assert mismatches(locked_versions(_LOCK), installed) == []


def test_any_forked_version_passes_but_others_fail() -> None:
    pins = locked_versions(_LOCK)
    assert mismatches(pins, {"protobuf": "6.33.6"}) == []
    assert mismatches(pins, {"protobuf": "7.36.2"}) == [
        "protobuf 7.36.2 installed, uv.lock pins 6.33.6, 7.35.1"
    ]


def test_local_and_unlocked_packages_are_skipped() -> None:
    installed = {"omnigent": "9.9.9", "pip": "25.0"}
    assert mismatches(locked_versions(_LOCK), installed) == []


def test_every_python_install_in_dockerfile_is_constrained() -> None:
    """Each ``uv pip install`` / ``pip install`` of project deps carries ``-c``.

    The one exception is the bootstrap ``pip install uv``.
    """
    text = _DOCKERFILE.read_text()
    joined = re.sub(r"\\\n\s*", " ", text)
    installs = [
        line
        for line in joined.splitlines()
        if re.search(r"\bpip install\b", line) and not line.lstrip().startswith("#")
    ]
    unconstrained = [
        line.strip()
        for line in installs
        if " -c " not in line and not line.rstrip().endswith(" uv")
    ]
    assert installs, "no pip installs found; the test is matching nothing"
    assert unconstrained == []


def test_dockerfile_copies_lock_and_runs_the_check() -> None:
    text = _DOCKERFILE.read_text()
    assert "COPY pyproject.toml setup.py uv.lock ./" in text
    assert "uv export --frozen" in text
    # Every shipped Python environment (server, managed host, OpenShell host) is checked.
    assert text.count("python /tmp/check_lock_pins.py /build/uv.lock") == 3
