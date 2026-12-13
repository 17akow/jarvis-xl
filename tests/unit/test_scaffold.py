"""Milestone 1 scaffold verification.

These tests exist only to confirm the package structure created in
Milestone 1 is importable and correctly laid out. They intentionally test
nothing about business logic, since none exists yet. As each subsystem
gains real implementation in later milestones, its own dedicated test
module should supersede the relevant assertions here.
"""

import importlib

import backend

EXPECTED_SUBPACKAGES = [
    "backend.api",
    "backend.agents",
    "backend.managers",
    "backend.services",
    "backend.tools",
    "backend.workflows",
    "backend.memory",
    "backend.knowledge",
    "backend.models",
    "backend.providers",
    "backend.events",
    "backend.security",
    "backend.storage",
    "backend.config",
    "backend.core",
    "backend.utils",
]


def test_backend_package_imports() -> None:
    """The root backend package must import without error."""
    assert backend.__doc__ is not None


def test_all_documented_subpackages_are_importable() -> None:
    """Every subpackage listed in DIRECTORY_STRUCTURE.md §3 must exist and
    be importable as a Python package.
    """
    for module_name in EXPECTED_SUBPACKAGES:
        module = importlib.import_module(module_name)
        assert module.__doc__ is not None, f"{module_name} is missing a docstring"
