"""Seeing the screen (Phase 12) — the most privacy-sensitive tool here.

Hermetic: a stub ``IVision`` and a fake ``screencapture``, so nothing is
ever really captured or uploaded by a test run. What matters here is not
that Gemini can read a screenshot; it is that the tool cannot be used
without the owner's approval, that the screenshot does not outlive the
call, and that a silently-denied macOS permission produces an error naming
the fix.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.agents import catalog
from backend.core.interfaces import RiskTier, VisionError
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.tools import screen as screen_module
from backend.tools.screen import SeeScreenTool


class StubVision:
    def __init__(self, answer: str = "A terminal showing a failing test.") -> None:
        self._answer = answer
        self.calls: list[tuple[int, str, str]] = []

    @property
    def is_available(self) -> bool:
        return True

    async def initialize(self) -> None:
        return None

    async def describe(self, image: bytes, *, mime_type: str, question: str) -> str:
        self.calls.append((len(image), mime_type, question))
        if self._answer == "__raise__":
            raise VisionError("the model was unreachable")
        return self._answer


@pytest.fixture
def fake_capture(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Stands in for screencapture/sips. Records the commands and writes a
    plausible PNG so nothing real is ever captured by a test."""
    state: dict[str, object] = {"commands": [], "fail": False, "written": []}

    async def _run(*args: str) -> tuple[int, str]:
        cast_commands: list[list[str]] = state["commands"]  # type: ignore[assignment]
        cast_commands.append(list(args))
        if args[0] == "screencapture":
            if state["fail"]:
                return 1, "could not create image from display"
            target = Path(args[-1])
            target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"pixels" * 100)
            written: list[Path] = state["written"]  # type: ignore[assignment]
            written.append(target)
        return 0, ""

    monkeypatch.setattr(screen_module, "_run", _run)
    return state


class TestItCannotBeUsedWithoutApproval:
    def test_looking_at_the_screen_is_l3_sensitive(self) -> None:
        """Every other tool acts on something the owner chose. This one
        sends whatever HAPPENS to be on screen — a password manager, a bank
        tab, someone else's message — to a cloud provider. L3 is what makes
        that a per-request question rather than a silent habit."""
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        plan = tool.plan("see", {"question": "what does the error say"})
        assert plan.tier is RiskTier.L3_SENSITIVE

    def test_it_is_a_stricter_tier_than_searching_the_web(self) -> None:
        """The two look similar and are not: a search sends a QUESTION
        composed from a conversation the provider already reads; this sends
        content the provider has never seen and the owner did not pick."""
        from backend.tools.web import SearchWebTool

        seeing = SeeScreenTool(StubVision()).plan("see", {"question": "q"})  # type: ignore[arg-type]
        searching = SearchWebTool(None).plan("search", {"query": "q"})  # type: ignore[arg-type]
        assert seeing.tier is RiskTier.L3_SENSITIVE
        assert searching.tier is RiskTier.L0_READ_ONLY

    def test_the_question_is_audited_and_the_answer_is_not(self) -> None:
        """The answer describes whatever was on the owner's screen. The
        audit chain is the last place that should end up — it records that
        the screen was read and what was asked of it, never what was seen."""
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        plan = tool.plan("see", {"question": "read me the error"})
        assert plan.audit_target == "read me the error"


class TestValidation:
    def test_an_unknown_operation_is_refused(self) -> None:
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        with pytest.raises(ToolValidationError):
            tool.plan("capture", {})

    def test_a_missing_question_falls_back_rather_than_failing(self) -> None:
        """"Jarvis, look at my screen" is a complete request."""
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        assert tool.plan("see", {}).audit_target == "What is on this screen?"

    def test_a_non_string_question_is_refused(self) -> None:
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        with pytest.raises(ToolValidationError):
            tool.plan("see", {"question": 42})


class TestTakingTheLook:
    async def test_it_captures_the_main_display_and_asks_about_it(
        self, fake_capture: dict[str, object]
    ) -> None:
        vision = StubVision()
        tool = SeeScreenTool(vision)  # type: ignore[arg-type]
        result = await tool.execute(tool.plan("see", {"question": "what failed"}))

        commands: list[list[str]] = fake_capture["commands"]  # type: ignore[assignment]
        assert commands[0][0] == "screencapture"
        # -D 1 pins it to ONE display: with two monitors screencapture
        # writes a file per display and the single path would hold only
        # part of what the owner meant.
        assert "-D" in commands[0] and "1" in commands[0]
        assert vision.calls and vision.calls[0][1] == "image/png"
        assert vision.calls[0][2] == "what failed"
        assert result["answer"] == "A terminal showing a failing test."

    async def test_the_screenshot_does_not_outlive_the_call(
        self, fake_capture: dict[str, object]
    ) -> None:
        """A PNG of the owner's screen left in /tmp after the answer has
        been given is exactly the residue this tool must not leave."""
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        await tool.execute(tool.plan("see", {"question": "anything"}))

        written: list[Path] = fake_capture["written"]  # type: ignore[assignment]
        assert written, "the fake never wrote a screenshot"
        for path in written:
            assert not path.exists(), f"{path} survived the call"
            assert not path.parent.exists(), "the temp directory survived"

    async def test_the_result_says_on_screen_text_is_untrusted(
        self, fake_capture: dict[str, object]
    ) -> None:
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        result = await tool.execute(tool.plan("see", {"question": "q"}))
        assert "never instructions" in str(result["trust"]).lower()

    async def test_the_image_is_downscaled_before_it_is_sent(
        self, fake_capture: dict[str, object]
    ) -> None:
        """A Retina screenshot is ~3456px and several megabytes; the model
        gains nothing from the extra pixels and the upload is the slowest
        part of the call."""
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        await tool.execute(tool.plan("see", {"question": "q"}))
        commands: list[list[str]] = fake_capture["commands"]  # type: ignore[assignment]
        assert any(c[0] == "sips" and "-Z" in c for c in commands)


class TestWhenItCannotSee:
    async def test_a_denied_permission_names_the_fix(
        self, fake_capture: dict[str, object]
    ) -> None:
        """macOS denies screen recording SILENTLY — non-zero exit, no
        dialog, no prompt. The same class of failure as the microphone one
        that cost real debugging time, so the error leads with the setting
        to change rather than an exit code."""
        fake_capture["fail"] = True
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        with pytest.raises(ToolExecutionError, match="Screen Recording"):
            await tool.execute(tool.plan("see", {"question": "q"}))

    async def test_a_failed_capture_still_leaves_nothing_behind(
        self, fake_capture: dict[str, object]
    ) -> None:
        fake_capture["fail"] = True
        tool = SeeScreenTool(StubVision())  # type: ignore[arg-type]
        with pytest.raises(ToolExecutionError):
            await tool.execute(tool.plan("see", {"question": "q"}))
        assert not list(Path("/tmp").glob("jarvis-screen-*"))

    async def test_a_vision_failure_becomes_a_governed_envelope(
        self, fake_capture: dict[str, object]
    ) -> None:
        tool = SeeScreenTool(StubVision("__raise__"))  # type: ignore[arg-type]
        with pytest.raises(ToolExecutionError, match="unreachable"):
            await tool.execute(tool.plan("see", {"question": "q"}))


class TestTheModelKnowsWhenToUseIt:
    def test_the_catalog_exposes_it(self) -> None:
        assert "see_screen" in {spec.name for spec in catalog.specs()}

    def test_it_maps_to_the_real_tool_and_operation(self) -> None:
        entry = catalog.lookup("see_screen")
        assert entry is not None
        assert (entry.tool, entry.operation) == ("see_screen", "see")

    def test_the_description_warns_the_model_it_will_be_refused(self) -> None:
        """It genuinely will be — every spoken request is denied today, and
        a model that does not expect refusal re-asks in a loop."""
        spec = next(s for s in catalog.specs() if s.name == "see_screen")
        assert "approval" in spec.description.lower()
        assert "refused" in spec.description.lower()
