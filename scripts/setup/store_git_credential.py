#!/usr/bin/env python3
"""One-time setup: store a SCOPED git push credential for one workspace.

Usage:
    python scripts/setup/store_git_credential.py <workspace>

Store a **fine-grained GitHub PAT scoped to that single repository** (or a
repo-scoped deploy token). Its blast radius is one repo — not the owner's
whole account, and not the general SSH key. The token is prompted via
``getpass`` (never echoed, never in shell history / process listings) and
stored in the OS keychain, exactly like an API key
(``store_api_key.py``). It is never written to a plaintext file and never
reaches the Claude-Code sandbox.

The username may be left blank — it defaults to ``x-access-token``, which
is what GitHub expects alongside a PAT.
"""

from __future__ import annotations

import sys
from getpass import getpass
from pathlib import Path

# Run as a plain script (not `python -m`): add the project root so
# `backend` imports resolve (same hatchling editable-install quirk noted
# in store_api_key.py).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.security.git_credentials import set_push_credential  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: python {sys.argv[0]} <workspace>", file=sys.stderr)
        print("Example: python scripts/setup/store_git_credential.py my-project", file=sys.stderr)
        return 1

    workspace = sys.argv[1]
    print(
        "Store a fine-grained PAT scoped to ONLY this repo (blast radius = one repo).",
        file=sys.stderr,
    )
    username = input("Username (blank = 'x-access-token'): ").strip()
    token = getpass(f"Enter the scoped push token for '{workspace}' (input hidden): ").strip()
    if not token:
        print("No token entered — nothing stored.", file=sys.stderr)
        return 1

    set_push_credential(workspace, username, token)
    print(f"Stored a scoped push credential for workspace '{workspace}' in the OS keychain.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
