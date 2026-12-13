"""Manager-owned data access for the channel tables.

Nothing outside ``backend/managers/channels/`` touches
``channel_threads`` or ``channel_messages`` (COWORK_ZONE.md §3.2,
PROJECT_RULES §13). Repositories return DTOs, never rows, and reach
storage only through the Database Manager's query API — no database
driver is imported anywhere in this package, which
``tests/unit/test_database_boundary.py`` enforces structurally.
"""

from backend.managers.channels.repositories.messages import MessageRepository
from backend.managers.channels.repositories.threads import ThreadRepository

__all__ = ["MessageRepository", "ThreadRepository"]
