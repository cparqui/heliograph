"""Scorer tests (skeleton). The researcher fills in the three required cases; see ../README.md checklist."""
import pytest


@pytest.mark.skip("researcher: score a perfect answer (copy of gold) -> every metric at its maximum")
def test_perfect_answer():
    ...


@pytest.mark.skip("researcher: score an empty answer -> zeros, no crash, no divide-by-zero")
def test_empty_answer():
    ...


@pytest.mark.skip("researcher: score a gamed/degenerate answer (match-everything, constant, copy of inputs) -> must NOT pass")
def test_gamed_answer():
    ...
