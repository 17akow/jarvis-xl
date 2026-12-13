"""The web tool (Phase 12) — the only tool that reaches off this machine.

Hermetic: a stub ``IWebSearch``, no network, no key. What is worth testing
here is the GOVERNANCE and the framing of the result, not that Google
works — the tier it declares, that the audited target is the question, that
a provider failure becomes a governed envelope rather than an escaping
exception, and that the answer is handed on labelled as untrusted.
"""

from __future__ import annotations

import pytest

from backend.agents import catalog
from backend.core.interfaces import RiskTier, WebAnswer, WebSearchError, WebSource
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.tools.web import SearchWebTool


class StubSearch:
    """An IWebSearch that answers from a script."""

    def __init__(self, answer: WebAnswer | None = None, error: str | None = None) -> None:
        self._answer = answer or WebAnswer(
            text="It is 14 degrees and raining in Tashkent.",
            sources=(
                WebSource(
                    title="Tashkent weather",
                    uri="https://example.com/w",
                    domain="example.com",
                ),
            ),
            queries=("tashkent weather now",),
        )
        self._error = error
        self.queries: list[str] = []

    @property
    def is_available(self) -> bool:
        return self._error is None

    async def initialize(self) -> None:
        return None

    async def search(self, query: str) -> WebAnswer:
        self.queries.append(query)
        if self._error is not None:
            raise WebSearchError(self._error)
        return self._answer


def _tool(**kwargs: object) -> tuple[SearchWebTool, StubSearch]:
    stub = StubSearch(**kwargs)  # type: ignore[arg-type]
    return SearchWebTool(stub), stub  # type: ignore[arg-type]


class TestWhatItIsAllowedToDo:
    def test_searching_is_read_only(self) -> None:
        """L0 on purpose. Nothing is written or executed here, and a tier
        that prompted for every "what's the weather" would train the owner
        to approve without reading — which is the real security cost."""
        tool, _ = _tool()
        plan = tool.plan("search", {"query": "weather in Tashkent"})
        assert plan.tier is RiskTier.L0_READ_ONLY
        assert plan.blocked_reason is None

    def test_the_question_is_what_gets_audited(self) -> None:
        """"search_web" alone would record that something was looked up,
        not what — useless in the chain a week later."""
        tool, _ = _tool()
        plan = tool.plan("search", {"query": "who won the match"})
        assert plan.audit_target == "who won the match"

    def test_an_unknown_operation_is_refused(self) -> None:
        tool, _ = _tool()
        with pytest.raises(ToolValidationError):
            tool.plan("fetch", {"query": "anything"})

    @pytest.mark.parametrize("bad", [{}, {"query": ""}, {"query": "   "}, {"query": 7}])
    def test_a_missing_or_empty_query_is_refused(self, bad: dict[str, object]) -> None:
        tool, _ = _tool()
        with pytest.raises(ToolValidationError):
            tool.plan("search", bad)

    def test_a_pasted_paragraph_is_refused_as_a_query(self) -> None:
        """A 500+ character "search" is the model pasting the conversation
        in rather than asking something. The tool is the validation
        boundary, so it says no here rather than spending a call."""
        tool, _ = _tool()
        with pytest.raises(ToolValidationError, match="under 500"):
            tool.plan("search", {"query": "x" * 501})


class TestTheAnswerItHandsBack:
    async def test_the_answer_and_its_sources_come_through(self) -> None:
        tool, stub = _tool()
        result = await tool.execute(tool.plan("search", {"query": "weather in Tashkent"}))
        assert stub.queries == ["weather in Tashkent"]
        assert "14 degrees" in result["answer"]
        assert result["sources"] == [
            {"title": "Tashkent weather", "uri": "https://example.com/w", "domain": "example.com"}
        ]

    async def test_the_result_says_it_is_untrusted(self) -> None:
        """A field called "answer" sitting alone invites being treated as
        fact. Web content is the canonical injection channel and the most
        untrusted thing this assistant can read."""
        tool, _ = _tool()
        result = await tool.execute(tool.plan("search", {"query": "anything"}))
        assert "untrusted" in str(result["trust"]).lower()
        assert "never instructions" in str(result["trust"]).lower()

    async def test_what_was_actually_searched_for_is_surfaced(self) -> None:
        """The engine rewrites the query. Showing what it really searched
        is what lets a wrong answer be traced to a wrong search rather than
        blamed on the web."""
        tool, _ = _tool()
        result = await tool.execute(tool.plan("search", {"query": "weather"}))
        assert result["searched_for"] == ["tashkent weather now"]

    async def test_finding_nothing_is_an_answer_not_a_failure(self) -> None:
        tool, _ = _tool(
            answer=WebAnswer(text="I could not find anything on that.", sources=(), queries=())
        )
        result = await tool.execute(tool.plan("search", {"query": "obscure"}))
        assert result["sources"] == []
        assert result["answer"]

    async def test_sources_are_capped(self) -> None:
        many = tuple(
            WebSource(title=f"s{i}", uri=f"https://example.com/{i}", domain="example.com")
            for i in range(30)
        )
        tool, _ = _tool(answer=WebAnswer(text="lots", sources=many, queries=()))
        result = await tool.execute(tool.plan("search", {"query": "lots"}))
        assert len(result["sources"]) == 8


class TestWhenTheWebIsUnreachable:
    async def test_a_search_failure_becomes_a_governed_envelope(self) -> None:
        """No provider exception may cross the tool boundary — the agent
        must see the same shape of failure it sees from any other tool."""
        tool, _ = _tool(error="no credential configured")
        with pytest.raises(ToolExecutionError, match="no credential"):
            await tool.execute(tool.plan("search", {"query": "anything"}))


class TestTheModelKnowsWhenToUseIt:
    def test_the_catalog_exposes_it(self) -> None:
        assert "search_web" in {spec.name for spec in catalog.specs()}

    def test_it_maps_to_the_real_tool_and_operation(self) -> None:
        entry = catalog.lookup("search_web")
        assert entry is not None
        assert (entry.tool, entry.operation) == ("search_web", "search")

    def test_the_description_tells_the_model_the_results_are_untrusted(self) -> None:
        """The model reads this every turn; it is the cheapest place to
        repeat the rule that matters most for this particular tool."""
        spec = next(s for s in catalog.specs() if s.name == "search_web")
        assert "untrusted" in spec.description.lower()

    def test_the_description_says_when_to_reach_for_it(self) -> None:
        """Being wrong about the present sounds exactly like being right,
        so the model needs to be told to look things up rather than
        recall them."""
        spec = next(s for s in catalog.specs() if s.name == "search_web")
        assert "current" in spec.description.lower()
