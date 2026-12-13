"""Service Registry — the application's Dependency Injection container.

**Architectural decision — one class, not two:** SYSTEM_DESIGN.md
documents "Dependency Injection" (§16) and "Service Registry" (§18) as
separate sections, but describes them as the same runtime mechanism: §16
says dependencies are "provided through a centralized container," and
§18's own worked example (``Planner -> Service Registry -> Memory Manager
-> Database Manager -> PostgreSQL``) *is* dependency resolution through
that container. There is no indication in the documentation of two
distinct components with a boundary between them. Implementing them as
one ``ServiceRegistry`` class avoids an artificial split with no
documented interface between the halves; this decision is recorded here
per this project's documentation-first process rather than assumed
silently.

Responsibilities (SYSTEM_DESIGN.md §18):
    - Register services
    - Resolve dependencies
    - Lazy initialization
    - Service discovery
    - Singleton management

Design rules enforced by this module:
    - **No service locator usage outside bootstrap.** ``ServiceRegistry``
      can never be registered as a resolvable dependency (see
      ``_guard_against_self_registration``), so no component can request
      the registry itself via constructor injection and use it to pull
      dependencies at will. The only legitimate holder of a
      ``ServiceRegistry`` instance is the application's composition root
      (the future bootstrap entry point built in a later milestone).
    - **No global mutable state.** This module defines no module-level
      instance. A ``ServiceRegistry`` is a plain object the composition
      root instantiates explicitly, exactly once, at process startup.
    - **Constructor injection only.** Registered classes are auto-wired
      by inspecting their ``__init__`` type hints; there is no
      attribute/setter injection.
    - **Interface-based resolution.** Registration keys are interface
      types (typically ``ABC`` subclasses such as ``IManager``); the
      concrete implementation is never exposed as the resolution key.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar, cast, get_type_hints

from backend.core.exceptions import (
    CircularDependencyError,
    DuplicateRegistrationError,
    InvalidImplementationError,
    ServiceConstructionError,
    ServiceNotRegisteredError,
    ServiceRegistryError,
)
from backend.core.interfaces import IManager

T = TypeVar("T")


class ServiceLifetime(Enum):
    """How long a resolved instance lives.

    SINGLETON: constructed at most once; the same instance is returned on
        every subsequent resolution (SYSTEM_DESIGN.md §18 "Singleton
        management").
    TRANSIENT: constructed fresh on every resolution.
    """

    SINGLETON = "singleton"
    TRANSIENT = "transient"


class _RegistrationKind(Enum):
    """Internal — how a registration knows to construct its instance."""

    CLASS = "class"
    FACTORY = "factory"
    INSTANCE = "instance"


@dataclass
class _Registration:
    """Internal bookkeeping for a single registered interface."""

    interface: type
    kind: _RegistrationKind
    lifetime: ServiceLifetime
    implementation: type | None = None
    factory: Callable[[ServiceRegistry], Any] | None = None
    instance: Any | None = None


class ServiceRegistry:
    """Dependency Injection container / Service Registry.

    Not thread-safe by design: intended for use as the single
    composition-root object during synchronous application bootstrap and
    async startup/shutdown, not for concurrent mutation from request
    handlers. See module docstring for the "no service locator" and
    "no global state" rules this class enforces.

    **Why this is safe under asyncio despite not using locks:**
    ``resolve()`` (and everything it calls: ``_construct``, ``_auto_wire``)
    contains no ``await`` point. Under asyncio's single-threaded
    cooperative scheduling, a coroutine only yields control at an
    ``await``, so once ``resolve()`` is entered it runs to completion
    atomically — no other coroutine can observe or mutate
    ``_registrations`` / ``_singleton_construction_order`` mid-resolution,
    and no singleton-construction race is possible. This is *not* safety
    under true OS-thread concurrency (e.g. calling ``resolve()`` from
    FastAPI's sync-def thread-pool executor after startup) — that usage
    is out of scope by design, since the "no service locator outside
    bootstrap" rule (see module docstring) already forbids holding a
    reference to the registry and calling ``resolve()`` repeatedly after
    the composition root has finished wiring the application. No locking
    primitives are used anywhere in this class (see ``stop_all()`` for
    the one exception — an ``asyncio.Event``, which is a coordination
    signal, not a mutual-exclusion lock), so no deadlock (mutual wait) is
    possible; a circular *dependency* graph is instead detected via
    ``_resolution_stack`` and raised as ``CircularDependencyError``
    (see ``resolve()``) rather than recursing forever.
    """

    def __init__(self) -> None:
        self._registrations: dict[type, _Registration] = {}
        self._registration_order: list[type] = []
        self._resolution_stack: list[type] = []
        self._singleton_construction_order: list[type] = []
        self._started = False
        self._stopped = False
        self._stop_event: asyncio.Event | None = None

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(
        self,
        interface: type[T],
        implementation: type[T],
        lifetime: ServiceLifetime = ServiceLifetime.SINGLETON,
    ) -> None:
        """Register a concrete class against an interface.

        ``implementation`` is auto-wired via constructor injection: each
        type-hinted, non-defaulted ``__init__`` parameter is resolved
        recursively from this registry.
        """
        self._guard_against_self_registration(interface)
        self._guard_against_duplicate(interface)
        if not issubclass(implementation, interface):
            raise InvalidImplementationError(interface, implementation)

        self._add_registration(
            _Registration(
                interface=interface,
                kind=_RegistrationKind.CLASS,
                lifetime=lifetime,
                implementation=implementation,
            )
        )

    def register_factory(
        self,
        interface: type[T],
        factory: Callable[[ServiceRegistry], T],
        lifetime: ServiceLifetime = ServiceLifetime.SINGLETON,
    ) -> None:
        """Register a factory function for cases auto-wiring cannot
        handle (e.g. constructing a value from primitive configuration
        rather than from other registered interfaces).

        The factory receives this registry so it may resolve its own
        sub-dependencies; this is composition-root wiring, not the
        service-locator pattern, because the factory itself is only ever
        invoked by the registry during resolution.

        ``factory`` must be synchronous. Construction (``resolve()``) is
        never awaited, so an ``async def`` factory would hand back an
        un-awaited coroutine instead of a real instance, which would then
        silently fail to participate in lifecycle management. Async work
        belongs in ``IManager.initialize()`` instead (INTERFACES.md §15;
        that method exists precisely for post-construction async setup).
        """
        self._guard_against_self_registration(interface)
        self._guard_against_duplicate(interface)
        if inspect.iscoroutinefunction(factory):
            raise ServiceConstructionError(
                interface,
                "factory must be synchronous (it is an `async def`). "
                "Construction is never awaited, so this would silently "
                "produce an un-awaited coroutine instead of a real "
                "instance. Move async work into IManager.initialize() "
                "instead (INTERFACES.md §15).",
            )

        self._add_registration(
            _Registration(
                interface=interface,
                kind=_RegistrationKind.FACTORY,
                lifetime=lifetime,
                factory=factory,
            )
        )

    def register_instance(self, interface: type[T], instance: T) -> None:
        """Register an already-constructed instance as the singleton for
        ``interface`` (e.g. a trivial value object, or a test double).

        The instance is appended to the singleton construction order
        immediately, here at registration time — not lazily on first
        ``resolve()`` as with ``register``/``register_factory`` — because
        an instance registration has no construction step of its own: the
        object already exists. Without this, an ``IManager`` registered
        via ``register_instance()`` would be silently excluded from
        ``start_all()``/``stop_all()`` (``initialize()``/``shutdown()``
        would never be called on it), with nothing about this method's
        signature suggesting that gap.
        """
        self._guard_against_self_registration(interface)
        self._guard_against_duplicate(interface)
        if not isinstance(instance, interface):
            raise InvalidImplementationError(interface, type(instance))

        self._add_registration(
            _Registration(
                interface=interface,
                kind=_RegistrationKind.INSTANCE,
                lifetime=ServiceLifetime.SINGLETON,
                instance=instance,
            )
        )
        self._singleton_construction_order.append(interface)

    def is_registered(self, interface: type) -> bool:
        """Return whether ``interface`` has a registration."""
        return interface in self._registrations

    def _add_registration(self, registration: _Registration) -> None:
        self._registrations[registration.interface] = registration
        self._registration_order.append(registration.interface)

    def _guard_against_duplicate(self, interface: type) -> None:
        if interface in self._registrations:
            raise DuplicateRegistrationError(interface)

    def _guard_against_self_registration(self, interface: type) -> None:
        if interface is ServiceRegistry:
            raise ServiceRegistryError(
                "ServiceRegistry itself must never be registered as a "
                "resolvable dependency. Injecting the registry into a "
                "component would let it act as a Service Locator, which "
                "is forbidden outside the application bootstrap "
                "(composition root). Depend on interfaces instead."
            )

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------

    def resolve(self, interface: type[T]) -> T:
        """Resolve an instance for ``interface``.

        This is the container's core operation. It is called by the
        composition root to obtain top-level services, and recursively
        by the container itself while auto-wiring constructor
        dependencies — never by business-logic components holding a
        reference to the registry (see module docstring).
        """
        if interface in self._resolution_stack:
            raise CircularDependencyError([*self._resolution_stack, interface])

        registration = self._registrations.get(interface)
        if registration is None:
            requested_by = self._resolution_stack[-1] if self._resolution_stack else None
            raise ServiceNotRegisteredError(interface, requested_by=requested_by)

        if registration.kind is _RegistrationKind.INSTANCE:
            return cast(T, registration.instance)

        if registration.lifetime is ServiceLifetime.SINGLETON and registration.instance is not None:
            return cast(T, registration.instance)

        self._resolution_stack.append(interface)
        try:
            instance = self._construct(registration)
        finally:
            self._resolution_stack.pop()

        if registration.lifetime is ServiceLifetime.SINGLETON:
            registration.instance = instance
            self._singleton_construction_order.append(interface)

        return cast(T, instance)

    def _construct(self, registration: _Registration) -> Any:
        if registration.kind is _RegistrationKind.FACTORY:
            assert registration.factory is not None
            result = registration.factory(self)
            if inspect.iscoroutine(result):
                # Defense in depth: catches a sync-looking factory that
                # still returns an un-awaited coroutine (e.g. by calling
                # an async function internally without awaiting it) —
                # register_factory()'s iscoroutinefunction() guard only
                # catches `async def` factories themselves, not this.
                result.close()  # avoid a "coroutine was never awaited" warning
                raise ServiceConstructionError(
                    registration.interface,
                    "factory returned a coroutine instead of a real "
                    "instance. Construction must stay synchronous; move "
                    "async work into IManager.initialize() instead "
                    "(INTERFACES.md §15).",
                )
            return result

        assert registration.implementation is not None
        return self._auto_wire(registration.implementation)

    def _auto_wire(self, implementation: type) -> Any:
        """Construct ``implementation`` via constructor injection.

        Every type-hinted ``__init__`` parameter without a default value
        is resolved from this registry; parameters with defaults fall
        back to that default if their type is not registered.
        """
        # `getattr` rather than `implementation.__init__` — mypy strict
        # flags direct static access to `__init__` on a `type` object as
        # unsound (the concrete subclass's __init__ signature isn't
        # statically known), which is exactly why we need to introspect
        # it dynamically here in the first place.
        init_method = getattr(implementation, "__init__")  # noqa: B009

        try:
            hints = get_type_hints(init_method)
        except Exception as exc:  # noqa: BLE001 - surfaced as a typed error below
            raise ServiceConstructionError(
                implementation, f"could not resolve constructor type hints: {exc}"
            ) from exc

        signature = inspect.signature(init_method)
        kwargs: dict[str, Any] = {}

        for name, param in signature.parameters.items():
            if name == "self":
                continue
            if param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue

            param_type = hints.get(name)
            has_default = param.default is not inspect.Parameter.empty

            if param_type is None:
                if has_default:
                    continue
                raise ServiceConstructionError(
                    implementation,
                    f"constructor parameter '{name}' has no type annotation "
                    "and no default value",
                )

            try:
                kwargs[name] = self.resolve(param_type)
            except ServiceNotRegisteredError:
                if has_default:
                    continue
                raise

        return implementation(**kwargs)

    # ------------------------------------------------------------------
    # Lifecycle (SYSTEM_DESIGN.md §4-5, INTERFACES.md §15 IManager)
    # ------------------------------------------------------------------

    async def start_all(self) -> None:
        """Construct every registered singleton and call ``initialize()``
        on each resulting instance that implements ``IManager``.

        Construction order follows the dependency graph (a dependency is
        always constructed before its dependent, since resolving the
        dependent recursively resolves the dependency first, regardless
        of registration order — see ``TestStartupLifecycle`` for a test
        of this out-of-registration-order case).
        ``initialize()`` is then called in that same construction order,
        so a Manager's dependencies are always already initialized
        before the Manager itself is initialized.

        Idempotency: calling this more than once raises
        ``ServiceRegistryError`` rather than silently re-initializing
        every manager. This is a deliberate fail-fast design, asymmetric
        with ``stop_all()`` — see that method's docstring for why.
        The check-and-set below is the literal first two statements,
        with no ``await`` between them, so it is safe even if two
        coroutines both call ``start_all()``: asyncio's cooperative
        scheduling only switches coroutines at an ``await``, so no
        interleaving can occur between the check and the set.
        """
        if self._started:
            raise ServiceRegistryError(
                "start_all() has already been called on this registry. "
                "Startup is a one-shot, non-retryable process "
                "(SYSTEM_DESIGN.md §4: startup stops immediately if any "
                "critical service fails) — calling it again would "
                "silently double-initialize every manager."
            )
        self._started = True

        for interface in list(self._registration_order):
            registration = self._registrations[interface]
            if registration.lifetime is ServiceLifetime.SINGLETON:
                self.resolve(interface)

        for interface in self._singleton_construction_order:
            instance = self._registrations[interface].instance
            if isinstance(instance, IManager):
                await instance.initialize()

    async def stop_all(self) -> None:
        """Call ``shutdown()`` on every constructed ``IManager`` singleton,
        in the reverse of its construction/initialization order.

        Reverse order matches SYSTEM_DESIGN.md §5 (graceful shutdown):
        a Manager may depend on another Manager during its own shutdown
        (e.g. flushing pending writes through a Database Manager), so
        dependents must be shut down before the dependencies they rely
        on.

        Unlike ``start_all()``, this method is idempotent and safely
        re-entrant under real async concurrency, using an
        ``asyncio.Event``:
          - already stopped -> return immediately (no-op).
          - a shutdown is already in progress -> await that same event
            instead of starting a second, overlapping shutdown pass
            (there *is* an ``await`` inside the loop below, so — unlike
            ``start_all()`` — two concurrent callers could otherwise
            interleave and both call ``shutdown()`` on the same manager).
          - otherwise, perform the one real shutdown pass.

        This asymmetry with ``start_all()`` (fail-fast vs.
        idempotent/best-effort) is intentional: SYSTEM_DESIGN.md §5
        documents graceful shutdown as something that may legitimately be
        triggered from multiple paths at once (a signal handler, a
        lifespan/context-manager exit, an error-recovery path), so
        shutdown must tolerate concurrent callers, whereas §4 frames
        startup as a single linear sequence that "stops immediately if
        any critical service fails" — a one-shot process with no
        legitimate reason to be re-entered.

        Within the one real shutdown pass, every manager is attempted
        even if an earlier one's ``shutdown()`` raised: aborting the loop
        on the first failure would leave every manager "before" it in
        shutdown order — i.e. managers deeper in the dependency graph,
        which the failed manager may itself depend on — never shut down,
        which is a resource-leak risk during exactly the failure scenario
        where cleanup matters most. Collected exceptions are re-raised
        together as a single ``ExceptionGroup`` once the pass completes.
        """
        if self._stopped:
            return
        if self._stop_event is not None:
            await self._stop_event.wait()
            return

        self._stop_event = asyncio.Event()
        errors: list[Exception] = []
        for interface in reversed(self._singleton_construction_order):
            instance = self._registrations[interface].instance
            if isinstance(instance, IManager):
                try:
                    await instance.shutdown()
                except Exception as exc:  # noqa: BLE001 - aggregated below
                    errors.append(exc)

        self._stopped = True
        self._stop_event.set()

        if errors:
            raise ExceptionGroup("errors during service shutdown", errors)
