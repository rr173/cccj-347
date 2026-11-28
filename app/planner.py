"""Plan solver for a tasting round.

The plan assigns, for every participant, a permutation of the formulas in that
participant's set.  It must satisfy:

* every formula in the set is smelled exactly once;
* no forbidden pair is adjacent (the forbidden list may contain round-wide and
  participant-specific pairs);
* for every pair of formulas that occurs in at least one participant's set,
  the number of participants smelling a before b and the number smelling b
  before a differ by at most one.

The difference can only be 0 (even number of common participants) or 1 (odd
number), so the right-hand side is fixed by parity.

The search is a complete depth-first search with forward checking, most
constrained variable ordering, and a failure memo.  It returns ``feasible`` /
``infeasible``; ``infeasible`` therefore means that the search space was
exhausted and no plan exists.  ``unknown`` is only returned when the time limit
is reached, and callers report that separately from a proof of infeasibility.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from itertools import combinations, permutations
from typing import Iterable, Sequence

MAX_PARTICIPANTS = 12
MAX_FORMULAS_PER_ROUND = 6


@dataclass
class PlanResult:
    status: str  # feasible | infeasible | unknown
    orders: list[list[int]] | None = None
    reason: str | None = None
    participant_index: int | None = None
    nodes: int = 0
    elapsed: float = 0.0
    failures: list[dict] = field(default_factory=list)


def _canonical_pair(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


def _participant_options(
    formula_set: Sequence[int],
    prefix: Sequence[int],
    forbidden: set[tuple[int, int]],
    pair_index: dict[tuple[int, int], int],
) -> list[tuple[tuple[int, ...], tuple[tuple[int, int], ...]]]:
    """Return (order, signs) candidates for one participant.

    ``signs`` contains ``(pair_index, +1/-1)`` for every pair of formulas in
    the participant's set.  The sign is +1 when the first formula is smelled
    before the second one, and -1 otherwise.
    """

    fs = sorted(formula_set)
    pref = list(prefix)
    if len(set(pref)) != len(pref) or any(f not in formula_set for f in pref):
        return []
    remaining = [f for f in fs if f not in set(pref)]
    suffixes = [tuple(remaining)] if not remaining else permutations(remaining)
    out: list[tuple[tuple[int, ...], tuple[tuple[int, int], ...]]] = []
    pairs = list(combinations(fs, 2))
    for suffix in suffixes:
        order = tuple(pref) + tuple(suffix)
        bad = False
        for a, b in zip(order, order[1:]):
            if _canonical_pair(a, b) in forbidden:
                bad = True
                break
        if bad:
            continue
        pos = {f: i for i, f in enumerate(order)}
        signs = tuple(
            (pair_index[_canonical_pair(a, b)], 1 if pos[a] < pos[b] else -1)
            for a, b in pairs
        )
        out.append((order, signs))
    return out


def solve_plan(
    participant_sets: Sequence[Sequence[int]],
    forbidden_by_participant: Sequence[Iterable[tuple[int, int]]] | None = None,
    forbidden_global: Iterable[tuple[int, int]] = (),
    prefixes: Sequence[Sequence[int]] | None = None,
    time_limit: float = 20.0,
) -> PlanResult:
    """Find a valid full-round plan.

    ``prefixes[i]`` fixes the already-delivered prefix for participant ``i``;
    the solver only permutes the remaining formulas.  Adjacency is checked
    across the prefix/suffix boundary and balance is evaluated over the full
    order.
    """

    start = time.monotonic()
    n = len(participant_sets)
    if n > MAX_PARTICIPANTS:
        return PlanResult(status="infeasible", reason="too_many_participants")
    if not n:
        return PlanResult(status="infeasible", reason="no_participants")

    forbidden_by_participant = forbidden_by_participant or [()] * n
    if len(forbidden_by_participant) != n:
        return PlanResult(status="infeasible", reason="bad_forbidden_input")
    prefixes = prefixes or [[] for _ in range(n)]
    if len(prefixes) != n:
        return PlanResult(status="infeasible", reason="bad_prefix_input")

    global_forbidden = {_canonical_pair(a, b) for a, b in forbidden_global}
    forb: list[set[tuple[int, int]]] = []
    for i in range(n):
        local = {_canonical_pair(a, b) for a, b in forbidden_by_participant[i]}
        forb.append(global_forbidden | local)

    fsets: list[list[int]] = []
    for s in participant_sets:
        fs = sorted(set(s))
        if not fs or len(fs) != len(list(s)):
            return PlanResult(status="infeasible", reason="duplicate_formula_in_set")
        if len(fs) > MAX_FORMULAS_PER_ROUND:
            return PlanResult(status="infeasible", reason="too_many_formulas_for_participant")
        fsets.append(fs)
    round_formulas = sorted({f for s in fsets for f in s})
    if len(round_formulas) > MAX_FORMULAS_PER_ROUND:
        return PlanResult(status="infeasible", reason="too_many_formulas_in_round")

    all_pairs = sorted(
        {
            _canonical_pair(a, b)
            for s in fsets
            for a, b in combinations(s, 2)
        }
    )
    pair_index = {p: i for i, p in enumerate(all_pairs)}
    totals = [0] * len(all_pairs)
    for s in fsets:
        ss = set(s)
        for idx, (a, b) in enumerate(all_pairs):
            if a in ss and b in ss:
                totals[idx] += 1
    allowed: list[tuple[int, int]] = [
        (0, 0) if t % 2 == 0 else (-1, 1) for t in totals
    ]
    centers = [(lo + hi) / 2.0 for lo, hi in allowed]

    options: list[list[tuple[tuple[int, ...], tuple[tuple[int, int], ...]]]] = []
    for i, s in enumerate(fsets):
        opts = _participant_options(s, prefixes[i], forb[i], pair_index)
        if not opts:
            return PlanResult(
                status="infeasible",
                reason="no_valid_order_for_participant",
                participant_index=i,
                elapsed=time.monotonic() - start,
            )
        options.append(opts)

    # Global reversal symmetry: reversing every participant order negates every
    # pair sum and leaves the allowed intervals (symmetric around zero)
    # unchanged.  This is only a real symmetry when no participant has a fixed
    # prefix; a prefix pins one participant's orientation and breaks it.  Fix
    # one participant's orientation to cut the search roughly in half.
    if not any(prefixes):
        for i, s in enumerate(fsets):
            if len(s) >= 2 and not prefixes[i]:
                fixed = [o for o in options[i] if o[0][0] < o[0][-1]]
                if fixed:
                    options[i] = fixed
                break

    assigned: list[tuple[int, ...] | None] = [None] * n
    sums = [0] * len(all_pairs)
    nodes = 0
    failed: set[tuple[int, tuple[int, ...]]] = set()
    deadline = start + max(0.05, time_limit)
    timed_out = False

    # Per-participant sign domains for every pair in the participant's set.
    # ``min_sign[i][pi]`` / ``max_sign[i][pi]`` bound the contribution that
    # participant can still make.  Prefixes often pin these to a single sign,
    # which makes the forward check far stronger than a plain +/-1 range.
    sign_min: list[dict[int, int]] = []
    sign_max: list[dict[int, int]] = []
    for i, opts in enumerate(options):
        lo_by_pair: dict[int, int] = {}
        hi_by_pair: dict[int, int] = {}
        for _order, signs in opts:
            for pi, sign in signs:
                if pi not in lo_by_pair:
                    lo_by_pair[pi] = sign
                    hi_by_pair[pi] = sign
                else:
                    if sign < lo_by_pair[pi]:
                        lo_by_pair[pi] = sign
                    if sign > hi_by_pair[pi]:
                        hi_by_pair[pi] = sign
        sign_min.append(lo_by_pair)
        sign_max.append(hi_by_pair)
    rem_min = [0] * len(all_pairs)
    rem_max = [0] * len(all_pairs)
    for i in range(n):
        for pi, v in sign_min[i].items():
            rem_min[pi] += v
            rem_max[pi] += sign_max[i][pi]

    def candidate_feasible(
        i: int, opt: tuple[tuple[int, ...], tuple[tuple[int, int], ...]]
    ) -> bool:
        for pi, sign in opt[1]:
            s = sums[pi] + sign
            r_lo = rem_min[pi] - sign_min[i][pi]
            r_hi = rem_max[pi] - sign_max[i][pi]
            lo, hi = allowed[pi]
            if s + r_lo > hi or s + r_hi < lo:
                return False
        return True

    def candidate_score(opt: tuple[tuple[int, ...], tuple[tuple[int, int], ...]]) -> float:
        score = 0.0
        for pi, sign in opt[1]:
            score -= abs(sums[pi] + sign - centers[pi])
        return score

    def dfs(depth: int, mask: int) -> bool:
        nonlocal nodes, timed_out
        nodes += 1
        if nodes % 4096 == 0 and time.monotonic() > deadline:
            timed_out = True
            return False
        if depth == n:
            return True

        key = (mask, tuple(sums))
        if key in failed:
            return False

        best = -1
        best_opts: list[tuple[tuple[int, ...], tuple[tuple[int, int], ...]]] = []
        for i in range(n):
            if assigned[i] is not None:
                continue
            feasible_now = [o for o in options[i] if candidate_feasible(i, o)]
            if not feasible_now:
                failed.add(key)
                return False
            if best < 0 or len(feasible_now) < len(best_opts):
                best = i
                best_opts = feasible_now

        i = best
        ordered = sorted(best_opts, key=lambda o: (-candidate_score(o), o[0]))
        for opt in ordered:
            order, signs = opt
            assigned[i] = order
            mask2 = mask | (1 << i)
            for pi, sign in signs:
                sums[pi] += sign
                rem_min[pi] -= sign_min[i][pi]
                rem_max[pi] -= sign_max[i][pi]
            if dfs(depth + 1, mask2):
                return True
            for pi, sign in signs:
                rem_min[pi] += sign_min[i][pi]
                rem_max[pi] += sign_max[i][pi]
                sums[pi] -= sign
            assigned[i] = None
            if timed_out:
                return False

        failed.add(key)
        if len(failed) > 500_000:
            # Bound memory on pathological inputs; completeness is unaffected,
            # only repeated-work elimination is dropped.
            failed.clear()
        return False

    ok = dfs(0, 0)
    elapsed = time.monotonic() - start
    if ok:
        return PlanResult(
            status="feasible",
            orders=[list(o) for o in assigned if o is not None],
            nodes=nodes,
            elapsed=elapsed,
        )
    if timed_out:
        return PlanResult(
            status="unknown", reason="time_limit", nodes=nodes, elapsed=elapsed
        )
    return PlanResult(
        status="infeasible",
        reason="constraints_unsatisfiable",
        nodes=nodes,
        elapsed=elapsed,
    )


def validate_plan(
    participant_sets: Sequence[Sequence[int]],
    orders: Sequence[Sequence[int]],
    forbidden_by_participant: Sequence[Iterable[tuple[int, int]]] | None = None,
    forbidden_global: Iterable[tuple[int, int]] = (),
) -> list[dict]:
    """Return a list of violations for a concrete full plan (empty = valid)."""

    issues: list[dict] = []
    n = len(participant_sets)
    if len(orders) != n:
        return [{"type": "participant_count"}]
    forbidden_by_participant = forbidden_by_participant or [()] * n
    global_forbidden = {_canonical_pair(a, b) for a, b in forbidden_global}
    forb = [
        global_forbidden | {_canonical_pair(a, b) for a, b in forbidden_by_participant[i]}
        for i in range(n)
    ]

    for i, (s, order) in enumerate(zip(participant_sets, orders)):
        if sorted(order) != sorted(set(s)):
            issues.append({"type": "not_a_permutation", "participant_index": i})
        for a, b in zip(order, order[1:]):
            if _canonical_pair(a, b) in forb[i]:
                issues.append(
                    {
                        "type": "forbidden_adjacency",
                        "participant_index": i,
                        "pair": list(_canonical_pair(a, b)),
                    }
                )

    # Pair balance over the whole round.
    formulas = sorted({f for s in participant_sets for f in s})
    positions = [{f: j for j, f in enumerate(order)} for order in orders]
    for a, b in combinations(formulas, 2):
        common = [i for i, s in enumerate(participant_sets) if a in s and b in s]
        if not common:
            continue
        delta = sum(1 if positions[i][a] < positions[i][b] else -1 for i in common)
        expected = 0 if len(common) % 2 == 0 else 1
        if abs(delta) > expected:
            issues.append(
                {
                    "type": "unbalanced_pair",
                    "pair": [a, b],
                    "count_before": delta,
                    "common_participants": len(common),
                }
            )
    return issues
