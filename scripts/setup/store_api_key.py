#!/usr/bin/env python3
"""One-time setup: store a provider's API key in the OS keychain.

Usage:
    python scripts/setup/store_api_key.py gemini

Never pass the key as a CLI argument (it would land in shell history
and process listings) — this prompts for it via ``getpass`` instead, so
it is never echoed to the terminal and never logged.
"""

from __future__ import annotations

import sys
from getpass import getpass
from pathlib import Path

# Run as a plain script (not `python -m`), so `backend` isn't on sys.path
# by default on this machine — a known hatchling/pip editable-install
# quirk (see pyproject.toml's pytest `pythonpath` comment for the pytest
# side of the same issue). Self-contained fix: add the project root.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.security.secrets import set_api_key  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: python {sys.argv[0]} <provider>", file=sys.stderr)
        print("Example: python scripts/setup/store_api_key.py gemini", file=sys.stderr)
        return 1

    provider = sys.argv[1]
    key = getpass(f"Enter the {provider} API key (input hidden): ").strip()
    if not key:
        print("No key entered — nothing stored.", file=sys.stderr)
        return 1

    set_api_key(provider, key)
    print(f"Stored an API key for '{provider}' in the OS keychain.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
