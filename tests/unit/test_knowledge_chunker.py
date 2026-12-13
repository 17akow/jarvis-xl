"""Pure-function tests for ``backend/knowledge/chunker.py`` (Phase 4, Task 0's
pipeline design): frontmatter extraction, link cleaning, heading-bounded
section splitting, fenced-code-block atomicity, and the target-size +
overlap + min-chunk-merge chunking numbers.
"""

from __future__ import annotations

import pytest

from backend.knowledge.chunker import (
    CHUNK_OVERLAP_CHARS,
    MIN_CHUNK_CHARS,
    TARGET_CHUNK_CHARS,
    chunk_document,
    clean_markdown,
    parse_frontmatter,
)


class TestParseFrontmatter:
    def test_extracts_title_and_inline_tags(self) -> None:
        raw = (
            "---\n"
            "title: Deployment Guide\n"
            "tags: [ops, deploy]\n"
            "---\n"
            "# Body\n"
            "content here\n"
        )
        meta, body = parse_frontmatter(raw)
        assert meta["title"] == "Deployment Guide"
        assert meta["tags"] == ["ops", "deploy"]
        assert "title:" not in body
        assert body.strip().startswith("# Body")

    def test_extracts_yaml_list_style_tags(self) -> None:
        raw = "---\ntitle: X\ntags:\n  - ops\n  - deploy\n---\nbody\n"
        meta, _ = parse_frontmatter(raw)
        assert meta["tags"] == ["ops", "deploy"]

    def test_a_document_with_no_frontmatter_is_returned_unchanged(self) -> None:
        raw = "# Just a heading\nsome text\n"
        meta, body = parse_frontmatter(raw)
        assert meta == {}
        assert body == raw


class TestCleanMarkdown:
    def test_link_syntax_reduces_to_visible_text(self) -> None:
        text = "See [the docs](https://example.com/docs) for more."
        assert clean_markdown(text) == "See the docs for more."

    def test_image_syntax_reduces_to_alt_text(self) -> None:
        text = "![a diagram](https://example.com/diagram.png)"
        assert clean_markdown(text) == "a diagram"

    def test_code_fences_and_emphasis_are_untouched(self) -> None:
        text = "**bold** and `code` and\n```python\nprint('[x](y)')\n```"
        cleaned = clean_markdown(text)
        assert "**bold**" in cleaned
        assert "`code`" in cleaned
        assert "print('[x](y)')" in cleaned  # a link-shaped string INSIDE a fence is untouched

    def test_excess_blank_lines_collapse(self) -> None:
        assert clean_markdown("a\n\n\n\n\nb") == "a\n\nb"


class TestChunkDocumentSections:
    def test_splits_on_heading_boundaries(self) -> None:
        body = "# One\npara one\n# Two\npara two\n"
        chunks = chunk_document(body)
        sections = [c.section for c in chunks]
        assert sections == ["One", "Two"]

    def test_a_document_with_no_headings_is_one_section(self) -> None:
        chunks = chunk_document("just some text\nmore text\n")
        assert len(chunks) == 1
        assert chunks[0].section is None

    def test_chunk_index_is_sequential_from_zero(self) -> None:
        body = "# One\n" + ("word " * 300) + "\n# Two\n" + ("word " * 300)
        chunks = chunk_document(body)
        assert [c.index for c in chunks] == list(range(len(chunks)))

    def test_a_fenced_code_block_is_never_split(self) -> None:
        code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(60)) + "\n```"
        body = f"# Section\nintro paragraph\n\n{code}\n\nafter paragraph"
        chunks = chunk_document(body)
        combined = "\n\n".join(c.text for c in chunks)
        assert code in combined, "the fenced block must appear intact somewhere in the output"


class TestChunkSizing:
    def test_a_short_section_is_a_single_chunk(self) -> None:
        body = "# Section\nA short paragraph well under the target size."
        chunks = chunk_document(body)
        assert len(chunks) == 1

    def test_a_long_section_splits_at_roughly_the_target_size(self) -> None:
        paragraphs = [
            f"Paragraph number {i} with some filler words to add length." for i in range(40)
        ]
        body = "# Long Section\n\n" + "\n\n".join(paragraphs)
        chunks = chunk_document(body)
        assert len(chunks) > 1
        # Every chunk but possibly the last stays close to the target size —
        # allow the overlap carry-over as headroom, never wildly over.
        for chunk in chunks[:-1]:
            assert len(chunk.text) <= TARGET_CHUNK_CHARS + CHUNK_OVERLAP_CHARS + 50

    def test_consecutive_chunks_share_overlap_context(self) -> None:
        paragraphs = [f"Paragraph {i}: " + ("x" * 100) for i in range(20)]
        body = "# Section\n\n" + "\n\n".join(paragraphs)
        chunks = chunk_document(body)
        assert len(chunks) > 1
        # The tail of one chunk reappears at the head of the next (the
        # overlap carry described in the module docstring's numbers).
        first_tail = chunks[0].text[-CHUNK_OVERLAP_CHARS:]
        assert first_tail[:20] in chunks[1].text

    def test_a_short_trailing_fragment_is_merged_not_left_standalone(self) -> None:
        # A section long enough to split multiple times, ending in a
        # deliberately tiny final paragraph — it must not survive as its
        # own near-empty chunk.
        paragraphs = [
            f"Paragraph number {i} with some filler words to add length." for i in range(20)
        ]
        body = "# Section\n\n" + "\n\n".join(paragraphs) + "\n\ntiny"
        chunks = chunk_document(body)
        assert all(len(c.text) >= MIN_CHUNK_CHARS for c in chunks)


class TestChunksMustSaySomething:
    """A chunk that is only navigation costs a context slot and answers
    nothing.

    Measured on the owner's real vault before this filter existed: 222 of
    481 indexed chunks — 46% — were "## Related" lists of wikilinks, because
    a densely interlinked vault puts one under every note.
    """

    def test_a_related_list_of_wikilinks_is_not_indexed(self) -> None:
        body = (
            "# Freelancer\n\nFreelancing is a current professional direction.\n\n"
            "## Related\n\n- [[05-Career/Freelance 2022 Present]]\n"
            "- [[07-Goals/Continue Freelancing]]\n- [[01-Identity/Alex]]\n"
        )
        sections = [c.section for c in chunk_document(clean_markdown(body))]
        assert sections == ["Freelancer"], "the Related link list should not become a chunk"

    def test_a_short_real_sentence_survives(self) -> None:
        """The bar is 'almost nothing left', not 'a paragraph' — dropping
        something that had content is the worse error."""
        chunks = chunk_document(clean_markdown("# X\n\nAlex lives in Samarkand.\n"))
        assert [c.text for c in chunks] == ["Alex lives in Samarkand."]

    def test_even_a_two_word_paragraph_survives(self) -> None:
        """A stricter bar was tried and an existing test caught it dropping
        this. Erring high throws away content, which is the worse mistake."""
        assert [c.text for c in chunk_document("# One\npara one\n")] == ["para one"]

    def test_prose_mixed_with_links_survives(self) -> None:
        """Links inside a sentence are content — only a bare list is not."""
        body = "# Python\n\nUsed across [[Full Stack Development]] and [[AI Engineering]] daily.\n"
        chunks = chunk_document(clean_markdown(body))
        assert len(chunks) == 1
        assert "[[Full Stack Development]]" in chunks[0].text

    @pytest.mark.parametrize(
        "noise",
        [
            "- [[A]]\n- [[B]]\n- [[C]]",
            "| --- | --- |",
            "[[One]] [[Two]] [[Three]] [[Four]] [[Five]]",
        ],
    )
    def test_navigation_and_empty_scaffolding_are_dropped(self, noise: str) -> None:
        assert chunk_document(clean_markdown(f"# H\n\n{noise}\n")) == []

    def test_a_document_that_is_only_links_yields_no_chunks_at_all(self) -> None:
        """Rather than one useless chunk. An index entry with nothing in it
        is worse than no entry: it can still be retrieved."""
        body = "# Index\n\n- [[A]]\n- [[B]]\n\n## More\n\n- [[C]]\n"
        assert chunk_document(clean_markdown(body)) == []
