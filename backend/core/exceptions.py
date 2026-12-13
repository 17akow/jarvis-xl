"""Exceptions raised by the Service Registry (Dependency Injection container).

All exceptions here represent defects in how the application is *composed*
— duplicate registrations, missing dependencies, circular dependencies —
detected at registration or resolution time. Per ERROR_HANDLING.md §5-6
these are Configuration/Internal-category errors and should fail fast
during application bootstrap rather than be caught and retried; a
mis-wired dependency graph is a programming error, not a transient
runtime condition.
"""

from __future__ import annotations


class ServiceRegistryError(Exception):
    """Base class for all Service Registry errors."""


class DuplicateRegistrationError(ServiceRegistryError):
    """Raised when a service interface is registered more than once.

    Per CODING_STANDARDS.md ("explicit over implicit"), silently
    overwriting an existing registration would hide wiring mistakes, so
    this fails fast instead of allowing last-write-wins behavior.
    """

    def __init__(self, interface: type) -> None:
        self.interface = interface
        super().__init__(
            f"Service interface '{interface.__name__}' is already registered. "
            "Each interface may be registered exactly once per ServiceRegistry."
        )


class ServiceNotRegisteredError(ServiceRegistryError):
    """Raised when resolving an interface that has no registration."""

    def __init__(self, interface: type, *, requested_by: type | None = None) -> None:
        self.interface = interface
        self.requested_by = requested_by
        context = f" (required by '{requested_by.__name__}')" if requested_by else ""
        super().__init__(
            f"No registration found for service interface '{interface.__name__}'{context}."
        )


class CircularDependencyError(ServiceRegistryError):
    """Raised when resolving a service would require resolving itself,
    directly or transitively, as one of its own dependencies.
    """

    def __init__(self, chain: list[type]) -> None:
        self.chain = chain
        path = " -> ".join(t.__name__ for t in chain)
        super().__init__(f"Circular dependency detected: {path}")


class ServiceConstructionError(ServiceRegistryError):
    """Raised when a registered implementation cannot be constructed —
    e.g. a constructor parameter has no type annotation and no default,
    or type hints could not be resolved.
    """

    def __init__(self, implementation: type, reason: str) -> None:
        self.implementation = implementation
        super().__init__(f"Failed to construct '{implementation.__name__}': {reason}")


class InvalidImplementationError(ServiceRegistryError):
    """Raised when a registered implementation does not actually satisfy
    the interface it is being registered against — enforces dependency
    inversion (PROJECT_RULES.md, ARCHITECTURE.md §30: "AI plans,
    infrastructure executes" via clean interface boundaries) rather than
    trusting the caller silently.
    """

    def __init__(self, interface: type, implementation: type) -> None:
        self.interface = interface
        self.implementation = implementation
        super().__init__(
            f"'{implementation.__name__}' does not implement "
            f"'{interface.__name__}'; registered implementations must be "
            f"subclasses of (or instances of) the interface they are "
            f"registered against."
        )
