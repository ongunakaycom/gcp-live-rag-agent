"""Regression tests for the Groq base URL normalization.

The official ``groq`` SDK appends ``/openai/v1/chat/completions`` to
``base_url`` itself. A base URL that already ends in ``/openai/v1`` (the
``openai`` SDK convention) used to produce a doubled path and a 404.
"""

from __future__ import annotations

import pytest

import main


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.groq.com", "https://api.groq.com"),
        ("https://api.groq.com/", "https://api.groq.com"),
        ("https://api.groq.com/openai/v1", "https://api.groq.com"),
        ("https://api.groq.com/openai/v1/", "https://api.groq.com"),
        (" https://api.groq.com/openai/v1 ", "https://api.groq.com"),
        ("https://custom.example.com/api", "https://custom.example.com/api"),
        ("", "https://api.groq.com"),
    ],
)
def test_groq_api_base_never_doubles_openai_v1(raw: str, expected: str) -> None:
    base = main._groq_api_base(raw)
    assert base == expected
    assert not base.endswith("/openai/v1")


def test_active_models_do_not_use_retired_llama_ids() -> None:
    # Groq retired these from the Free/Developer plans on 2026-08-16.
    retired = {"llama-3.1-8b-instant", "llama-3.3-70b-versatile"}
    active = set(main.GROQ_ALLOWED_MODELS) | {
        main.DEFAULT_GROQ_MODEL,
        main.GROQ_FREE_TIER_MODEL,
    }
    assert active.isdisjoint(retired)
    assert main.GROQ_FREE_TIER_MODEL in main.GROQ_ALLOWED_MODELS
