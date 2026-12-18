"""requirements-dev.in must mirror pyproject.toml's dev dependency set.

The file exists only so Dependabot sees a pip-compile source for
requirements-dev.txt (#980); pyproject.toml stays the source of truth.
"""

from __future__ import annotations

import tomllib
from collections import Counter
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def _normalise(spec: str) -> str:
    req = Requirement(spec)
    specifier = ",".join(sorted(str(s) for s in req.specifier))
    return f"{req.name.lower().replace('_', '-')}{specifier}"


def _pyproject_requirements() -> list[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return [
        _normalise(spec)
        for spec in [*project["dependencies"], *project["optional-dependencies"]["dev"]]
    ]


def _in_file_requirements() -> list[str]:
    lines = (ROOT / "requirements-dev.in").read_text(encoding="utf-8").splitlines()
    return [
        _normalise(line.split("#", 1)[0].strip()) for line in lines if line.split("#", 1)[0].strip()
    ]


def test_requirements_dev_in_matches_pyproject():
    expected = Counter(_pyproject_requirements())
    actual = Counter(_in_file_requirements())
    duplicates = sorted(r for r, n in actual.items() if n > 1)
    missing = sorted((expected - actual).elements())
    extra = sorted((actual - expected).elements())
    assert not (duplicates or missing or extra), (
        "requirements-dev.in is out of sync with pyproject.toml "
        "([project].dependencies + optional-dependencies.dev). The file exists so "
        "Dependabot has a pip-compile source for requirements-dev.txt (#980); "
        "keep it identical to pyproject.toml.\n"
        f"  in pyproject.toml but missing from requirements-dev.in: {missing}\n"
        f"  in requirements-dev.in but not in pyproject.toml: {extra}\n"
        f"  duplicated in requirements-dev.in: {duplicates}"
    )
