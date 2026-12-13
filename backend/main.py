"""FastAPI entry point.

The module-level ``app`` object is what ``uvicorn backend.main:app``
serves. All actual wiring — the ``ServiceRegistry``, the lifespan, the
middleware, the routers — lives in ``backend.bootstrap.create_app()``
(the composition root); this module's only jobs are to configure
logging once at import time and expose ``app`` / a dev-server entry
point.
"""

from __future__ import annotations

import uvicorn

from backend.bootstrap import create_app
from backend.core.logging import configure_logging

configure_logging()

app = create_app()


def main() -> None:
    """Run the development server directly: ``python -m backend.main``."""
    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000, reload=True)


if __name__ == "__main__":
    main()
