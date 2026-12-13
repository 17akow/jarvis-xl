"""Core interfaces/contracts and the Dependency Injection container.

See INTERFACES.md, SYSTEM_DESIGN.md §16-18.

Public API re-exported here so consumers depend on ``backend.core``
rather than reaching into submodules directly:

    from backend.core import ServiceRegistry, ServiceLifetime, IManager, IService

Only ``IManager`` and ``IService`` are implemented so far (Milestone 2).
Other documented interfaces (``ILogger``, ``IEventBus``, ``IConfiguration``,
etc.) are added in the milestones that implement the components behind
them, per this project's incremental, documentation-first process.
"""

from backend.core.container import ServiceLifetime, ServiceRegistry
from backend.core.exceptions import (
    CircularDependencyError,
    DuplicateRegistrationError,
    InvalidImplementationError,
    ServiceConstructionError,
    ServiceNotRegisteredError,
    ServiceRegistryError,
)
from backend.core.interfaces import IManager, IService

__all__ = [
    "CircularDependencyError",
    "DuplicateRegistrationError",
    "IManager",
    "InvalidImplementationError",
    "IService",
    "ServiceConstructionError",
    "ServiceLifetime",
    "ServiceNotRegisteredError",
    "ServiceRegistry",
    "ServiceRegistryError",
]
