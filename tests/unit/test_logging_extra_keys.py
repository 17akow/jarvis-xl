"""No ``logger.*(extra={...})`` key may collide with a LogRecord attribute.

**Why this test exists, in one incident.** ``knowledge_manager.write_note``
logged ``extra={"created": ...}``. ``created`` is the LogRecord's own
timestamp field, and ``logging`` refuses to shadow it — it raises
``KeyError: "Attempt to overwrite 'created' in LogRecord"``. The line ran
AFTER the note had been written to the vault and audited as a success, so
the file was on disk, the audit said success, and the tool told the owner
"Failed to save the note."

**The unit tests could not have caught it, and that is the point.** pytest
leaves the root logger at WARNING, so ``logger.info(...)`` returns before it
ever builds a record; the offending argument is never evaluated against the
reserved names. Every test of that write path passed. Only running the real
app — which calls ``configure_logging()`` and sets INFO — reached the bug.

So the guard cannot be "call the logger and see". It has to be static: read
the source, find every ``extra=`` dict literal, and check its keys against
the reserved set. That catches the whole class at author time, in every
module, at any log level.

Dynamic keys (``extra=some_dict``) are not checked — nothing to read
statically. There are none today; if one appears, the reviewer's job is to
know this rule applies to it too.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"


def _reserved_log_record_attributes() -> frozenset[str]:
    """Everything ``logging`` populates on a record, taken from a real
    record rather than a copied-out list — a hardcoded list would drift
    with the Python version, and this must track the interpreter actually
    running.

    ``message`` and ``asctime`` are added by hand: they are not on a fresh
    record, but ``Logger.makeRecord`` rejects them explicitly because the
    formatter sets them later.
    """
    record = logging.LogRecord("n", logging.INFO, "p", 1, "m", None, None)
    return frozenset(record.__dict__) | {"message", "asctime"}


def _extra_keys_in(source: str) -> list[tuple[str, int]]:
    """Every literal key of every ``extra={...}`` in one module."""
    found: list[tuple[str, int]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "extra" or not isinstance(keyword.value, ast.Dict):
                continue
            for key in keyword.value.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    found.append((key.value, key.lineno))
    return found


def test_no_log_extra_shadows_a_logrecord_attribute() -> None:
    reserved = _reserved_log_record_attributes()
    offenders: list[str] = []
    for path in sorted(BACKEND_ROOT.rglob("*.py")):
        for key, lineno in _extra_keys_in(path.read_text(encoding="utf-8")):
            if key in reserved:
                offenders.append(f"{path.relative_to(BACKEND_ROOT.parent)}:{lineno} extra={key!r}")

    assert offenders == [], (
        "These log calls would raise KeyError at INFO level and are invisible "
        "to tests that do not enable logging. Rename the key (e.g. 'created' "
        f"-> 'note_created'). Offenders: {offenders}"
    )


def test_the_scanner_actually_finds_extra_keys() -> None:
    """Guard against the sweep above passing vacuously — an AST change or a
    typo that silently matched nothing would make it green forever."""
    keys = [
        key
        for path in BACKEND_ROOT.rglob("*.py")
        for key, _ in _extra_keys_in(path.read_text(encoding="utf-8"))
    ]
    assert len(keys) > 50, f"expected the backend to log plenty of extras, found {len(keys)}"
    assert "event" in keys, "the project's standard 'event' key was not seen — scanner is broken"


def test_reserved_set_contains_the_attribute_that_caused_the_incident() -> None:
    """If a future Python stopped populating ``created``, the guard above
    would quietly stop protecting the exact case it was written for."""
    reserved = _reserved_log_record_attributes()
    assert "created" in reserved
    assert "message" in reserved and "asctime" in reserved
