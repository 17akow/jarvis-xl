"""Manager-owned data access for the cowork tables.

Nothing outside ``backend/managers/cowork/`` touches ``cowork_zones``,
``cowork_members``, ``cowork_tasks``, ``surface_locks`` or the governance
tables added in Phase 2a
(COWORK_ZONE.md §3.1, PROJECT_RULES §13). Repositories return DTOs, never
rows, and reach storage only through the Database Manager's query API —
no database driver is imported anywhere in this package, which
``tests/unit/test_database_boundary.py`` enforces structurally.
"""

from backend.managers.cowork.repositories.approvals import ApprovalRepository
from backend.managers.cowork.repositories.audit import AuditRepository
from backend.managers.cowork.repositories.guardrail_events import (
    GuardrailEventRepository,
)
from backend.managers.cowork.repositories.locks import SurfaceLockRepository
from backend.managers.cowork.repositories.peer_tiers import PeerTierRepository
from backend.managers.cowork.repositories.tasks import TaskRepository
from backend.managers.cowork.repositories.zones import ZoneRepository

__all__ = [
    "ApprovalRepository",
    "AuditRepository",
    "GuardrailEventRepository",
    "PeerTierRepository",
    "SurfaceLockRepository",
    "TaskRepository",
    "ZoneRepository",
]
