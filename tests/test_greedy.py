from glen_opt.server import check, solve

# Project areas: a overlaps b and c; b and c do not overlap each other.
# Greedy (the ForSys rule) takes a, the best single area; the optimum is b + c.
AREAS = {
    "sets": {"A": ["a", "b", "c"], "E": [["a", "b"], ["a", "c"]]},
    "params": {"score": {"index": "A", "values": {"a": 3, "b": 2, "c": 2}}},
    "variables": {"x": {"index": "A", "type": "binary"}},
    "objective": {"sense": "max", "expr": "sum(score[a] * x[a] for a in A)"},
    "constraints": {"apart": {"expr": "x[p] + x[q] <= 1", "for": "p, q in E"}},
}


def test_greedy_takes_best_first():
    r = solve(AREAS, solver="greedy")
    assert r["status"] == "feasible" and r["solver"] == "greedy"
    assert r["objective"] == 3
    assert r["variables"] == {"x": {"a": 1}}
    assert r["bound"] >= 4 and r["gap"] > 0
    assert "not prove optimality" in r["note"]


def test_highs_is_default_for_ilp():
    r = solve(AREAS)
    assert r["solver"] == "highs" and r["status"] == "optimal" and r["objective"] == 4


def test_greedy_listed_for_ilp():
    assert check(AREAS)["solvers"] == ["highs", "greedy"]


def test_greedy_optimal_when_bound_met():
    spec = {**AREAS, "constraints": {}}
    r = solve(spec, solver="greedy")
    assert r["status"] == "optimal" and r["objective"] == 7 and "note" not in r


def test_greedy_count_and_budget():
    spec = {
        "sets": {"A": ["a", "b", "c", "d"]},
        "params": {"score": {"index": "A", "values": {"a": 5, "b": 4, "c": 3, "d": 1}},
                   "cost": {"index": "A", "values": {"a": 4, "b": 4, "c": 1, "d": 1}}},
        "variables": {"x": {"index": "A", "type": "binary"}},
        "objective": {"sense": "max", "expr": "sum(score[a] * x[a] for a in A)"},
        "constraints": {"budget": "sum(cost[a] * x[a] for a in A) <= 6", "count": "sum(x[a] for a in A) <= 2"},
    }
    r = solve(spec, solver="greedy")
    # a (cost 4) fits, b would exceed the budget, c fits and fills the count.
    assert r["variables"] == {"x": {"a": 1, "c": 1}} and r["objective"] == 8


def test_greedy_rejects_non_packing():
    cases = [
        {**AREAS, "objective": {"sense": "min", "expr": "sum(score[a] * x[a] for a in A)"}},
        {**AREAS, "constraints": {"cover": "sum(x[a] for a in A) >= 1"}},
        {**AREAS, "variables": {"x": {"index": "A", "type": "integer", "ub": 3}}},
    ]
    for spec in cases:
        r = solve(spec, solver="greedy")
        assert r["status"] == "error" and "packing" in r["solver_message"]


def test_greedy_gap_is_stated_as_worst_case():
    r = solve(AREAS, solver="greedy")
    assert "at most" in r["message"] and "below" in r["message"]
    assert "worst case" in r["message"] and "solver 'highs'" in r["message"]
