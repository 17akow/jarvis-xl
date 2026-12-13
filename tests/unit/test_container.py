"""Unit tests for the Service Registry (Dependency Injection container).

Covers: registration, resolution, singleton lifetime, transient lifetime,
duplicate registration, missing dependency, circular dependency detection,
startup lifecycle, shutdown lifecycle, and the service-locator guard.

Test doubles below are intentionally minimal interfaces/implementations —
this module is the one place in the codebase where depending on concrete
test classes rather than the "real" documented interfaces is appropriate,
since it is testing the container mechanism itself, not business logic.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Any

import pytest

from backend.core.container import ServiceLifetime, ServiceRegistry
from backend.core.exceptions import (
    CircularDependencyError,
    DuplicateRegistrationError,
    InvalidImplementationError,
    ServiceConstructionError,
    ServiceNotRegisteredError,
    ServiceRegistryError,
)
from backend.core.interfaces import IManager

# ---------------------------------------------------------------------------
# Shared test fixtures: interfaces + implementations
# ---------------------------------------------------------------------------


class IGreeter(ABC):
    @abstractmethod
    def greet(self) -> str: ...


class Greeter(IGreeter):
    def greet(self) -> str:
        return "hello"


class INotImplementedByGreeter(ABC):
    @abstractmethod
    def unrelated(self) -> None: ...


class IRepository(ABC):
    @abstractmethod
    def get(self) -> str: ...


class Repository(IRepository):
    def get(self) -> str:
        return "data"


class IUseCase(ABC):
    @abstractmethod
    def run(self) -> str: ...


class UseCase(IUseCase):
    """Depends on IRepository via constructor injection."""

    def __init__(self, repository: IRepository) -> None:
        self.repository = repository

    def run(self) -> str:
        return f"used:{self.repository.get()}"


class IWithDefault(ABC):
    @abstractmethod
    def value(self) -> int: ...


class WithDefault(IWithDefault):
    """Has a constructor parameter with a default and no registration."""

    def __init__(self, multiplier: int = 2) -> None:
        self.multiplier = multiplier

    def value(self) -> int:
        return self.multiplier


class IUnannotated(ABC):
    @abstractmethod
    def noop(self) -> None: ...


class Unannotated(IUnannotated):
    """Constructor parameter with no annotation and no default -> error."""

    def __init__(self, mystery) -> None:  # type: ignore[no-untyped-def]
        self.mystery = mystery

    def noop(self) -> None:
        return None


# --- circular dependency fixtures ---


class IA(ABC):
    @abstractmethod
    def a(self) -> str: ...


class IB(ABC):
    @abstractmethod
    def b(self) -> str: ...


class AImpl(IA):
    def __init__(self, b: IB) -> None:
        self.b_dep = b

    def a(self) -> str:
        return "a"


class BImpl(IB):
    def __init__(self, a: IA) -> None:
        self.a_dep = a

    def b(self) -> str:
        return "b"


# --- lifecycle fixtures ---


class RecordingManager(IManager):
    """IManager implementation that records lifecycle calls onto a shared
    list, so tests can assert both *that* and *in what order* lifecycle
    methods were invoked.
    """

    def __init__(self, name: str, log: list[str]) -> None:
        self.name = name
        self.log = log

    async def initialize(self) -> None:
        self.log.append(f"init:{self.name}")

    async def shutdown(self) -> None:
        self.log.append(f"shutdown:{self.name}")

    async def health(self) -> dict[str, Any]:
        return {"status": "healthy"}

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        return {"name": self.name}


class IManagerA(IManager):
    pass


class IManagerB(IManager):
    pass


class ManagerA(IManagerA, RecordingManager):
    def __init__(self, log: list[str]) -> None:
        super().__init__("A", log)


class ManagerB(IManagerB, RecordingManager):
    """Depends on IManagerA — must be initialized after A, shut down
    before A.
    """

    def __init__(self, a: IManagerA, log: list[str]) -> None:
        super().__init__("B", log)
        self.a = a


class SlowRecordingManager(RecordingManager):
    """Like RecordingManager, but shutdown() has an await point before
    it logs — giving a concurrent second stop_all() call a chance to
    interleave if the concurrency guard weren't in place.
    """

    async def shutdown(self) -> None:
        await asyncio.sleep(0)
        await super().shutdown()


class SlowManagerA(IManagerA, SlowRecordingManager):
    def __init__(self, log: list[str]) -> None:
        super().__init__("A", log)


class FailingShutdownManager(RecordingManager):
    """Logs the shutdown attempt, then always raises — used to verify
    stop_all() continues shutting down remaining managers rather than
    aborting on the first failure.
    """

    async def shutdown(self) -> None:
        self.log.append(f"shutdown-attempt:{self.name}")
        raise RuntimeError(f"{self.name} failed to shut down")


class IManagerC(IManager):
    pass


class ManagerC(IManagerC, FailingShutdownManager):
    def __init__(self, log: list[str]) -> None:
        super().__init__("C", log)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_register_class_succeeds(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter)
        assert registry.is_registered(IGreeter) is True

    def test_register_instance_succeeds(self) -> None:
        registry = ServiceRegistry()
        registry.register_instance(IGreeter, Greeter())
        assert registry.is_registered(IGreeter) is True

    def test_register_factory_succeeds(self) -> None:
        registry = ServiceRegistry()
        registry.register_factory(IGreeter, lambda _r: Greeter())
        assert registry.is_registered(IGreeter) is True

    def test_is_registered_false_when_absent(self) -> None:
        registry = ServiceRegistry()
        assert registry.is_registered(IGreeter) is False

    def test_register_rejects_non_implementing_class(self) -> None:
        registry = ServiceRegistry()
        with pytest.raises(InvalidImplementationError):
            registry.register(INotImplementedByGreeter, Greeter)  # type: ignore[arg-type]

    def test_register_instance_rejects_non_implementing_instance(self) -> None:
        registry = ServiceRegistry()
        with pytest.raises(InvalidImplementationError):
            registry.register_instance(INotImplementedByGreeter, Greeter())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


class TestResolution:
    def test_resolve_returns_correct_type(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter)
        result = registry.resolve(IGreeter)
        assert isinstance(result, Greeter)
        assert result.greet() == "hello"

    def test_resolve_performs_constructor_injection(self) -> None:
        registry = ServiceRegistry()
        registry.register(IRepository, Repository)
        registry.register(IUseCase, UseCase)

        use_case = registry.resolve(IUseCase)

        assert isinstance(use_case, UseCase)
        assert use_case.run() == "used:data"

    def test_resolve_uses_default_for_unregistered_defaulted_param(self) -> None:
        registry = ServiceRegistry()
        registry.register(IWithDefault, WithDefault)

        instance = registry.resolve(IWithDefault)

        assert instance.value() == 2

    def test_resolve_instance_registration_returns_same_object(self) -> None:
        registry = ServiceRegistry()
        greeter = Greeter()
        registry.register_instance(IGreeter, greeter)

        assert registry.resolve(IGreeter) is greeter

    def test_resolve_factory_registration_invokes_factory(self) -> None:
        registry = ServiceRegistry()
        calls: list[int] = []

        def factory(_r: ServiceRegistry) -> Greeter:
            calls.append(1)
            return Greeter()

        registry.register_factory(IGreeter, factory)
        registry.resolve(IGreeter)

        assert calls == [1]

    def test_unannotated_required_param_raises_construction_error(self) -> None:
        registry = ServiceRegistry()
        registry.register(IUnannotated, Unannotated)

        with pytest.raises(ServiceConstructionError):
            registry.resolve(IUnannotated)


# ---------------------------------------------------------------------------
# Singleton lifetime
# ---------------------------------------------------------------------------


class TestSingletonLifetime:
    def test_singleton_returns_same_instance(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter, lifetime=ServiceLifetime.SINGLETON)

        first = registry.resolve(IGreeter)
        second = registry.resolve(IGreeter)

        assert first is second

    def test_singleton_is_default_lifetime(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter)

        assert registry.resolve(IGreeter) is registry.resolve(IGreeter)

    def test_singleton_dependency_shared_across_resolutions(self) -> None:
        registry = ServiceRegistry()
        registry.register(IRepository, Repository, lifetime=ServiceLifetime.SINGLETON)
        registry.register(IUseCase, UseCase, lifetime=ServiceLifetime.TRANSIENT)

        use_case_1 = registry.resolve(IUseCase)
        use_case_2 = registry.resolve(IUseCase)

        assert use_case_1 is not use_case_2
        assert use_case_1.repository is use_case_2.repository


# ---------------------------------------------------------------------------
# Transient lifetime
# ---------------------------------------------------------------------------


class TestTransientLifetime:
    def test_transient_returns_new_instance_each_time(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter, lifetime=ServiceLifetime.TRANSIENT)

        first = registry.resolve(IGreeter)
        second = registry.resolve(IGreeter)

        assert first is not second
        assert isinstance(first, Greeter)
        assert isinstance(second, Greeter)


# ---------------------------------------------------------------------------
# Duplicate registration
# ---------------------------------------------------------------------------


class TestDuplicateRegistration:
    def test_duplicate_class_registration_raises(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter)

        with pytest.raises(DuplicateRegistrationError):
            registry.register(IGreeter, Greeter)

    def test_duplicate_across_registration_methods_raises(self) -> None:
        registry = ServiceRegistry()
        registry.register(IGreeter, Greeter)

        with pytest.raises(DuplicateRegistrationError):
            registry.register_instance(IGreeter, Greeter())

        with pytest.raises(DuplicateRegistrationError):
            registry.register_factory(IGreeter, lambda _r: Greeter())


# ---------------------------------------------------------------------------
# Missing dependency
# ---------------------------------------------------------------------------


class TestMissingDependency:
    def test_resolving_unregistered_interface_raises(self) -> None:
        registry = ServiceRegistry()

        with pytest.raises(ServiceNotRegisteredError):
            registry.resolve(IGreeter)

    def test_missing_transitive_dependency_raises_with_context(self) -> None:
        registry = ServiceRegistry()
        registry.register(IUseCase, UseCase)  # IRepository never registered

        with pytest.raises(ServiceNotRegisteredError) as exc_info:
            registry.resolve(IUseCase)

        assert exc_info.value.interface is IRepository
        assert exc_info.value.requested_by is IUseCase


# ---------------------------------------------------------------------------
# Circular dependency detection
# ---------------------------------------------------------------------------


class TestCircularDependencyDetection:
    def test_direct_cycle_is_detected(self) -> None:
        registry = ServiceRegistry()
        registry.register(IA, AImpl)
        registry.register(IB, BImpl)

        with pytest.raises(CircularDependencyError) as exc_info:
            registry.resolve(IA)

        assert IA in exc_info.value.chain
        assert IB in exc_info.value.chain

    def test_registry_remains_usable_after_circular_error(self) -> None:
        """A failed resolution must not leave the internal resolution
        stack corrupted for subsequent, unrelated resolutions.
        """
        registry = ServiceRegistry()
        registry.register(IA, AImpl)
        registry.register(IB, BImpl)
        registry.register(IGreeter, Greeter)

        with pytest.raises(CircularDependencyError):
            registry.resolve(IA)

        # Registry should still work normally afterwards.
        assert registry.resolve(IGreeter).greet() == "hello"


# ---------------------------------------------------------------------------
# Startup lifecycle
# ---------------------------------------------------------------------------


class TestStartupLifecycle:
    @pytest.mark.asyncio
    async def test_start_all_initializes_registered_managers(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))

        await registry.start_all()

        assert log == ["init:A"]

    @pytest.mark.asyncio
    async def test_start_all_initializes_dependencies_before_dependents(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))
        registry.register_factory(IManagerB, lambda r: ManagerB(r.resolve(IManagerA), log))

        await registry.start_all()

        assert log == ["init:A", "init:B"]

    @pytest.mark.asyncio
    async def test_start_all_ignores_non_singleton_registrations(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(
            IManagerA, lambda _r: ManagerA(log), lifetime=ServiceLifetime.TRANSIENT
        )

        await registry.start_all()

        # Transient managers are never auto-constructed/initialized by
        # start_all(); only singletons participate in the managed
        # lifecycle (SYSTEM_DESIGN.md §18 "Singleton management").
        assert log == []


# ---------------------------------------------------------------------------
# Shutdown lifecycle
# ---------------------------------------------------------------------------


class TestShutdownLifecycle:
    @pytest.mark.asyncio
    async def test_stop_all_shuts_down_in_reverse_order(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))
        registry.register_factory(IManagerB, lambda r: ManagerB(r.resolve(IManagerA), log))

        await registry.start_all()
        log.clear()
        await registry.stop_all()

        assert log == ["shutdown:B", "shutdown:A"]

    @pytest.mark.asyncio
    async def test_stop_all_without_start_all_is_a_noop(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))

        # No start_all() call -> nothing was constructed -> nothing to stop.
        await registry.stop_all()

        assert log == []


# ---------------------------------------------------------------------------
# Service locator guard
# ---------------------------------------------------------------------------


class TestServiceLocatorGuard:
    def test_registering_service_registry_itself_is_rejected(self) -> None:
        registry = ServiceRegistry()

        with pytest.raises(ServiceRegistryError):
            registry.register(ServiceRegistry, ServiceRegistry)  # type: ignore[type-abstract]

    def test_registering_service_registry_as_instance_is_rejected(self) -> None:
        registry = ServiceRegistry()

        with pytest.raises(ServiceRegistryError):
            registry.register_instance(ServiceRegistry, ServiceRegistry())

    def test_registering_service_registry_as_factory_is_rejected(self) -> None:
        registry = ServiceRegistry()

        with pytest.raises(ServiceRegistryError):
            registry.register_factory(ServiceRegistry, lambda _r: ServiceRegistry())


# ---------------------------------------------------------------------------
# register_instance() lifecycle participation (Issue A)
# ---------------------------------------------------------------------------


class TestRegisterInstanceLifecycle:
    @pytest.mark.asyncio
    async def test_register_instance_is_initialized_by_start_all(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_instance(IManagerA, ManagerA(log))

        await registry.start_all()

        assert log == ["init:A"]

    @pytest.mark.asyncio
    async def test_register_instance_is_shut_down_by_stop_all(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_instance(IManagerA, ManagerA(log))

        await registry.start_all()
        log.clear()
        await registry.stop_all()

        assert log == ["shutdown:A"]

    @pytest.mark.asyncio
    async def test_register_instance_is_shut_down_even_without_start_all(self) -> None:
        """An instance registration has no construction step of its own
        — the object already exists at registration time — so it is
        already 'constructed' and stop_all() shuts it down even if
        start_all() (and therefore initialize()) was never called.
        """
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_instance(IManagerA, ManagerA(log))

        await registry.stop_all()

        assert log == ["shutdown:A"]


# ---------------------------------------------------------------------------
# Async factory guard (Issue B)
# ---------------------------------------------------------------------------


class TestAsyncFactoryGuard:
    def test_register_factory_rejects_async_def_factory(self) -> None:
        registry = ServiceRegistry()

        async def async_factory(_r: ServiceRegistry) -> Greeter:
            return Greeter()

        with pytest.raises(ServiceConstructionError):
            registry.register_factory(IGreeter, async_factory)

    def test_resolve_rejects_factory_returning_unawaited_coroutine(self) -> None:
        """A sync-looking factory that internally calls an async function
        without awaiting it isn't caught by the registration-time
        `iscoroutinefunction` guard (the factory itself is a plain `def`)
        — this is the defense-in-depth check inside `_construct()`.
        """
        registry = ServiceRegistry()

        async def _build_greeter() -> Greeter:
            return Greeter()

        def sneaky_factory(_r: ServiceRegistry) -> Greeter:
            return _build_greeter()  # type: ignore[return-value]

        registry.register_factory(IGreeter, sneaky_factory)

        with pytest.raises(ServiceConstructionError):
            registry.resolve(IGreeter)


# ---------------------------------------------------------------------------
# start_all() idempotency (Issue C)
# ---------------------------------------------------------------------------


class TestStartAllIdempotency:
    @pytest.mark.asyncio
    async def test_start_all_called_twice_raises(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))

        await registry.start_all()

        with pytest.raises(ServiceRegistryError):
            await registry.start_all()

        # No double-initialization occurred.
        assert log == ["init:A"]


# ---------------------------------------------------------------------------
# stop_all() concurrency safety and best-effort aggregation (Issue D)
# ---------------------------------------------------------------------------


class TestStopAllConcurrency:
    @pytest.mark.asyncio
    async def test_concurrent_stop_all_calls_shut_down_each_manager_once(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: SlowManagerA(log))

        await registry.start_all()
        log.clear()

        await asyncio.gather(registry.stop_all(), registry.stop_all())

        assert log == ["shutdown:A"]

    @pytest.mark.asyncio
    async def test_stop_all_is_idempotent_after_completion(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))

        await registry.start_all()
        log.clear()
        await registry.stop_all()
        await registry.stop_all()

        assert log == ["shutdown:A"]

    @pytest.mark.asyncio
    async def test_stop_all_continues_after_shutdown_raises_and_aggregates(self) -> None:
        registry = ServiceRegistry()
        log: list[str] = []
        # Registered/constructed order: A, then C -> shutdown (reverse)
        # order: C first (raises), then A -- A must still be attempted.
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))
        registry.register_factory(IManagerC, lambda _r: ManagerC(log))

        await registry.start_all()
        log.clear()

        with pytest.raises(ExceptionGroup) as exc_info:
            await registry.stop_all()

        assert log == ["shutdown-attempt:C", "shutdown:A"]
        assert len(exc_info.value.exceptions) == 1
        assert isinstance(exc_info.value.exceptions[0], RuntimeError)


# ---------------------------------------------------------------------------
# Construction order independent of registration order (Issue E)
# ---------------------------------------------------------------------------


class TestConstructionOrderIndependentOfRegistrationOrder:
    @pytest.mark.asyncio
    async def test_dependency_constructed_before_dependent_registered_first(self) -> None:
        """Register the dependent (B) before its dependency (A) and
        confirm start_all() still constructs/initializes A before B —
        recursive resolution during auto-wiring handles this regardless
        of registration order (see resolve()/_auto_wire()).
        """
        registry = ServiceRegistry()
        log: list[str] = []
        registry.register_factory(IManagerB, lambda r: ManagerB(r.resolve(IManagerA), log))
        registry.register_factory(IManagerA, lambda _r: ManagerA(log))

        await registry.start_all()

        assert log == ["init:A", "init:B"]
