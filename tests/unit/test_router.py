"""Unit tests for backend.services.router.classify() — the dumb keyword
classifier. Pins down the two examples from the Phase 2A2 brief
verbatim: "salom" -> Gemini, no question; a coding question -> Claude
suggested, with a readable reason.
"""

from __future__ import annotations

from backend.services.router import DEFAULT_PROVIDER, SUGGESTED_PROVIDER, classify


class TestDefaultPath:
    def test_plain_greeting_stays_on_gemini_with_no_reason(self) -> None:
        decision = classify("salom")

        assert decision.provider == DEFAULT_PROVIDER
        assert decision.reason is None

    def test_ordinary_conversation_stays_on_gemini(self) -> None:
        decision = classify("What's a good recipe for plov?")

        assert decision.provider == DEFAULT_PROVIDER
        assert decision.reason is None


class TestCodingSuggestion:
    def test_explain_this_function_suggests_claude(self) -> None:
        decision = classify("explain this function to me")

        assert decision.provider == SUGGESTED_PROVIDER
        assert decision.reason is not None

    def test_reason_is_human_readable_and_names_the_match(self) -> None:
        decision = classify("I have a bug in this function")

        assert decision.reason is not None
        assert "bug" in decision.reason
        assert "function" in decision.reason

    def test_uzbek_coding_keyword_suggests_claude(self) -> None:
        decision = classify("bu kodda xato bor")

        assert decision.provider == SUGGESTED_PROVIDER

    def test_case_insensitive(self) -> None:
        decision = classify("HELP ME DEBUG THIS")

        assert decision.provider == SUGGESTED_PROVIDER

    def test_reason_caps_at_three_matched_keywords(self) -> None:
        decision = classify("bug error exception traceback syntax variable")

        assert decision.reason is not None
        assert decision.reason.count(",") <= 2  # at most 3 items shown


class TestRouterDoesNotCallProviders:
    def test_classify_module_has_no_provider_calling_surface(self) -> None:
        """The router only classifies -- it must not import or call
        anything from backend/providers/ (MODEL_PROVIDER.md §19:
        "Agents never call providers directly," applied one layer up).
        """
        import ast
        from pathlib import Path

        source = Path("backend/services/router.py").read_text()
        tree = ast.parse(source)
        imported_modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        assert not any(m.startswith("backend.providers") for m in imported_modules)
