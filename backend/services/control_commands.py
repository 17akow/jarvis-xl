"""The zone's control plane, as Telegram commands (§6.5, §14).

§6.5: "Telegram is also the control plane: ``/pause``, ``/resume``,
``/kill``, ``/approve <id>``, ``/reject <id>``, ``/status``, ``/digest``.
These are parsed deterministically (command grammar), never inferred by
an LLM, and authorized against the owner's chat ID."

Both halves of that sentence are load-bearing and neither is decoration:

**Deterministic.** There is no model in this file and there must never
be one. A command grammar that a model interprets is a grammar an
attacker can argue with — and the commands here stop autonomous
behaviour, so the one that must never be misread is ``/kill``.

**Authorized by chat id, before parsing.** The owner check runs first.
A message from anyone else is not a malformed command, it is not a
command at all: it falls through to the ordinary reply path, where the
guardrails see it. Treating a stranger's ``/kill`` as a command that then
fails authorization would leak that the command exists and would put
attacker-controlled text through the parser for no reason.

**Which commands, and which are absent.** ``/pause``, ``/resume``,
``/kill``, ``/status``, ``/send``, ``/drop``, ``/help``. §6.5's
``/approve`` and ``/reject`` are the same action as ``/send`` and
``/drop`` and would be two names for one thing — the phase that adds L2
dispatch can alias them if the owner prefers that vocabulary.
``/digest`` needs an aggregation this phase has no data for yet.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from config.cowork import AutonomyConfig

from backend.core.interfaces import (
    ChannelName,
    InboundCallback,
    PeerTier,
    SendRequest,
)
from backend.core.result import ErrorResult
from backend.events.types import GOVERNANCE_SOURCE, GovernanceEvent, make_event
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.cowork.cowork_manager import CoworkManager
from backend.managers.cowork.repositories.approvals import (
    ApprovalDecision,
    ApprovalRepository,
    ApprovalRequest,
)
from backend.managers.cowork.repositories.audit import AuditAction, AuditRepository
from backend.managers.cowork.repositories.guardrail_events import GuardrailEventRepository
from backend.managers.cowork.repositories.peer_tiers import PeerTierRepository
from backend.services.autonomy.shadow import ShadowEvaluator

logger = logging.getLogger(__name__)

DIGEST_DEFAULT_HOURS = 24

CALLBACK_APPROVE = "ok"
CALLBACK_EDIT = "ed"
CALLBACK_REJECT = "no"
CALLBACK_UNDO = "undo"
"""The button verbs, mirrored from where the buttons are built. Two
characters because Telegram caps callback data at 64 bytes."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _positive_int(raw: str, *, default: int) -> int:
    """Parse a command argument, falling back rather than erroring.

    A mistyped window should give the owner a digest, not a syntax
    lesson. The command surface is a phone keyboard.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


HELP_TEXT = "\n".join(
    (
        "/status — zone state, pending drafts",
        "/pause <reason> — stop claiming new work",
        "/resume — start claiming again",
        "/kill — halt all outbound, permanently, survives restart",
        "/send <id> — send the draft as written",
        "/send <id> <text> — send your own text instead",
        "/approve <id> — same as /send",
        "/drop <id> — discard the draft",
        "/reject <id> — same as /drop",
        "/undo — withdraw the last autonomous send, if still in window",
        "/undo all — withdraw every send still in its window",
        "/digest — what the zone has been doing",
        "/peers — shadow-mode standing per whitelisted peer",
        "/help — this",
    )
)


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    """One parsed command line."""

    verb: str
    argument: str = ""
    rest: str = ""


def parse(text: str) -> ParsedCommand | None:
    """Parse a command line, or return ``None`` if it is not one.

    Deliberately strict about the leading slash and deliberately lenient
    about everything after it: Telegram clients append ``@botname`` to
    commands sent in groups, and phone keyboards capitalize. Neither
    should be the reason a kill switch does not fire.
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped[1:].split(maxsplit=2)
    if not parts:
        return None
    verb = parts[0].split("@", 1)[0].casefold()
    argument = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""
    return ParsedCommand(verb=verb, argument=argument, rest=rest)


class ControlCommandService:
    """Executes owner commands. Knows no model and holds no state."""

    def __init__(
        self,
        *,
        zone: CoworkManager,
        channels: ChannelManager,
        approvals: ApprovalRepository,
        audit: AuditRepository,
        guardrail_events: GuardrailEventRepository,
        shadow: ShadowEvaluator | None = None,
        peers: PeerTierRepository | None = None,
        autonomy: AutonomyConfig | None = None,
        events: Any,
        owner_chat_id: str,
        recall_notice: str = "(this message was withdrawn)",
    ) -> None:
        self._zone = zone
        self._channels = channels
        self._approvals = approvals
        self._audit = audit
        self._guardrail_events = guardrail_events
        self._shadow = shadow
        """Recomputed after every decision, not on a timer.

        A decision is the only thing that changes the number, so a
        schedule would either lag it or waste passes recomputing an
        unchanged answer. It also means the figure the owner reads in
        /peers is always current as of their last action rather than as
        of some background sweep they cannot see."""

        self._peers = peers
        self._autonomy = autonomy or AutonomyConfig()
        self._events = events
        self._owner_chat_id = str(owner_chat_id)
        self._recall_notice = recall_notice

    def is_owner(self, external_thread_id: str) -> bool:
        return str(external_thread_id) == self._owner_chat_id

    def looks_like_a_command(self, external_thread_id: str, text: str) -> bool:
        """Whether this message should be handled here rather than replied to.

        Authorization first, parsing second — see the module docstring.
        """
        return self.is_owner(external_thread_id) and parse(text) is not None

    async def handle_callback(self, callback: InboundCallback) -> str:
        """Resolve a button tap. Returns what to show on the owner's screen.

        **Authorized exactly like a typed command, and before anything is
        parsed.** A callback from any other chat is not a malformed
        action, it is not an action — §14's rule does not bend because
        the input arrived as a tap.

        Every path returns a string, because every callback must be
        answered: an unanswered one leaves a spinner and then an error on
        the owner's client, and "that draft was already decided" is a
        perfectly good answer.
        """
        if not self.is_owner(callback.external_thread_id):
            logger.warning(
                "callback from a non-owner chat rejected",
                extra={"event": "CoworkCallbackUnauthorized"},
            )
            return "Not authorized."

        verb, _, short_id = callback.action.partition(":")
        if verb == CALLBACK_UNDO:
            # The recall window is ninety seconds; a button is the only
            # interaction that reliably fits inside it.
            return await self._undo(ParsedCommand(verb="undo"), callback.callback_id)
        request = await self._pending(short_id)
        if isinstance(request, str):
            # Already decided, or unknown. Both are answers, and both are
            # what a second tap on a card still sitting on screen should
            # produce — not a second send (§7.3's decision is terminal).
            return request

        if verb == CALLBACK_APPROVE:
            return await self.approve(request)
        if verb == CALLBACK_REJECT:
            return await self.reject(request)
        if verb == CALLBACK_EDIT:
            # Nothing is decided here. The draft stays pending and the
            # owner's next message, replying to this card, carries the
            # replacement — which is why the edit path needs no id typed
            # anywhere.
            return "Javobni yozing — shu xabarga reply qiling."
        return "Unknown action."

    async def handle_reply(self, request: ApprovalRequest, text: str) -> str:
        """Send the owner's own wording for a draft they replied to.

        Routed through ``approve`` with the text, so this is an *edited*
        send in exactly the sense §7.3 point 7 measures. Nothing here
        asserts that; ``was_edited`` is computed from what was sent
        against what was drafted, and this path has no way to lie about
        it.
        """
        return await self.approve(request, text=text)

    async def pending_for_card(self, card_message_id: str) -> ApprovalRequest | None:
        """The undecided draft a given card belongs to, if any."""
        zone_id = self._zone.zone_id
        if zone_id is None:
            return None
        return await self._approvals.get_by_card(zone_id, card_message_id)

    async def handle(self, text: str, *, correlation_id: str) -> str:
        """Run one command and return what the owner should be told.

        Returns the reply rather than sending it, so the caller owns the
        one send and a test can assert the wording without a channel.
        """
        command = parse(text)
        if command is None:  # pragma: no cover - guarded by looks_like_a_command
            return "Not a command."

        handler = {
            "status": self._status,
            "pause": self._pause,
            "resume": self._resume,
            "kill": self._kill,
            "send": self._send,
            # §6.5 names /approve and /reject. They are the same action
            # as /send and /drop — a second implementation would be two
            # names for one thing, and two places for a bug (§26.5).
            "approve": self._send,
            "drop": self._drop,
            "reject": self._drop,
            "undo": self._undo,
            "digest": self._digest,
            "peers": self._peers_command,
            "help": self._help,
            "start": self._help,
        }.get(command.verb)
        if handler is None:
            return f"Unknown command: /{command.verb}\n\n{HELP_TEXT}"
        return await handler(command, correlation_id)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def _help(self, command: ParsedCommand, correlation_id: str) -> str:
        return HELP_TEXT

    async def _status(self, command: ParsedCommand, correlation_id: str) -> str:
        status = await self._zone.status()
        if isinstance(status, ErrorResult):
            return f"Zone unavailable: {status.message}"
        snapshot = status.value
        pending = await self._approvals.list_pending(snapshot.state.id)
        lines = [
            f"zone: {snapshot.state.name} — {snapshot.state.status}"
            + (" (KILLED)" if snapshot.state.kill_switch else ""),
            f"accepting work: {'yes' if snapshot.accepting_work else 'no'}",
            f"board: {snapshot.board.total} tasks",
            f"pending drafts: {len(pending)}",
        ]
        if snapshot.state.paused_reason:
            lines.append(f"reason: {snapshot.state.paused_reason}")
        lines += await self._pending_lines(pending[:10])
        return "\n".join(lines)

    async def _pause(self, command: ParsedCommand, correlation_id: str) -> str:
        reason = " ".join(part for part in (command.argument, command.rest) if part)
        paused = await self._zone.pause(reason or "paused by owner")
        if isinstance(paused, ErrorResult):
            return f"Could not pause: {paused.message}"
        return "Paused. No new work will be claimed. /resume to continue."

    async def _resume(self, command: ParsedCommand, correlation_id: str) -> str:
        resumed = await self._zone.resume()
        if isinstance(resumed, ErrorResult):
            return f"Could not resume: {resumed.message}"
        return "Resumed."

    async def _kill(self, command: ParsedCommand, correlation_id: str) -> str:
        reason = " ".join(part for part in (command.argument, command.rest) if part)
        killed = await self._zone.kill(reason or "kill switch engaged by owner")
        if isinstance(killed, ErrorResult):
            return f"Could not engage the kill switch: {killed.message}"
        # Recorded even though nothing autonomous happened: the audit
        # trail's job is to explain the zone's behaviour afterwards, and
        # "it stopped because someone stopped it" is the single most
        # useful row it can contain.
        await self._audit.record(
            zone_id=killed.value.id,
            actor_agent="owner",
            action="zone.killed",
            correlation_id=correlation_id,
            final_text=reason or None,
        )
        return "Kill switch engaged. All outbound halted. This survives a restart."

    async def _send(self, command: ParsedCommand, correlation_id: str) -> str:
        request = await self._pending(command.argument)
        if isinstance(request, str):
            return request
        return await self.approve(request, text=command.rest.strip() or None)

    async def approve(self, request: ApprovalRequest, *, text: str | None = None) -> str:
        """Send a pending draft, as written or as the owner rewrote it.

        The single resolution point. The typed command, a button tap and
        a reply-to-edit all arrive here — the front doors differ, the
        decision does not. Two implementations of "settle an approval"
        would be two places for the audit row, the shadow accounting and
        the idempotency to drift apart.

        ``text`` is the owner's own wording when they supplied any.
        Passing it through unchanged is what keeps §7.3 point 7's
        verbatim-versus-edited distinction intact: ``was_edited`` is
        computed from what was actually sent against what was drafted,
        and no caller gets to assert which it was.
        """
        text = text or request.draft_text
        thread_external_id = await self._external_thread_id(request)
        if thread_external_id is None:
            return "That draft's conversation could not be found."

        sent = await self._channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=thread_external_id,
                text=text,
                idempotency_key=f"approval:{request.id}",
                correlation_id=request.correlation_id,
            )
        )
        if isinstance(sent, ErrorResult):
            # Not settled. The owner said send, the send failed, and the
            # draft stays decidable — settling it here would lose the
            # message on a transient network error.
            return f"Send failed ({sent.code}). The draft is still pending; try again."

        settled = await self._approvals.decide(
            request.id,
            decision=ApprovalDecision.SENT,
            decided_by="owner",
            sent_text=text,
            channel_message_id=sent.value.external_message_id,
        )
        if settled is None:
            return "That draft was already decided."

        await self._audit.record(
            zone_id=request.zone_id,
            actor_agent="owner",
            action=AuditAction.SENT,
            correlation_id=request.correlation_id,
            autonomy_level=request.autonomy_level,
            final_text=text,
        )
        await self._publish(GovernanceEvent.APPROVAL_GRANTED, request, edited=settled.was_edited)
        await self._remeasure(request.zone_id)
        return "Sent." + (" (your edit, not the draft)" if settled.was_edited else "")

    async def _drop(self, command: ParsedCommand, correlation_id: str) -> str:
        request = await self._pending(command.argument)
        if isinstance(request, str):
            return request
        return await self.reject(request)

    async def reject(self, request: ApprovalRequest) -> str:
        """Discard a pending draft. The other half of the single
        resolution point — see ``approve``."""
        settled = await self._approvals.decide(
            request.id, decision=ApprovalDecision.DROPPED, decided_by="owner"
        )
        if settled is None:
            return "That draft was already decided."
        await self._audit.record(
            zone_id=request.zone_id,
            actor_agent="owner",
            action="draft.dropped",
            correlation_id=request.correlation_id,
            autonomy_level=request.autonomy_level,
            final_text=request.draft_text,
        )
        await self._publish(GovernanceEvent.APPROVAL_REJECTED, request)
        await self._remeasure(request.zone_id)
        return "Dropped. Nothing was sent."

    async def _digest(self, command: ParsedCommand, correlation_id: str) -> str:
        """What the zone has been doing, assembled from rows.

        **No model call**, and that is a decision rather than an economy.
        A digest is arithmetic: how many messages went out, how many are
        waiting, what the guardrails stopped. A model asked to summarize
        counts can state them wrongly and persuasively, and a digest the
        owner cannot trust is worse than no digest — this is the surface
        they check when they suspect something went wrong.

        Window in hours, defaulting to a day: ``/digest`` or
        ``/digest 6``.
        """
        zone_id = self._zone.zone_id
        if zone_id is None:
            return "Zone is not initialized."
        hours = _positive_int(command.argument, default=DIGEST_DEFAULT_HOURS)
        since = _utc_now() - timedelta(hours=hours)

        audit_rows = await self._audit.list_since(zone_id, since=since)
        actions = Counter(row.action for row in audit_rows)
        pending = await self._approvals.list_pending(zone_id)
        decided = await self._approvals.list_decided(zone_id, since=since)
        blocks = await self._guardrail_events.count_failures_by_guardrail(
            zone_id, since=since
        )
        recallable = await self._channels.recallable(ChannelName.TELEGRAM)

        sent_now = actions[AuditAction.SENT]
        lines = [
            f"digest — last {hours}h",
            f"sent autonomously: {sent_now}",
            f"drafted: {actions[AuditAction.DRAFTED]}",
            f"blocked: {actions[AuditAction.BLOCKED]}",
            f"observed only: {actions[AuditAction.SUPPRESSED]}",
            f"withdrawn: {actions[AuditAction.RECALLED]}",
        ]
        approved = sum(1 for item in decided if item.decision == ApprovalDecision.SENT)
        edited = sum(1 for item in decided if item.was_edited)
        dropped = sum(1 for item in decided if item.decision == ApprovalDecision.DROPPED)
        lines += [
            f"you approved: {approved} ({edited} edited)",
            f"you dropped: {dropped}",
            f"awaiting you: {len(pending)}",
        ]
        if blocks:
            ordered = sorted(blocks.items(), key=lambda item: (-item[1], item[0]))
            lines.append(
                "guardrails: " + ", ".join(f"{name} {count}" for name, count in ordered)
            )
        if recallable:
            lines.append(f"still recallable: {len(recallable)} (/undo)")
        lines += [f"  [{item.short_id}] {item.autonomy_level}" for item in pending[:10]]
        return "\n".join(lines)

    async def _peers_command(self, command: ParsedCommand, correlation_id: str) -> str:
        """Where each whitelisted peer stands against §7.3 point 7's gate.

        The monitoring surface for shadow mode. It reports the two
        thresholds separately rather than a single percentage, because
        they fail differently and the owner's next action differs: a low
        rate means the drafts are wrong, a small sample means nothing is
        known yet, and one reads as "fix the prompt" while the other
        reads as "wait".
        """
        zone_id = self._zone.zone_id
        if zone_id is None:
            return "Zone is not initialized."
        if self._peers is None:
            return "Peer tiers are not wired in this configuration."

        records = await self._peers.list_for_zone(zone_id)
        if not records:
            # §7.3 point 1: an empty whitelist is a real state, not a
            # missing one, and it is the state in which nothing can
            # exceed L1.
            return "No peer tiers granted. Every peer is UNKNOWN, so every reply is L1."

        threshold = self._autonomy.promotion_threshold
        minimum = self._autonomy.promotion_min_exchanges
        now = _utc_now()
        lines = [f"peers — gate: >={threshold:.0%} over >={minimum} exchanges"]
        for record in records:
            rate = record.agreement_rate
            rate_text = "not measured" if rate is None else f"{rate:.0%}"
            if record.tier is not PeerTier.A:
                standing = "tier B — L2, no promotion path"
            elif record.shadow_until is None:
                standing = "shadow not started"
            elif record.shadow_complete(
                now, threshold=threshold, min_exchanges=minimum
            ):
                standing = "PROMOTED — replies send autonomously"
            else:
                blockers = []
                if now < record.shadow_until:
                    remaining = record.shadow_until - now
                    blockers.append(f"{remaining.days}d {remaining.seconds // 3600}h left")
                if record.sample_size < minimum:
                    blockers.append(f"{minimum - record.sample_size} more exchanges")
                if rate is not None and rate < threshold:
                    blockers.append(f"rate {rate_text} below {threshold:.0%}")
                if rate is None:
                    blockers.append("no measurement yet")
                standing = "shadow: " + ", ".join(blockers)
            lines.append(
                f"  {record.peer_id} [{record.tier}] {rate_text} "
                f"over {record.sample_size} — {standing}"
            )
        return "\n".join(lines)

    async def _remeasure(self, zone_id: str) -> None:
        """Recompute shadow standing after a decision changed it."""
        if self._shadow is None:
            return
        await self._shadow.refresh(zone_id)

    async def _undo(self, command: ParsedCommand, correlation_id: str) -> str:
        """§7.3 point 3's recall, as a command the owner can type in time.

        **No id to type**, deliberately. §7.3 writes "Undo <id>", but the
        window is ninety seconds and the owner is on a phone: an id read
        off one message and typed into another is most of that budget.
        Bare ``/undo`` takes the most recent send still inside its window,
        which for a single owner is unambiguous in every case that
        matters; ``/undo all`` takes every open one, for the case where
        two went out while they were reading.
        """
        zone_id = self._zone.zone_id
        if zone_id is None:
            return "Zone is not initialized."
        open_now = await self._channels.recallable(ChannelName.TELEGRAM)
        if not open_now:
            # Says which of the two it is. "Nothing to undo" and "too
            # late" feel very different to someone who just watched a
            # message go out.
            return "Nothing is still recallable — either nothing was sent, or the window closed."

        targets = open_now if command.argument.casefold() == "all" else open_now[:1]
        withdrawn = 0
        failures: list[str] = []
        for message in targets:
            if message.external_message_id is None:  # pragma: no cover - defensive
                continue
            result = await self._channels.recall(
                ChannelName.TELEGRAM,
                message.external_message_id,
                withdrawal_notice=self._recall_notice,
            )
            if isinstance(result, ErrorResult):
                failures.append(str(result.code))
                continue
            withdrawn += 1
            await self._audit.record(
                zone_id=zone_id,
                actor_agent="owner",
                action=AuditAction.RECALLED,
                correlation_id=message.correlation_id,
                final_text=message.body,
            )
        if withdrawn == 0:
            return f"Could not withdraw it ({', '.join(failures) or 'unknown'})."
        remaining = len(open_now) - withdrawn
        suffix = f" {remaining} still recallable." if remaining else ""
        return f"Withdrawn ({withdrawn}).{suffix}"

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _pending_lines(self, pending: Sequence[ApprovalRequest]) -> list[str]:
        """One line per waiting draft, naming who it is for.

        A list of six-character codes told the owner how many decisions
        were waiting and nothing about which to open first. The name is
        the part that makes the list actionable.
        """
        lines: list[str] = []
        for item in pending:
            label = item.short_id
            if item.thread_id is not None:
                thread = await self._channels.thread_by_id(item.thread_id)
                if thread is not None:
                    label = f"{thread.peer_display_name or thread.peer_id} · {item.short_id}"
            lines.append(f"  [{label}] {item.autonomy_level}")
        return lines

    async def _pending(self, short_id: str) -> ApprovalRequest | str:
        if not short_id:
            return "Which one? /status lists the pending drafts."
        zone_id = self._zone.zone_id
        if zone_id is None:
            return "Zone is not initialized."
        request = await self._approvals.get_by_short_id(zone_id, short_id)
        if request is None:
            return f"No draft with id {short_id.upper()}."
        if not request.is_pending:
            return f"Draft {request.short_id} was already {request.decision}."
        return request

    async def _external_thread_id(self, request: ApprovalRequest) -> str | None:
        if request.thread_id is None:
            return None
        thread = await self._channels.thread_by_id(request.thread_id)
        return None if thread is None else thread.external_thread_id

    async def _publish(
        self, event: GovernanceEvent, request: ApprovalRequest, **extra: Any
    ) -> None:
        payload: dict[str, Any] = {
            "approval_id": request.id,
            "short_id": request.short_id,
            "zone_id": request.zone_id,
            "level": request.autonomy_level,
            **extra,
        }
        await self._events.publish(
            make_event(
                event,
                source=GOVERNANCE_SOURCE,
                payload=payload,
                correlation_id=request.correlation_id,
            )
        )


def owner_reply(text: str, *, correlation_id: str, owner_chat_id: str) -> SendRequest:
    """The send request carrying a command's answer back to the owner.

    ``idempotency_key`` is derived from the correlation id, so a
    redelivered command produces one answer rather than two.
    """
    return SendRequest(
        channel=ChannelName.TELEGRAM,
        external_thread_id=owner_chat_id,
        text=text,
        idempotency_key=f"cmd:{correlation_id}",
        correlation_id=correlation_id,
    )
