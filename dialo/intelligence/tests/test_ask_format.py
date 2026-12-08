"""Answers are asked for in Markdown with one list item per line, so they render as real lists."""
from dialo_intel.ask import SYSTEM, answer_schema


def test_answers_are_asked_for_as_markdown_with_one_item_per_line():
    assert "Markdown" in SYSTEM and "own line" in SYSTEM
    described = answer_schema()["properties"]["answer"]["description"]
    assert "own line" in described and "blank line" in described
