import json

import pytest

from glen_opt.server import plan_projects_sync

CENTER = "h3_latlng_to_cell(39.5, -120.8, 8)"
# 61 res-8 units (center and 4 rings), all score 1, one hot unit 2 rings east of center.
UNITS = (f"SELECT cell, CASE WHEN cell = h3_grid_ring({CENTER}, 2)[1] THEN 10.0 ELSE 1.0 END AS score "
         f"FROM (SELECT unnest(h3_grid_disk({CENTER}, 4)) AS cell)")


def test_candidates_and_greedy():
    r = plan_projects_sync(UNITS, n=3, k=1)
    assert r["ok"], r
    c = r["candidates"]
    # Only units 3 or fewer steps from the center have their whole 1-ring inside the grid.
    assert c["units"] == 61 and c["eligible_units"] == 61 and c["candidates"] == 37 and c["units_per_area"] == 7
    g = r["greedy"]
    assert g["status"] in ("feasible", "optimal")
    assert len(g["projects"]) == 3
    assert g["projects"][0]["score"] == 16  # an area holding the hot unit: 10 + 6
    assert [p["rank"] for p in g["projects"]] == [1, 2, 3]
    assert "h3_grid_disk(seed, 1)" in r["draw"]


def test_compare_reports_both():
    r = plan_projects_sync(UNITS, n=5, k=1, method="compare")
    assert r["highs"]["status"] == "optimal"
    cmp = r["comparison"]
    assert cmp["best_total"] >= cmp["greedy_total"]
    assert 0 <= cmp["areas_in_both"] <= 5
    if r["greedy"]["status"] == "feasible":
        assert "comparison gives the real shortfall" in r["greedy"]["message"]


def test_string_cells_match_integer_cells():
    as_str = f"SELECT h3_h3_to_string(cell) AS cell, score FROM ({UNITS})"
    a = plan_projects_sync(UNITS, n=2, k=1)
    b = plan_projects_sync(as_str, n=2, k=1)
    assert a["greedy"]["projects"] == b["greedy"]["projects"]


def test_ineligible_unit_removes_areas():
    sql = f"SELECT cell, score, cell <> {CENTER} AS eligible FROM ({UNITS})"
    r = plan_projects_sync(sql, n=1, k=1)
    # The center and its 6 neighbours can no longer be centers of a full area.
    assert r["candidates"]["eligible_units"] == 60 and r["candidates"]["candidates"] == 30


def test_budget():
    sql = f"SELECT cell, score, 1.0 AS cost FROM ({UNITS})"
    r = plan_projects_sync(sql, n=5, k=1, budget=14)  # each area costs 7
    assert len(r["greedy"]["projects"]) == 2
    assert all(p["cost"] == 7 for p in r["greedy"]["projects"])


@pytest.mark.parametrize("sql, kwargs, fragment", [
    ("SELECT 1 AS cell", {}, "'score'"),
    (UNITS, {"budget": 5}, "needs a 'cost' column"),
    ("SELECT 1; SELECT 2", {}, "exactly one SELECT"),
    (f"SELECT unnest([{CENTER}, h3_cell_to_parent({CENTER}, 7)]) AS cell, 1.0 AS score", {}, "one resolution"),
    (UNITS, {"k": 9}, "k must be"),
    (UNITS, {"method": "best"}, "method must be"),
])
def test_errors(sql, kwargs, fragment):
    r = plan_projects_sync(sql, **{"n": 2, **kwargs})
    assert not r["ok"] and fragment in r["errors"][0]["message"], r


def test_no_candidates():
    sql = f"SELECT unnest(h3_grid_disk({CENTER}, 1)) AS cell, 1.0 AS score"
    r = plan_projects_sync(sql, n=2, k=2)
    assert r["ok"] and r["candidates"]["candidates"] == 0 and "smaller k" in r["message"]


def test_cell_column_named_by_resolution():
    as_h8 = f"SELECT cell AS h8, h3_cell_to_parent(cell, 0) AS h0, score FROM ({UNITS})"
    a = plan_projects_sync(UNITS, n=2, k=1)
    b = plan_projects_sync(as_h8, n=2, k=1)
    assert b["ok"] and a["greedy"]["projects"] == b["greedy"]["projects"]


def test_missing_cell_column():
    r = plan_projects_sync(f"SELECT cell AS c, score FROM ({UNITS})", n=2, k=1)
    assert not r["ok"] and "h<resolution>" in r["errors"][0]["message"]
