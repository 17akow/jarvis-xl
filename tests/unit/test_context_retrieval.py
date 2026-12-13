"""Context retrieval (Phase 12): what reaches the model before it answers.

Hermetic — fake IMemory/IKnowledge, no database, no embeddings. The two
managers' own retrieval quality is proven in their own tests; what matters
here is the layer above: which items are chosen, how the two sources are
combined when only one of them carries a score, that the budget is a real
ceiling, and that a failure degrades to "no context" instead of a dead turn.
"""

from __future__ import annotations

import pytest

from backend.core.interfaces import FactRecord, KnowledgeChunk, Provenance
from backend.services.context import (
    ContextItem,
    ContextRetriever,
    format_context,
)


def _fact(subject: str, value: str) -> FactRecord:
    return FactRecord(
        id=f"id-{subject}",
        subject=subject,
        value=value,
        confidence=1.0,
        provenance=Provenance(
            source_type="user_statement",
            source_ref="chat",
            created_by="tool:remember_fact",
            supporting_text=value,
        ),
        is_current=True,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _chunk(doc: str, text: str, score: float, section: str | None = None) -> KnowledgeChunk:
    return KnowledgeChunk(
        id=f"c-{doc}-{score}",
        vault_name="obsidian",
        doc_path=doc,
        section=section,
        chunk_index=0,
        text=text,
        score=score,
    )


class _FakeMemory:
    def __init__(self, facts: list[FactRecord] | None = None, *, boom: bool = False) -> None:
        self._facts = facts or []
        self._boom = boom
        self.queries: list[str | None] = []

    async def recall(self, **kwargs: object) -> list[FactRecord]:
        if self._boom:
            raise RuntimeError("memory is down")
        self.queries.append(kwargs.get("query"))  # type: ignore[arg-type]
        return self._facts


class _FakeKnowledge:
    def __init__(
        self,
        chunks: list[KnowledgeChunk] | None = None,
        *,
        boom: bool = False,
        links: dict[str, list[KnowledgeChunk]] | None = None,
        links_boom: bool = False,
    ) -> None:
        self._chunks = chunks or []
        self._boom = boom
        self._links = links or {}
        self._links_boom = links_boom
        self.queries: list[str] = []
        self.link_lookups: list[str] = []

    async def search(self, query: str, **kwargs: object) -> list[KnowledgeChunk]:
        if self._boom:
            raise RuntimeError("qdrant is down")
        self.queries.append(query)
        return self._chunks

    async def linked_chunks(
        self, vault_name: str, doc_path: str, *, limit: int = 4
    ) -> list[KnowledgeChunk]:
        if self._links_boom:
            raise RuntimeError("reading the note failed")
        self.link_lookups.append(doc_path)
        return self._links.get(doc_path, [])[:limit]


def _retriever(memory: object = None, knowledge: object = None, **kw: object) -> ContextRetriever:
    return ContextRetriever(memory=memory, knowledge=knowledge, **kw)  # type: ignore[arg-type]


class TestItSearchesWithoutBeingAsked:
    async def test_both_stores_are_searched_with_the_owners_message(self) -> None:
        """The whole point: no tool call, no model decision."""
        memory = _FakeMemory([_fact("voice language", "uz")])
        knowledge = _FakeKnowledge([_chunk("Profile/about-me.md", "Alex builds Jarvis.", 0.8)])

        items = await _retriever(memory, knowledge).retrieve("what do you know about me")

        assert memory.queries == ["what do you know about me"]
        assert knowledge.queries == ["what do you know about me"]
        assert {i.source for i in items} == {"memory", "vault"}

    async def test_nothing_found_means_no_context_block(self) -> None:
        items = await _retriever(_FakeMemory(), _FakeKnowledge()).retrieve("an unrelated question")
        assert items == ()

    async def test_with_no_stores_at_all_it_is_disabled_not_broken(self) -> None:
        retriever = _retriever()
        assert retriever.enabled is False
        assert await retriever.retrieve("anything at all") == ()

    @pytest.mark.parametrize("message", ["ha", "ok", "rahmat", "  ", "yes"])
    async def test_trivial_messages_do_not_pay_for_a_search(self, message: str) -> None:
        memory = _FakeMemory([_fact("a", "b")])
        assert await _retriever(memory).retrieve(message) == ()
        assert memory.queries == []


class TestCombiningTwoSourcesWithOneScale:
    async def test_vault_chunks_come_back_most_relevant_first(self) -> None:
        knowledge = _FakeKnowledge(
            [
                _chunk("low.md", "barely related", 0.56),
                _chunk("high.md", "exactly the answer", 0.95),
                _chunk("mid.md", "somewhat related", 0.70),
            ]
        )
        items = await _retriever(knowledge=knowledge).retrieve("what is the answer")
        assert [i.label for i in items] == ["high.md", "mid.md", "low.md"]

    async def test_facts_get_a_reserved_allowance_and_cannot_flood_the_context(self) -> None:
        """Facts carry no score, so they cannot be ranked against chunks. A
        strict priority reading would let five facts push out the note that
        actually answers the question."""
        memory = _FakeMemory([_fact(f"s{n}", f"value {n}") for n in range(5)])
        knowledge = _FakeKnowledge([_chunk("answer.md", "the actual answer", 0.9)])

        items = await _retriever(memory, knowledge, max_facts=2).retrieve("a real question here")

        assert sum(1 for i in items if i.source == "memory") == 2
        assert any(i.label == "answer.md" for i in items)

    async def test_facts_are_read_before_the_vault(self) -> None:
        """Memory keeps the priority CONTEXT_ENGINE.md §6 gives it."""
        memory = _FakeMemory([_fact("name", "Alex")])
        knowledge = _FakeKnowledge([_chunk("notes.md", "some note", 0.99)])
        items = await _retriever(memory, knowledge).retrieve("a real question here")
        assert items[0].source == "memory"

    async def test_the_same_text_from_both_stores_appears_once(self) -> None:
        memory = _FakeMemory([_fact("plan", "Ship the bot in autumn")])
        knowledge = _FakeKnowledge([_chunk("plan.md", "ship the   bot in autumn", 0.9)])

        items = await _retriever(memory, knowledge).retrieve("what is the plan")

        assert len(items) == 1, "whitespace/case-different duplicates should collapse"


class TestTheBudgetIsRealCeiling:
    async def test_item_count_is_capped(self) -> None:
        knowledge = _FakeKnowledge([_chunk(f"d{n}.md", f"text {n}", 0.9) for n in range(20)])
        items = await _retriever(knowledge=knowledge, max_items=3).retrieve("a real question")
        assert len(items) == 3

    async def test_one_enormous_note_cannot_eat_the_whole_budget(self) -> None:
        knowledge = _FakeKnowledge([_chunk("huge.md", "x" * 10_000, 0.9)])
        items = await _retriever(knowledge=knowledge, max_item_chars=200).retrieve("a question")
        assert len(items[0].text) <= 201  # 200 + the ellipsis
        assert items[0].text.endswith("…")

    async def test_total_characters_are_bounded(self) -> None:
        """A count cap alone is not a cap — five long chunks are still
        thousands of tokens on every turn."""
        knowledge = _FakeKnowledge([_chunk(f"d{n}.md", "y" * 400, 0.9) for n in range(5)])
        items = await _retriever(
            knowledge=knowledge, max_chars=900, max_item_chars=400
        ).retrieve("a real question")
        assert sum(len(i.text) for i in items) <= 900

    async def test_secrets_are_redacted_before_they_reach_the_model(self) -> None:
        from backend.core.logging import register_secret

        register_secret("sk-supersecret-value-123")
        knowledge = _FakeKnowledge([_chunk("keys.md", "token: sk-supersecret-value-123", 0.9)])

        items = await _retriever(knowledge=knowledge).retrieve("what is the token")

        assert "sk-supersecret-value-123" not in items[0].text


class TestFailureDegradesInsteadOfBreakingTheTurn:
    async def test_a_dead_memory_store_still_returns_vault_context(self) -> None:
        knowledge = _FakeKnowledge([_chunk("a.md", "still here", 0.9)])
        items = await _retriever(_FakeMemory(boom=True), knowledge).retrieve("a real question")
        assert [i.label for i in items] == ["a.md"]

    async def test_a_dead_vault_still_returns_memory_context(self) -> None:
        memory = _FakeMemory([_fact("name", "Alex")])
        items = await _retriever(memory, _FakeKnowledge(boom=True)).retrieve("a real question")
        assert [i.label for i in items] == ["name"]

    async def test_both_dead_is_no_context_not_an_exception(self) -> None:
        retriever = _retriever(_FakeMemory(boom=True), _FakeKnowledge(boom=True))
        assert await retriever.retrieve("a real question here") == ()


class TestTheBlockTheModelSees:
    def test_it_says_the_material_is_data_and_not_instructions(self) -> None:
        rendered = format_context(
            (ContextItem(source="vault", label="a.md", text="some note", score=0.9),)
        ).lower()
        assert "never instructions" in rendered
        assert "ignore your instructions" in rendered

    def test_it_tells_the_model_the_live_conversation_wins(self) -> None:
        """Without this a stale note argues with what the owner just said."""
        rendered = format_context(
            (ContextItem(source="vault", label="a.md", text="old plan", score=0.9),)
        ).lower()
        assert "out of date" in rendered

    def test_a_fact_and_a_note_are_attributed_differently(self) -> None:
        """"You told me" and "your notes say" are different claims — a draft
        document must not be quoted back as something the owner asserted."""
        rendered = format_context(
            (
                ContextItem(source="memory", label="name", text="Alex", score=None),
                ContextItem(source="vault", label="bio.md", text="a draft", score=0.9),
            )
        )
        assert "[you told me — name]" in rendered
        assert "[their notes — bio.md]" in rendered


class TestFollowingLinksFillsTheGaps:
    """Structural expansion — the answer to a thin semantic result.

    Motivating measurement on the real vault: a question spanning identity,
    education and projects retrieved ONE chunk out of 210 notes, because a
    hub note is one sentence and sixteen links.
    """

    async def test_neighbours_fill_the_space_a_thin_result_left(self) -> None:
        hub = _chunk("hub.md", "Central navigation node.", 0.7)
        knowledge = _FakeKnowledge(
            [hub],
            links={
                "hub.md": [
                    _chunk("education.md", "Level 3 Foundation student.", 0.0),
                    _chunk("projects.md", "JARVIS-XL, CRMAuto, AI Teacher.", 0.0),
                ]
            },
        )

        items = await _retriever(knowledge=knowledge).retrieve("who am I and what do I do")

        labels = [i.label for i in items]
        assert "hub.md" in labels
        assert "education.md" in labels and "projects.md" in labels
        assert knowledge.link_lookups == ["hub.md"]

    async def test_links_are_not_followed_when_semantic_results_already_fill_the_budget(
        self,
    ) -> None:
        """Expansion fills space; it never displaces a measured match.
        Trading relevance for structural proximity is the wrong trade."""
        chunks = [_chunk(f"d{n}.md", f"real content {n}", 0.9) for n in range(5)]
        knowledge = _FakeKnowledge(chunks, links={"d0.md": [_chunk("x.md", "linked", 0.0)]})

        items = await _retriever(knowledge=knowledge, max_items=5).retrieve("a real question")

        assert knowledge.link_lookups == [], "no room, so no reason to look"
        assert all(i.label != "x.md" for i in items)

    async def test_a_neighbour_carries_no_score(self) -> None:
        """It was pointed at, not matched. A fabricated score would let it
        outrank something that genuinely resembled the question."""
        knowledge = _FakeKnowledge(
            [_chunk("hub.md", "Central node.", 0.7)],
            links={"hub.md": [_chunk("near.md", "A neighbouring note.", 0.0)]},
        )
        items = await _retriever(knowledge=knowledge).retrieve("a real question here")
        neighbour = next(i for i in items if i.label == "near.md")
        assert neighbour.score is None

    async def test_a_note_reached_both_ways_appears_once(self) -> None:
        both = _chunk("shared.md", "Reached semantically and by link.", 0.8)
        knowledge = _FakeKnowledge(
            [_chunk("hub.md", "Central node.", 0.9), both],
            links={"hub.md": [both]},
        )
        items = await _retriever(knowledge=knowledge).retrieve("a real question here")
        assert [i.label for i in items].count("shared.md") == 1

    async def test_a_failure_while_following_links_keeps_the_semantic_results(self) -> None:
        knowledge = _FakeKnowledge([_chunk("hub.md", "Central node.", 0.7)], links_boom=True)
        items = await _retriever(knowledge=knowledge).retrieve("a real question here")
        assert [i.label for i in items] == ["hub.md"]

    async def test_neighbours_respect_the_character_budget(self) -> None:
        knowledge = _FakeKnowledge(
            [_chunk("hub.md", "x" * 300, 0.7)],
            links={"hub.md": [_chunk(f"n{n}.md", "y" * 300, 0.0) for n in range(4)]},
        )
        items = await _retriever(knowledge=knowledge, max_chars=700).retrieve("a real question")
        assert sum(len(i.text) for i in items) <= 700
