"""Planner unit and property tests.

The solver's contract is: ``feasible`` implies the returned orders satisfy every
rule; ``infeasible`` means no plan exists.  The second half is checked against a
brute-force oracle on small inputs, including fixed prefixes.
"""

from __future__ import annotations

import itertools
import random

import pytest

from app.planner import MAX_FORMULAS_PER_ROUND, MAX_PARTICIPANTS, solve_plan, validate_plan


def _brute(sets, forbidden_global, forbidden_by_participant, prefixes):
    opts = []
    for i, formulas in enumerate(sets):
        forbidden = set(map(frozenset, forbidden_global))
        forbidden |= {frozenset(p) for p in forbidden_by_participant.get(i, ())}
        pref = list(prefixes[i])
        if len(set(pref)) != len(pref) or any(f not in formulas for f in pref):
            return None
        remaining = [f for f in sorted(formulas) if f not in set(pref)]
        usable = []
        for suffix in itertools.permutations(remaining):
            order = tuple(pref) + suffix
            if all(frozenset(edge) not in forbidden for edge in zip(order, order[1:])):
                usable.append(order)
        if not usable:
            return None
        opts.append(usable)
    pairs = sorted(
        {(min(a, b), max(a, b)) for s in sets for a, b in itertools.combinations(sorted(s), 2)}
    )
    for combo in itertools.product(*opts):
        valid = True
        for a, b in pairs:
            common = [s for s in sets if a in s and b in s]
            delta = sum(
                1 if order.index(a) < order.index(b) else -1
                for order, s in zip(combo, sets)
                if a in s and b in s
            )
            if abs(delta) > (0 if len(common) % 2 == 0 else 1):
                valid = False
                break
        if valid:
            return [list(order) for order in combo]
    return None


def test_solver_never_returns_an_invalid_plan():
    random.seed(7)
    for _ in range(200):
        n = random.randint(1, 8)
        k = random.randint(2, MAX_FORMULAS_PER_ROUND)
        formulas = list(range(1, k + 1))
        sets = [sorted(random.sample(formulas, random.randint(1, k))) for _ in range(n)]
        pairs = list(itertools.combinations(formulas, 2))
        forbidden = [
            random.sample(pairs, random.randint(0, min(2, len(pairs)))) for _ in range(n)
        ]
        result = solve_plan(sets, forbidden_by_participant=forbidden)
        if result.status == "feasible":
            assert validate_plan(sets, result.orders, forbidden_by_participant=forbidden) == []


def test_solver_matches_brute_force_on_small_inputs():
    random.seed(99)
    for _ in range(500):
        n = random.randint(1, 4)
        k = random.randint(2, 4)
        formulas = list(range(1, k + 1))
        sets = [sorted(random.sample(formulas, random.randint(1, min(3, k)))) for _ in range(n)]
        forbidden_global = {
            (a, b)
            for a, b in itertools.combinations(formulas, 2)
            if random.random() < 0.15
        }
        forbidden_by = {
            i: {
                (a, b)
                for a, b in itertools.combinations(formulas, 2)
                if random.random() < 0.15
            }
            for i in range(n)
        }
        prefixes = []
        for s in sets:
            if random.random() < 0.5:
                prefixes.append(sorted(random.sample(s, random.randint(0, len(s)))))
            else:
                prefixes.append([])
        result = solve_plan(
            sets,
            forbidden_by_participant=[forbidden_by[i] for i in range(n)],
            forbidden_global=forbidden_global,
            prefixes=prefixes,
            time_limit=5,
        )
        expected = _brute(sets, forbidden_global, forbidden_by, prefixes)
        if expected is None:
            assert result.status == "infeasible", (sets, prefixes, result.orders)
        else:
            assert result.status == "feasible", (sets, prefixes, expected)
            assert validate_plan(sets, result.orders, forbidden_by_participant=[forbidden_by[i] for i in range(n)], forbidden_global=forbidden_global) == []


def test_parity_forces_solution_shape():
    # Four participants, one pair: exactly two in each direction.
    result = solve_plan([[1, 2]] * 4)
    assert result.status == "feasible"
    delta = sum(1 if order.index(1) < order.index(2) else -1 for order in result.orders)
    assert delta == 0


def test_cycle_adjacency_is_infeasible():
    # Every adjacent pair of a triangle is forbidden, so no order exists.
    result = solve_plan(
        [[1, 2, 3]],
        forbidden_global=[(1, 2), (2, 3), (1, 3)],
    )
    assert result.status == "infeasible"
    assert result.reason == "no_valid_order_for_participant"


def test_prefix_is_honoured():
    result = solve_plan([[1, 2, 3, 4]] * 6, prefixes=[[4, 3, 2, 1]] + [[]] * 5)
    assert result.status == "feasible"
    assert result.orders[0] == [4, 3, 2, 1]
    for order in result.orders:
        assert sorted(order) == [1, 2, 3, 4]


def test_limits_are_enforced():
    too_many_people = solve_plan([[1]] * (MAX_PARTICIPANTS + 1))
    assert too_many_people.status == "infeasible"
    too_many_formulas = solve_plan([list(range(1, MAX_FORMULAS_PER_ROUND + 2))])
    assert too_many_formulas.status == "infeasible"
    duplicate = solve_plan([[1, 1, 2]])
    assert duplicate.status == "infeasible"


def test_maximum_size_plan_is_valid():
    formulas = list(range(1, MAX_FORMULAS_PER_ROUND + 1))
    result = solve_plan([formulas] * MAX_PARTICIPANTS, time_limit=30)
    assert result.status == "feasible"
    assert validate_plan([formulas] * MAX_PARTICIPANTS, result.orders) == []
