"""Paired phrases share one ending; they were missed and good hotels lost their sentence (28 Dec re-check)."""
import time

import pytest

from gfcore.keywords import KW


@pytest.mark.parametrize("t", [
    "Ofrecemos Desayunos libres de Gluten", "vegane sowie gluten- und laktosefreie Varianten", "(e.g., gluten- free, dairy-free food)",
    "gluten- and lactose-free", "glutén- és laktózmentes ételek", "gluten- en lactosevrij brood", "gluten- og laktosefri", "GLUTEN & LACTOSE FREE",
    "gluten/lactose free", "bez glutenu", "utan gluten", "gluten-, laktose- und eifrei", "dieetwensen, zoals glutenallergie", "Gäste mit Glutenunverträglichkeit",
])
def test_pairs_match(t):
    assert KW.search(t)


@pytest.mark.parametrize("t", ["Enthält Gluten und Milch.", "contains gluten and milk", "Allergens: gluten, egg, milk", "gluten and dairy", "Glutenhaltiges Getreide"])
def test_allergen_lists_do_not_match(t):
    assert not KW.search(t)


def test_no_slow_backtracking():
    t0 = time.time()
    KW.search("gluten and " + "word " * 20000)
    KW.search(("gluten, milk, egg, nuts " * 4000))
    assert time.time() - t0 < 1.5
