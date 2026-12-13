"""Shared harness for Cowork Zone tests — a real stack, not mocks.

A real Database Manager over a temp file, the real repositories, the real
board, the real surface locks, the real event bus. Nothing about the
decision path is faked, because the properties under test are all
concurrency and persistence properties: dedupe collapsing, a lease
expiring, two claimants racing. A fake repository would let every one of
those pass while the real thing was broken.

The one thing controlled rather than mocked is *time*, and only by making
it short: leases are configured in single-digit seconds so an expiry test
finishes quickly instead of waiting two minutes for the production
default.

An ``EventRecorder`` captures everything published, so a test can assert
on the event stream rather than only on the resulting rows — several of
the §18 exit criteria are about what an observer sees, not just what the
database ends up holding.

Excluded from mypy --strict like the rest of tests/fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from config.cowork import (
    DEFAULT_CONFIG,
    AutonomyConfig,
    GuardrailsConfig,
    ZoneConfig,
    ZoneWatermarks,
)
from tests.fixtures.fake_provider import FakeProvider

from backend.agents.telegram_agent import TelegramAgent
from backend.core.interfaces import ChannelName, Event
from backend.events.bus import InProcessEventBus
from backend.events.types import ZONE_STREAM_PATTERNS
from backend.managers.channels.adapters.fake_channel_adapter import FakeChannelAdapter
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.channels.rate_limit import TokenBucket
from backend.managers.channels.repositories import MessageRepository, ThreadRepository
from backend.managers.cowork.cowork_manager import CoworkManager
from backend.managers.cowork.repositories import (
    SurfaceLockRepository,
    TaskRepository,
    ZoneRepository,
)
from backend.managers.cowork.repositories.approvals import ApprovalRepository
from backend.managers.cowork.repositories.audit import AuditRepository
from backend.managers.cowork.repositories.guardrail_events import GuardrailEventRepository
from backend.managers.cowork.repositories.peer_tiers import PeerTierRepository
from backend.managers.cowork.surface_lock import SurfaceLockManager
from backend.managers.cowork.zone_board import ZoneBoard
from backend.managers.database import DatabaseManager
from backend.services.autonomy import AutonomyPolicyService, ShadowEvaluator
from backend.services.budget import BudgetGuard
from backend.services.channel_inbound import ChannelInboundService
from backend.services.control_commands import ControlCommandService
from backend.services.guardrails import (
    CommitmentGuard,
    DisclosureGuard,
    DuplicateGuard,
    GuardrailService,
    PIIGuard,
    PromptInjectionGuard,
    QuotaGuard,
    SecretLeakGuard,
    SentimentGuard,
    TopicDenylistGuard,
)

# Short enough that a lease-expiry test finishes in about a second, long
# enough that an unrelated slow assertion does not accidentally expire a
# lease and make an unrelated test flaky.
TEST_LEASE_SECONDS = 1


class EventRecorder:
    """Captures every zone event published during a test.

    Subscribes to ``ZONE_STREAM_PATTERNS`` — the same tuple the UI
    WebSocket uses — so a test asserting "this appeared on the stream"
    is asserting about the stream the panel actually receives, not a
    parallel one that could drift out of step with it.
    """

    def __init__(self) -> None:
        self.events: list[Event] = []

    async def __call__(self, event: Event) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.event_type for event in self.events]

    def of_type(self, event_type: str) -> list[Event]:
        return [event for event in self.events if event.event_type == event_type]

    def correlation_ids(self) -> set[str]:
        return {event.correlation_id for event in self.events}


@dataclass
class CoworkStack:
    db: DatabaseManager
    bus: InProcessEventBus
    recorder: EventRecorder
    manager: CoworkManager
    board: ZoneBoard
    locks: SurfaceLockManager
    tasks: TaskRepository
    zones: ZoneRepository
    db_path: Path = field(default=Path())

    async def close(self) -> None:
        await self.manager.shutdown()
        await self.db.shutdown()


def build_zone_config(
    *,
    name: str = "test-zone",
    lease_seconds: int = TEST_LEASE_SECONDS,
    members: tuple[str, ...] = ("EchoAgent",),
    watermarks: ZoneWatermarks | None = None,
    worker_concurrency: int = 2,
) -> ZoneConfig:
    return ZoneConfig(
        name=name,
        members=members,
        lease_seconds=lease_seconds,
        surface_lock_seconds=lease_seconds,
        worker_concurrency=worker_concurrency,
        poll_interval_seconds=0.05,
        watermarks=watermarks or ZoneWatermarks(),
    )


async def open_stack(
    tmp_path: Path, *, config: ZoneConfig | None = None, initialize: bool = True
) -> CoworkStack:
    """Open a full cowork stack over a temp database.

    ``initialize=False`` leaves the manager un-initialized, for tests
    that need to observe what happens before ``initialize()`` has run.
    """
    zone_config = config or build_zone_config()
    db_path = tmp_path / "cowork.db"
    db = DatabaseManager(db_path)
    await db.initialize()

    bus = InProcessEventBus()
    recorder = EventRecorder()
    for pattern in ZONE_STREAM_PATTERNS:
        bus.subscribe(pattern, recorder)

    tasks = TaskRepository(db)
    zones = ZoneRepository(db)
    board = ZoneBoard(tasks, bus, lease_seconds=zone_config.lease_seconds)
    locks = SurfaceLockManager(
        SurfaceLockRepository(db), ttl_seconds=zone_config.surface_lock_seconds
    )
    manager = CoworkManager(
        config=zone_config, zones=zones, board=board, locks=locks, events=bus
    )
    if initialize:
        await manager.initialize()

    return CoworkStack(
        db=db,
        bus=bus,
        recorder=recorder,
        manager=manager,
        board=board,
        locks=locks,
        tasks=tasks,
        zones=zones,
        db_path=db_path,
    )


async def reopen_stack(stack: CoworkStack, *, config: ZoneConfig | None = None) -> CoworkStack:
    """Simulate a process restart against the same database file.

    Closes the old stack and builds an entirely new one — new manager,
    new repositories, new bus — over the same file. Nothing is carried
    over in memory, which is what makes "the board survived a restart" a
    real claim rather than an assertion about a cached object.
    """
    zone_config = config or stack.manager.config
    await stack.close()

    db = DatabaseManager(stack.db_path)
    await db.initialize()
    bus = InProcessEventBus()
    recorder = EventRecorder()
    for pattern in ZONE_STREAM_PATTERNS:
        bus.subscribe(pattern, recorder)

    tasks = TaskRepository(db)
    zones = ZoneRepository(db)
    board = ZoneBoard(tasks, bus, lease_seconds=zone_config.lease_seconds)
    locks = SurfaceLockManager(
        SurfaceLockRepository(db), ttl_seconds=zone_config.surface_lock_seconds
    )
    manager = CoworkManager(
        config=zone_config, zones=zones, board=board, locks=locks, events=bus
    )
    await manager.initialize()

    return CoworkStack(
        db=db,
        bus=bus,
        recorder=recorder,
        manager=manager,
        board=board,
        locks=locks,
        tasks=tasks,
        zones=zones,
        db_path=stack.db_path,
    )


async def expire_lease_now(stack: CoworkStack, task_id: str) -> None:
    """Force a task's lease deadline into the past.

    Simulates a worker whose heartbeat stopped landing — a stalled
    process, a paused container, a lost connection — without waiting for
    a real timeout. Necessary because a *healthy* worker renews its lease
    every third of a period, so simply sleeping cannot expire the lease
    of a worker that is still running: the heartbeat working correctly is
    exactly what stops it.

    Reaches the row through the Database Manager, which is the storage
    boundary; the repositories deliberately expose no "expire someone
    else's lease" operation, because production code must never do this.
    """
    await stack.db.execute(
        "UPDATE cowork_tasks SET lease_expires_at = ? WHERE id = ?",
        ("2000-01-01T00:00:00+00:00", task_id),
    )


async def wait_for_status(
    stack: CoworkStack, task_id: str, status: str, *, timeout: float = 10.0
) -> bool:
    """Poll until a task reaches ``status``. False on timeout.

    Used instead of asserting on a manual sweep's return value: the
    manager runs its own background sweeper, so either sweeper may
    legitimately be the one that moves a task, and the assertion that
    matters is where the task ends up.
    """
    import asyncio

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        task = await stack.board.get(task_id)
        if task is not None and task.status.value == status:
            return True
        await asyncio.sleep(0.05)
    return False


# ---------------------------------------------------------------------------
# Channel layer (Phase 1)
# ---------------------------------------------------------------------------


@dataclass
class ChannelStack:
    """A channel layer over an already-open ``CoworkStack``.

    Shares the zone's database and event bus rather than standing up its
    own, because the property most of these tests are about is that one
    inbound message crosses both layers and stays on one correlation
    chain. Two buses would make that assertion impossible to write.
    """

    channels: ChannelManager
    service: ChannelInboundService
    adapter: FakeChannelAdapter
    threads: ThreadRepository
    messages: MessageRepository


def open_channels(
    stack: CoworkStack,
    *,
    adapter: FakeChannelAdapter | None = None,
    limiter: TokenBucket | None = None,
) -> ChannelStack:
    """Build the channel layer against an open cowork stack."""
    channel_adapter = adapter or FakeChannelAdapter()
    threads = ThreadRepository(stack.db)
    messages = MessageRepository(stack.db)
    manager = ChannelManager(
        adapters=[channel_adapter],
        threads=threads,
        messages=messages,
        events=stack.bus,
        limiters={channel_adapter.channel: limiter} if limiter else None,
    )
    return ChannelStack(
        channels=manager,
        service=ChannelInboundService(channels=manager, zone=stack.manager),
        adapter=channel_adapter,
        threads=threads,
        messages=messages,
    )


def inbound_payload(
    *,
    thread_id: str = "chat-1",
    message_id: str = "msg-1",
    peer_id: str = "peer-1",
    text: str = "hello",
    peer_display_name: str | None = "Test Peer",
) -> dict[str, str | None]:
    """One payload in ``FakeChannelAdapter``'s own shape."""
    return {
        "thread_id": thread_id,
        "message_id": message_id,
        "peer_id": peer_id,
        "text": text,
        "peer_display_name": peer_display_name,
    }


# ---------------------------------------------------------------------------
# Autonomy stack (Phase 2a)
# ---------------------------------------------------------------------------


@dataclass
class AutonomyStack:
    """The governance layer over an open cowork + channel stack.

    Everything real except the vendor and the model: real policy, real
    guardrails, real repositories, real audit chain. The two doubles are
    the two things that cost money or reach the network.
    """

    policy: AutonomyPolicyService
    shadow: ShadowEvaluator
    guardrails: GuardrailService
    peers: PeerTierRepository
    approvals: ApprovalRepository
    audit: AuditRepository
    guardrail_events: GuardrailEventRepository
    agent: TelegramAgent
    commands: ControlCommandService
    provider: FakeProvider
    owner_chat_id: str


OWNER_CHAT_ID = "owner-chat"


def open_autonomy(
    stack: CoworkStack,
    channel: ChannelStack,
    *,
    draft_text: str = "Sure, that works for me.",
    autonomy: AutonomyConfig | None = None,
    guardrails_config: GuardrailsConfig | None = None,
    owner_chat_id: str = OWNER_CHAT_ID,
    autonomy_recall_seconds: int | None = None,
) -> AutonomyStack:
    """Build the Phase 2a governance layer over an already-open stack."""
    config = autonomy or replace(DEFAULT_CONFIG.autonomy, disclosure_enabled=False)
    if autonomy_recall_seconds is not None:
        config = replace(config, recall_seconds=autonomy_recall_seconds)
    guard_config = guardrails_config or DEFAULT_CONFIG.guardrails
    peers = PeerTierRepository(stack.db)
    approvals = ApprovalRepository(stack.db)
    audit = AuditRepository(stack.db, hmac_key=b"test-key")
    guardrail_events = GuardrailEventRepository(stack.db)
    policy = AutonomyPolicyService(config=config, peers=peers)
    shadow = ShadowEvaluator(
        config=config,
        approvals=approvals,
        peers=peers,
        threads=channel.threads,
        events=stack.bus,
    )
    guardrails = GuardrailService(
        [
            PromptInjectionGuard(),
            SecretLeakGuard(),
            PIIGuard(),
            TopicDenylistGuard(config.denylist_topics),
            CommitmentGuard(),
            SentimentGuard(),
            DuplicateGuard(
                channel.messages, window_seconds=guard_config.duplicate_window_seconds
            ),
            QuotaGuard(
                channel.messages, max_per_peer_hour=guard_config.max_outbound_per_peer_hour
            ),
            DisclosureGuard(config.disclosure_footer, enabled=config.disclosure_enabled),
        ]
    )
    provider = FakeProvider(response_text=draft_text)
    agent = TelegramAgent(
        provider=provider,
        budget=BudgetGuard("gemini"),
        policy=policy,
        guardrails=guardrails,
        channels=channel.channels,
        messages=channel.messages,
        approvals=approvals,
        audit=audit,
        guardrail_events=guardrail_events,
        events=stack.bus,
        config=config,
        owner_chat_id=owner_chat_id,
        is_halted=lambda: stack.manager.outbound_halted,
    )
    commands = ControlCommandService(
        zone=stack.manager,
        channels=channel.channels,
        approvals=approvals,
        audit=audit,
        guardrail_events=guardrail_events,
        shadow=shadow,
        peers=peers,
        autonomy=config,
        events=stack.bus,
        owner_chat_id=owner_chat_id,
        recall_notice=config.recall_notice,
    )
    return AutonomyStack(
        policy=policy,
        shadow=shadow,
        guardrails=guardrails,
        peers=peers,
        approvals=approvals,
        audit=audit,
        guardrail_events=guardrail_events,
        agent=agent,
        commands=commands,
        provider=provider,
        owner_chat_id=owner_chat_id,
    )


async def seed_owner_thread(
    stack: CoworkStack, channel: ChannelStack, owner_chat_id: str = OWNER_CHAT_ID
) -> None:
    """Give the owner a thread, as bootstrap does at startup.

    Without it every draft delivery fails with THREAD_NOT_FOUND — which
    is Phase 1 behaving correctly, and exactly why bootstrap seeds it.
    """
    await channel.threads.ensure(
        zone_id=stack.manager.zone_id,
        channel=ChannelName.TELEGRAM,
        external_thread_id=owner_chat_id,
        peer_id=owner_chat_id,
        peer_display_name="owner",
    )
