"""plan_projects with shape='grown': areas grown best-first from each seed (the Patchmax idea)."""

import duckdb
import pytest

from glen_opt.server import plan_projects_sync

CENTER = "h3_latlng_to_cell(39.5, -120.8, 8)"
FAR = f"h3_grid_ring({CENTER}, 4)[1]"
# 61 res-8 units (center and 4 rings). Score 5 along the straight line of cells from the center to
# one edge cell (5 units), 1 elsewhere.
UNITS = (f"SELECT cell, CASE WHEN list_contains(h3_grid_path_cells({CENTER}, {FAR}), cell) "
         f"THEN 5.0 ELSE 1.0 END AS score FROM (SELECT unnest(h3_grid_disk({CENTER}, 4)) AS cell)")


def _sql(q):
    con = duckdb.connect()
    con.execute("INSTALL h3 FROM community; LOAD h3")
    return con.execute(q).fetchall()


def _connected(cells):
    cells = set(cells)
    nbrs = {c: {r[0] for r in _sql(f"SELECT unnest(h3_grid_disk('{c}'::VARCHAR, 1))")} for c in cells}
    nbrs = {c: {n for n in v if n in cells} for c, v in nbrs.items()}
    seen, todo = set(), [next(iter(cells))]
    while todo:
        c = todo.pop()
        if c not in seen:
            seen.add(c)
            todo.extend(nbrs[c] - seen)
    return seen == cells


def test_grown_area_follows_high_scores():
    r = plan_projects_sync(UNITS, n=1, shape="grown", area_units=5)
    assert r["ok"], r
    line = {row[0] for row in _sql(
        f"SELECT h3_h3_to_string(unnest(h3_grid_path_cells({CENTER}, {FAR})))")}
    best = r["greedy"]["projects"][0]
    assert set(best["cells"]) == line and best["units"] == 5 and best["score"] == 25
    assert "cells" in r["draw"]


def test_grown_areas_are_connected_and_disjoint():
    r = plan_projects_sync(UNITS, n=6, k=1, shape="grown", method="compare")  # area_units defaults to 7
    c = r["candidates"]
    assert c["shape"] == "grown" and c["area_units_limit"] == 7 and c["units_per_area"] == [7, 7]
    # Different seeds can grow the same area; it is kept once.
    assert c["candidates"] + c["duplicate_areas"] + c["seeds_stopped_short"] == c["eligible_units"]
    for method in ("greedy", "highs"):
        areas = [p["cells"] for p in r[method]["projects"]]
        assert all(len(a) == 7 and _connected(a) for a in areas)
        flat = [x for a in areas for x in a]
        assert len(flat) == len(set(flat)), f"{method} chose overlapping areas"
    assert r["comparison"]["best_total"] >= r["comparison"]["greedy_total"]


def test_compactness_keeps_areas_round():
    # Without it, the best area follows the line of high scores (above). With a strong weight a far
    # unit is never worth a near one: an area is its seed's 1-ring where the grid holds one, and on
    # the grid's edge it takes the nearest units it can.
    loose = plan_projects_sync(UNITS, n=3, shape="grown", area_units=7, compactness=0)
    tight = plan_projects_sync(UNITS, n=3, shape="grown", area_units=7, compactness=10)
    assert tight["candidates"]["compactness"] == 10 and loose["candidates"]["compactness"] == 0
    for p in tight["greedy"]["projects"]:
        d = sorted(r[0] for r in _sql(f"SELECT h3_grid_distance('{p['seed']}'::VARCHAR, c) FROM unnest({p['cells']}) t(c)"))
        inside = _sql(f"SELECT h3_grid_distance('{p['seed']}'::VARCHAR, h3_h3_to_string({CENTER}))")[0][0] <= 3
        assert d == ([0] + [1] * 6 if inside else [0, 1, 1, 1, 1, 2, 2])
    best = loose["greedy"]["projects"][0]
    ring = {row[0] for row in _sql(f"SELECT unnest(h3_grid_disk('{best['seed']}'::VARCHAR, 1))")}
    assert set(best["cells"]) != ring  # the loose area follows the line
    assert best["score"] > tight["greedy"]["projects"][0]["score"]


def test_compactness_defaults_to_half():
    a = plan_projects_sync(UNITS, n=4, k=1, shape="grown")
    b = plan_projects_sync(UNITS, n=4, k=1, shape="grown", compactness=0.5)
    assert a["candidates"]["compactness"] == 0.5 and a["greedy"]["projects"] == b["greedy"]["projects"]
    assert "compactness" not in plan_projects_sync(UNITS, n=2, k=1)["candidates"]  # rings have none


def test_max_acres_and_max_cost():
    acres = plan_projects_sync(UNITS, n=3, shape="grown", max_acres=700)
    # A res-8 cell is about 182 acres, so 3 fit under 700.
    assert all(p["acres"] <= 700 and p["units"] == 3 for p in acres["greedy"]["projects"])
    costed = f"SELECT cell, score, 2.0 AS cost FROM ({UNITS})"
    r = plan_projects_sync(costed, n=3, shape="grown", area_units=10, max_cost=8)
    assert all(p["units"] == 4 and p["cost"] == 8 for p in r["greedy"]["projects"])


def test_seeds_that_cannot_reach_the_limit_are_dropped():
    # Eligible: only the center and its 6 neighbours, so no area can reach 8 units.
    sql = f"SELECT cell, score, h3_grid_distance(cell, {CENTER}) <= 1 AS eligible FROM ({UNITS})"
    r = plan_projects_sync(sql, n=2, shape="grown", area_units=8)
    assert r["ok"] and r["candidates"]["candidates"] == 0 and r["candidates"]["seeds_stopped_short"] == 7
    assert "area_units" in r["message"]
    r = plan_projects_sync(sql, n=2, shape="grown", area_units=7)
    assert r["candidates"]["candidates"] == 1 and r["candidates"]["duplicate_areas"] == 6


@pytest.mark.parametrize("kwargs, fragment", [
    ({"shape": "blob"}, "shape must be"),
    ({"area_units": 5}, "only to shape='grown'"),
    ({"shape": "grown", "area_units": 0}, "area_units must be"),
    ({"shape": "grown", "max_acres": -1}, "max_acres must be"),
    ({"shape": "grown", "max_cost": 3}, "needs a 'cost' column"),
    ({"compactness": 1}, "only to shape='grown'"),
    ({"shape": "grown", "compactness": 11}, "compactness must be"),
    ({"shape": "grown", "compactness": -1}, "compactness must be"),
])
def test_grown_errors(kwargs, fragment):
    r = plan_projects_sync(UNITS, **{"n": 2, **kwargs})
    assert not r["ok"] and fragment in r["errors"][0]["message"], r


def test_null_cost_counts_as_zero():
    sql = f"SELECT cell, score, CASE WHEN score > 1 THEN NULL ELSE 1.0 END AS cost FROM ({UNITS})"
    r = plan_projects_sync(sql, n=1, shape="grown", area_units=5, max_cost=10)
    assert r["ok"], r
    assert r["greedy"]["projects"][0]["score"] == 25 and r["greedy"]["projects"][0]["cost"] == 0
