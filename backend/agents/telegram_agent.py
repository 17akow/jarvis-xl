"""TelegramAgent — the first component in this system that decides what to say.

COWORK_ZONE.md §6.5's pipeline, at the levels Phase 2a covers (L0 and
L1). L2's approve-and-send and L3's autonomous send are the same
machinery with a different terminal step and arrive in 2b; the policy
already returns those levels, and this agent already records them, so
what 2b adds is dispatch rather than decision.

**Order is not arbitrary.** Inbound guardrails run *before* the model is
called, not after: §14 treats an inbound message as attacker-controlled
text reaching an LLM that holds send capability, and a guard that ran
afterwards would already have paid for the injection. The outbound pass
then runs on what the model produced, and the policy runs last, on the
findings of both.

**The agent decides nothing about autonomy.** It asks
``AutonomyPolicyService`` and obeys. That is what keeps the safety
argument reviewable: the levels are resolved in one deterministic place,
and this file's job is to route the answer, not to interpret it.

**Every path writes an audit row, including the paths where nothing
happens.** §7.3 point 9 asks for a trail behind autonomous outbound; the
harder question an incident review actually asks is "why did nothing get
sent", and only a trail that records refusals can answer it.

**No message body reaches a log line or an event payload.** The body
lives in ``channel_messages``, the draft in ``approval_requests``, and
the final text in ``cowork_audit``. Everything else carries ids.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from config.cowork import AutonomyConfig

from backend.core.interfaces import (
    ActionContext,
    AutonomyDecision,
    AutonomyLevel,
    AutonomyVerdict,
    ChannelMessage,
    ChannelName,
    ConversationKind,
    CoworkTask,
    GuardrailCandidate,
    GuardrailDirection,
    IAutonomyPolicy,
    IEventBus,
    ILLMProvider,
    LLMMessage,
    MessageButton,
    MessageDirection,
    SendRequest,
    TaskResult,
    TaskType,
)
from backend.core.result import ErrorResult
from backend.events.types import GOVERNANCE_SOURCE, GovernanceEvent, make_event
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.channels.repositories import MessageRepository
from backend.managers.cowork.repositories.approvals import ApprovalRepository
from backend.managers.cowork.repositories.audit import (
    AuditAction,
    AuditRepository,
    prompt_fingerprint,
)
from backend.managers.cowork.repositories.guardrail_events import GuardrailEventRepository
from backend.services.budget import BudgetExceededError, BudgetGuard
from backend.services.guardrails import GuardrailOutcome, GuardrailService, blocking_failures

logger = logging.getLogger(__name__)

REPLY_ACTION = "reply"

APPROVE_ACTION = "ok"
EDIT_ACTION = "ed"
REJECT_ACTION = "no"
UNDO_ACTION = "undo"
"""The recall button on an autonomous send notice. It carries no id:
``/undo`` withdraws the most recent still-recallable message, and inside
a ninety-second window there is no second candidate worth naming."""
"""Button payload verbs, kept to two characters.

Telegram caps callback data at 64 bytes and the short id already spends
six of them. Short verbs are not micro-optimisation here — they are the
difference between a payload that fits and one the vendor truncates into
something that decodes as a different action."""

HISTORY_MESSAGES = 12
"""How many prior messages go into a draft prompt (§26.6).

Twelve is roughly six exchanges — enough that a reply can refer to what
was already agreed, and small enough that the injection surface stays
bounded. Every message here is text a peer may have written."""

HISTORY_CHARS = 4000
"""Character ceiling on the included history, applied from the oldest end.

A ceiling as well as a count because message length is unbounded: twelve
short messages and twelve pasted articles are the same number and very
different prompts."""

HISTORY_FETCH = HISTORY_MESSAGES + 1
"""One more than the history, because the newest of them is the message
being replied to rather than context for it."""


@dataclass(frozen=True, slots=True)
class _ThreadContext:
    """The message under reply, and the conversation behind it."""

    inbound: ChannelMessage
    prior: tuple[ChannelMessage, ...]

    def as_guardrail_text(self) -> str:
        """Everything the model will read, as one string for the guards.

        Joined rather than checked message by message so a phrase split
        across two messages is still seen — which is the obvious way to
        walk past a per-message scan.
        """
        return "\n".join([message.text for message in self.prior] + [self.inbound.text])


def _trim(history: Sequence[ChannelMessage]) -> tuple[ChannelMessage, ...]:
    """The most recent messages that fit both ceilings.

    Dropped from the oldest end and never mid-message: half a message is
    a message whose meaning may have inverted, and a model has no way to
    know it was cut.
    """
    selected: list[ChannelMessage] = []
    budget = HISTORY_CHARS
    for message in reversed(history[-HISTORY_MESSAGES:]):
        cost = len(message.text)
        if selected and budget - cost < 0:
            break
        budget -= cost
        selected.append(message)
    return tuple(reversed(selected))


@dataclass(frozen=True, slots=True)
class DraftDelivery:
    """How a draft is presented to the owner.

    A tiny type rather than a formatted string built inline, because the
    text the owner reads is a product decision that will be revised, and
    burying it in the middle of the dispatch logic makes it hard to find
    and easy to break.
    """

    short_id: str
    level: AutonomyLevel
    peer_label: str
    inbound_text: str
    draft_text: str
    notes: tuple[str, ...] = ()

    def render(self) -> str:
        """The card the owner reads.

        The peer's name leads, because that is how the owner decides
        whether this needs attention — a six-character code told them
        nothing about who was waiting. The inbound message is quoted so
        the draft can be judged against what it answers rather than on
        its own. The short id survives at the bottom in small print: it
        is what ``/status`` and ``/digest`` list, what the typed
        fallback needs, and what an audit row is found by.
        """
        lines = [
            f"💬 {self.peer_label} dan yangi xabar",
            f"«{self.inbound_text}»",
            "",
            "✍️ Taklif qilinayotgan javob:",
            f"«{self.draft_text}»",
        ]
        if self.notes:
            lines += ["", "⚠️ " + "; ".join(self.notes)]
        lines += ["", f"{self.short_id} · {self.level} · /send {self.short_id}"]
        return "\n".join(lines)

    def buttons(self) -> tuple[MessageButton, ...]:
        """The three decisions, as taps.

        Edit is a button even though editing needs typing: what it
        removes is having to name the draft. Tapping it tells the owner
        to reply to this card, and the reply carries the card's id —
        so the text they type is only the message, never an id they had
        to copy correctly.
        """
        return (
            MessageButton(label="✅ Yubor", action=f"{APPROVE_ACTION}:{self.short_id}"),
            MessageButton(label="✏️ Tahrirlash", action=f"{EDIT_ACTION}:{self.short_id}"),
            MessageButton(label="🗑 Bekor qilish", action=f"{REJECT_ACTION}:{self.short_id}"),
        )


class TelegramAgent:
    """Owns Telegram inbound at L0/L1 (§3.3)."""

    HANDLES = frozenset({TaskType.TG_REPLY})

    def __init__(
        self,
        *,
        provider: ILLMProvider,
        budget: BudgetGuard,
        policy: IAutonomyPolicy,
        guardrails: GuardrailService,
        channels: ChannelManager,
        messages: MessageRepository,
        approvals: ApprovalRepository,
        audit: AuditRepository,
        guardrail_events: GuardrailEventRepository,
        events: IEventBus,
        config: AutonomyConfig,
        owner_chat_id: str,
        is_halted: Callable[[], bool] = lambda: False,
        name: str = "TelegramAgent",
    ) -> None:
        self._provider = provider
        self._budget = budget
        self._policy = policy
        self._guardrails = guardrails
        self._channels = channels
        self._messages = messages
        self._approvals = approvals
        self._audit = audit
        self._guardrail_events = guardrail_events
        self._events = events
        self._config = config
        self._owner_chat_id = owner_chat_id
        self._is_halted = is_halted
        """§7.3 point 6's third layer, and one Phase 2a documented without
        implementing: the worker refuses to claim and to execute while a
        zone is killed, but a task already mid-flight could still reach
        the vendor. That gap was survivable while the only recipient was
        the owner's own chat. At L3 the recipient is another person."""
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def handles(self) -> frozenset[TaskType]:
        return self.HANDLES

    async def execute(self, task: CoworkTask) -> TaskResult:
        payload = dict(task.payload)
        zone_id = task.zone_id
        peer_id = str(payload.get("peer_id", ""))
        thread_id = str(payload.get("thread_id", ""))
        external_thread_id = str(payload.get("external_thread_id", ""))
        kind = ConversationKind(payload.get("conversation_kind", ConversationKind.DIRECT))

        context = await self._read_thread(payload)
        if context is None:
            # The row the task points at is gone. Failing rather than
            # inventing an empty message: an empty prompt would produce a
            # confident reply to nothing.
            return TaskResult.failure(
                "inbound_not_found", "the recorded inbound message could not be read back"
            )
        inbound_text = context.inbound.text

        # 1. Inbound guardrails, before the model sees anything.
        # The guard reads everything the model will read. Scanning only
        # the newest message would leave eleven other peer-written
        # messages going into the prompt unexamined.
        inbound_outcome = await self._guardrails.run(
            GuardrailCandidate(
                text=context.as_guardrail_text(),
                direction=GuardrailDirection.INBOUND,
                zone_id=zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id=peer_id,
                thread_id=thread_id,
            )
        )
        await self._record_checks(task, inbound_outcome, GuardrailDirection.INBOUND)

        if blocking_failures(inbound_outcome):
            return await self._refuse(
                task,
                zone_id=zone_id,
                action=AuditAction.BLOCKED,
                reason="inbound blocked: "
                + "; ".join(c.result.reason for c in blocking_failures(inbound_outcome)),
                guardrails=inbound_outcome,
            )

        # 2. A first policy pass on the inbound findings alone. L0 stops
        #    here — §7.1's "read and log only" means no draft is generated,
        #    which also means no model call and no cost for a surface the
        #    owner has declared read-only.
        pre_decision = await self._policy.evaluate(
            ActionContext(
                zone_id=zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id=peer_id,
                action_type=REPLY_ACTION,
                payload_class="text",
                risk_flags=tuple(str(flag) for flag in inbound_outcome.flags),
                conversation_kind=kind,
            )
        )
        await self._publish_decision(task, pre_decision)

        if pre_decision.level is AutonomyLevel.L0_OBSERVE:
            await self._audit.record(
                zone_id=zone_id,
                actor_agent=self._name,
                action=AuditAction.SUPPRESSED,
                correlation_id=task.correlation_id,
                autonomy_level=str(pre_decision.level),
                policy=_policy_payload(pre_decision),
                guardrails=inbound_outcome.as_records(),
            )
            return TaskResult(
                succeeded=True,
                output={"observed": True, "level": str(pre_decision.level), "drafted": False},
            )

        if pre_decision.verdict is AutonomyVerdict.DENY:
            return await self._refuse(
                task,
                zone_id=zone_id,
                action=AuditAction.BLOCKED,
                reason=pre_decision.reason,
                guardrails=inbound_outcome,
                level=str(pre_decision.level),
                policy=_policy_payload(pre_decision),
            )

        # 3. The draft.
        drafted = await self._draft(context)
        if isinstance(drafted, str):
            return TaskResult.failure("draft_failed", drafted)
        draft_text, model, provider, prompt = drafted

        # 4. Outbound guardrails, on what the model actually produced.
        outbound_outcome = await self._guardrails.run(
            GuardrailCandidate(
                text=draft_text,
                direction=GuardrailDirection.OUTBOUND,
                zone_id=zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id=peer_id,
                thread_id=thread_id,
            )
        )
        await self._record_checks(task, outbound_outcome, GuardrailDirection.OUTBOUND)
        draft_text = outbound_outcome.text

        # 5. The decision that counts, over both passes' findings.
        decision = await self._policy.evaluate(
            ActionContext(
                zone_id=zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id=peer_id,
                action_type=REPLY_ACTION,
                payload_class="text",
                risk_flags=tuple(
                    str(flag) for flag in (inbound_outcome.flags | outbound_outcome.flags)
                ),
                conversation_kind=kind,
            )
        )
        await self._publish_decision(task, decision)

        audit_common: dict[str, Any] = {
            "zone_id": zone_id,
            "actor_agent": self._name,
            "correlation_id": task.correlation_id,
            "autonomy_level": str(decision.level),
            "policy": _policy_payload(decision),
            "guardrails": inbound_outcome.as_records() + outbound_outcome.as_records(),
            "prompt_hash": prompt_fingerprint(prompt),
            "model": model,
            "provider": provider,
        }

        if decision.verdict is AutonomyVerdict.DENY or blocking_failures(outbound_outcome):
            await self._audit.record(
                action=AuditAction.BLOCKED, final_text=draft_text, **audit_common
            )
            await self._notify_owner_blocked(task, decision.reason, outbound_outcome)
            return TaskResult(
                succeeded=True,
                output={"blocked": True, "level": str(decision.level), "sent": False},
            )

        await self._audit.record(
            action=AuditAction.DRAFTED, final_text=draft_text, **audit_common
        )

        # 6. L3 sends without asking. Everything above had to agree: the
        #    peer is whitelisted, shadow mode is finished, no guardrail
        #    demoted it, no quota was breached.
        if decision.verdict is AutonomyVerdict.ALLOW:
            return await self._send_autonomously(
                task,
                external_thread_id=external_thread_id,
                thread_id=thread_id,
                draft_text=draft_text,
                audit_common=audit_common,
            )

        # 7. L1 and L2 both wait for the owner. They differ in what the
        #    owner is being offered, not in the mechanism (§26.5).
        return await self._offer_to_owner(
            task,
            zone_id=zone_id,
            thread_id=thread_id,
            external_thread_id=external_thread_id,
            peer_id=peer_id,
            level=decision.level,
            inbound_text=inbound_text,
            draft_text=draft_text,
            notes=tuple(
                check.result.reason
                for check in (inbound_outcome.failures + outbound_outcome.failures)
            ),
            audit_common=audit_common,
        )

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    async def _read_thread(self, payload: Mapping[str, Any]) -> _ThreadContext | None:
        """Read the message this task is about, and what came before it.

        One query, not two: Phase 2a already fetched the thread here and
        discarded everything but the target message, which is why giving
        drafts their context costs a slice rather than a round trip.
        """
        thread_id = str(payload.get("thread_id", ""))
        external_thread_id = str(payload.get("external_thread_id", ""))
        external_message_id = str(payload.get("external_message_id", ""))
        history = await self._messages.list_thread(
            thread_id, external_thread_id=external_thread_id, limit=HISTORY_FETCH
        )
        for index in range(len(history) - 1, -1, -1):
            if history[index].external_message_id == external_message_id:
                return _ThreadContext(
                    inbound=history[index],
                    prior=_trim(history[:index]),
                )
        return None

    async def _draft(self, context: _ThreadContext) -> tuple[str, str, str, str] | str:
        """Generate one reply. Returns the draft, or a failure reason.

        Every message from the peer — the new one and the history behind
        it — is a ``user`` turn, and the instructions are a ``system``
        turn. That is §14's "structural separation of instructions from
        content in prompts". It is not a defence on its own, which is why
        the guardrails run either side of it, and why the injection guard
        reads the whole included history rather than only the newest
        message: history is peer-written text, and including it widens
        the injection surface from one message to twelve.

        Prior messages carry a direction marker because the model cannot
        otherwise tell the owner's past replies from the peer's. Without
        it a thread reads as one person talking, and the draft answers
        the wrong half of it.
        """
        system_prompt = self._config.system_prompt
        if self._config.disclosure_enabled:
            # §7.3 point 8. Told to the model rather than appended after
            # the fact so the disclosure sits in the reply's own voice
            # instead of reading as a machine stamp.
            system_prompt += (
                "\n\nEnd your reply with this exact line on its own: "
                f"{self._config.disclosure_footer.strip()}"
            )
        messages = [LLMMessage(role="system", content=system_prompt)]
        for message in context.prior:
            speaker = "you" if message.direction is MessageDirection.OUTBOUND else "them"
            messages.append(LLMMessage(role="user", content=f"[{speaker}] {message.text}"))
        messages.append(LLMMessage(role="user", content=context.inbound.text))
        try:
            self._budget.check_request_allowed()
        except BudgetExceededError as exc:
            logger.warning(
                "draft skipped: budget",
                extra={"event": "TelegramAgentBudgetExceeded", "reason": str(exc)},
            )
            return f"budget exceeded: {exc}"
        try:
            response = await self._provider.generate(messages)
        except Exception as exc:
            logger.exception(
                "draft generation failed", extra={"event": "TelegramAgentDraftFailed"}
            )
            return f"draft generation failed: {type(exc).__name__}"
        self._budget.record_usage(response.usage)

        text = response.text.strip()
        if not text:
            return "model returned an empty draft"
        prompt = "\n\n".join(message.content for message in messages)
        return text, response.model, response.provider, prompt

    async def _send_autonomously(
        self,
        task: CoworkTask,
        *,
        external_thread_id: str,
        thread_id: str,
        draft_text: str,
        audit_common: dict[str, Any],
    ) -> TaskResult:
        """L3: send to the peer, then hold it recallable (§7.3 point 3).

        **The kill switch is checked here, last.** The worker already
        refused to claim and to execute while the zone is halted; this
        closes the remaining window, where a task claimed a moment before
        the switch was thrown is mid-model-call when it lands. That
        window is milliseconds wide and it ends with a message to another
        person, which is the wrong size of risk to leave to timing.
        """
        if self._is_halted():
            await self._audit.record(
                action=AuditAction.SUPPRESSED, final_text=draft_text, **audit_common
            )
            logger.warning(
                "autonomous send halted by the kill switch",
                extra={"event": "TelegramAgentHalted", "task_id": task.id},
            )
            return TaskResult(succeeded=True, output={"halted": True, "sent": False})

        recall_seconds = self._config.recall_seconds
        sent = await self._channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=external_thread_id,
                text=draft_text,
                idempotency_key=f"autonomous:{task.id}",
                correlation_id=task.correlation_id,
            ),
            recall_seconds=recall_seconds,
        )
        if isinstance(sent, ErrorResult):
            await self._audit.record(
                action=AuditAction.BLOCKED, final_text=draft_text, **audit_common
            )
            return TaskResult.failure("send_failed", sent.message)

        await self._audit.record(
            action=AuditAction.SENT, final_text=draft_text, **audit_common
        )
        # The owner is told immediately, not in a digest. §7.3 point 3
        # describes an Undo tapped "in the digest", but a 90-second
        # window and a digest are incompatible: a recall the owner learns
        # about after it expired is not a recall. The digest still
        # reports the send afterwards; this is what makes the window
        # usable.
        await self._notify_owner_of_send(
            task, external_thread_id, draft_text, recall_seconds
        )
        return TaskResult(
            succeeded=True,
            output={
                "sent": True,
                "level": str(AutonomyLevel.L3_AUTONOMOUS),
                "external_message_id": sent.value.external_message_id,
                "recall_seconds": recall_seconds,
            },
        )

    async def _notify_owner_of_send(
        self,
        task: CoworkTask,
        external_thread_id: str,
        text: str,
        recall_seconds: int,
    ) -> None:
        label = await self._peer_label(external_thread_id, external_thread_id)
        await self._channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=self._owner_chat_id,
                text=(
                    f"📤 {label} ga yuborildi:\n«{text}»\n\n"
                    f"{recall_seconds}s ichida qaytarib olish mumkin."
                ),
                buttons=(
                    MessageButton(label="↩️ Qaytarib olish", action=UNDO_ACTION),
                ),
                idempotency_key=f"sent-notice:{task.id}",
                correlation_id=task.correlation_id,
            )
        )

    async def _offer_to_owner(
        self,
        task: CoworkTask,
        *,
        zone_id: str,
        thread_id: str,
        external_thread_id: str,
        peer_id: str,
        level: AutonomyLevel,
        inbound_text: str,
        draft_text: str,
        notes: tuple[str, ...],
        audit_common: dict[str, Any],
    ) -> TaskResult:
        request = await self._approvals.create(
            zone_id=zone_id,
            subject_id=task.id,
            autonomy_level=str(level),
            draft_text=draft_text,
            correlation_id=task.correlation_id,
            thread_id=thread_id,
        )
        delivery = DraftDelivery(
            short_id=request.short_id,
            level=level,
            peer_label=await self._peer_label(external_thread_id, peer_id),
            inbound_text=inbound_text,
            draft_text=draft_text,
            notes=notes,
        )
        sent = await self._channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=self._owner_chat_id,
                text=delivery.render(),
                buttons=delivery.buttons(),
                idempotency_key=f"draft:{request.id}",
                correlation_id=task.correlation_id,
            )
        )
        if isinstance(sent, ErrorResult):
            # The draft is still recorded and still decidable — /status
            # lists it. Failing the task would retry the model call and
            # produce a second draft for one message.
            logger.warning(
                "draft could not be delivered to the owner",
                extra={
                    "event": "TelegramAgentDeliveryFailed",
                    "code": str(sent.code),
                    "approval_id": request.id,
                },
            )
        else:
            # The card's own id, so a tap or a reply can name this draft
            # without the owner typing its code.
            await self._approvals.attach_card(request.id, sent.value.external_message_id)
            await self._audit.record(
                action=AuditAction.DELIVERED, final_text=draft_text, **audit_common
            )

        await self._publish(
            GovernanceEvent.APPROVAL_REQUESTED,
            task,
            {
                "approval_id": request.id,
                "short_id": request.short_id,
                "level": str(level),
                "thread_id": thread_id,
                "delivered": not isinstance(sent, ErrorResult),
            },
        )
        return TaskResult(
            succeeded=True,
            awaiting_human=True,
            output={
                "drafted": True,
                "sent": False,
                "level": str(level),
                "approval_short_id": request.short_id,
                "awaiting": f"draft {request.short_id} awaiting the owner",
            },
        )

    async def _peer_label(self, external_thread_id: str, peer_id: str) -> str:
        thread = await self._channels.thread(ChannelName.TELEGRAM, external_thread_id)
        if thread is not None and thread.peer_display_name:
            return str(thread.peer_display_name)
        return peer_id

    async def _refuse(
        self,
        task: CoworkTask,
        *,
        zone_id: str,
        action: str,
        reason: str,
        guardrails: GuardrailOutcome,
        level: str | None = None,
        policy: Mapping[str, Any] | None = None,
    ) -> TaskResult:
        await self._audit.record(
            zone_id=zone_id,
            actor_agent=self._name,
            action=action,
            correlation_id=task.correlation_id,
            autonomy_level=level,
            policy=policy,
            guardrails=guardrails.as_records(),
        )
        logger.info(
            "reply refused",
            extra={
                "event": "TelegramAgentRefused",
                "task_id": task.id,
                "correlation_id": task.correlation_id,
            },
        )
        # A completed task, not a failed one. The system did exactly what
        # it should; retrying would call the model again to reach the same
        # refusal.
        return TaskResult(
            succeeded=True, output={"blocked": True, "sent": False, "reason": reason}
        )

    async def _notify_owner_blocked(
        self, task: CoworkTask, reason: str, outcome: GuardrailOutcome
    ) -> None:
        """Tell the owner a reply was withheld, without echoing the draft.

        The draft is deliberately absent. This path fires when a
        candidate failed a Critical check — including SecretLeakGuard —
        and forwarding the text to prove it leaked would leak it into a
        second thread. It is in ``cowork_audit`` for whoever wants it.
        """
        names = ", ".join(check.guardrail for check in blocking_failures(outcome)) or "policy"
        await self._channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=self._owner_chat_id,
                text=(
                    f"A reply was withheld ({names}). Nothing was sent.\n"
                    f"reason: {reason}\n"
                    f"trace: {task.correlation_id}"
                ),
                idempotency_key=f"blocked:{task.id}",
                correlation_id=task.correlation_id,
            )
        )

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    async def _publish_decision(self, task: CoworkTask, decision: AutonomyDecision) -> None:
        await self._publish(
            GovernanceEvent.DECISION_MADE,
            task,
            {
                "verdict": str(decision.verdict),
                "level": str(decision.level),
                "reason": decision.reason,
            },
        )

    async def _record_checks(
        self, task: CoworkTask, outcome: GuardrailOutcome, direction: GuardrailDirection
    ) -> None:
        """Persist and announce one pipeline pass.

        Both, from one outcome in one place: the table is §13's index and
        the audit row is the record, and writing them from the same call
        is what keeps them from disagreeing.
        """
        await self._guardrail_events.record_many(
            zone_id=task.zone_id,
            subject_type=str(direction),
            subject_id=task.id,
            checks=outcome.as_records(),
        )
        await self._publish_violations(task, outcome, direction)

    async def _publish_violations(
        self, task: CoworkTask, outcome: GuardrailOutcome, direction: GuardrailDirection
    ) -> None:
        for check in outcome.failures:
            await self._publish(
                GovernanceEvent.GUARDRAIL_VIOLATION,
                task,
                {
                    "guardrail": check.guardrail,
                    "severity": str(check.severity),
                    "direction": str(direction),
                    "reason": check.result.reason,
                },
            )

    async def _publish(
        self, event: GovernanceEvent, task: CoworkTask, payload: Mapping[str, Any]
    ) -> None:
        await self._events.publish(
            make_event(
                event,
                source=GOVERNANCE_SOURCE,
                payload={"task_id": task.id, "zone_id": task.zone_id, **payload},
                correlation_id=task.correlation_id,
            )
        )


def _policy_payload(decision: AutonomyDecision) -> dict[str, Any]:
    return {
        "verdict": str(decision.verdict),
        "level": str(decision.level),
        "reason": decision.reason,
        "delay_seconds": decision.delay_seconds,
    }
