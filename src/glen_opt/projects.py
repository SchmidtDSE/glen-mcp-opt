"""Project areas from planning units: the ForSys and Planscape setup, built in the server.

The caller gives one SELECT that returns a row per H3 planning unit with a score. Every eligible
unit is the center of a candidate project area: the unit and its `k` rings, kept only when every
unit in it is eligible. Two areas overlap when their centers are at most `2k` steps apart. The
candidates and their overlaps become a packing model (see the modeling guide's project-areas
pattern), which the greedy solver (the ForSys rule) or HiGHS (the best set) solves.

Building the candidates here keeps tens of thousands of rows out of the conversation.
"""

from __future__ import annotations

import time

import duckdb

from . import data

METHODS = ("greedy", "highs", "compare")
MAX_K = 5
MAX_PROJECTS = 1000
MAX_CANDIDATES = 100_000
MAX_PAIRS = 2_000_000


class ProjectError(ValueError):
    pass


def ring_size(k: int) -> int:
    return 1 + 3 * k * (k + 1)


def candidates(units_sql: str, k: int) -> dict:
    """Run the units query and build candidate areas and their overlapping pairs."""
    con = data._connect()
    try:
        stmts = con.extract_statements(units_sql)
        if len(stmts) != 1 or stmts[0].type != duckdb.StatementType.SELECT:
            raise ProjectError("units_sql must be exactly one SELECT statement")
        try:
            rel = con.sql(f"SELECT * FROM ({units_sql}) LIMIT 0")
        except duckdb.Error as e:
            raise ProjectError(f"SQL error: {str(e).splitlines()[0][:300]}") from None
        types = {c: str(t) for c, t in zip(rel.columns, rel.types)}
        for need in ("cell", "score"):
            if need not in types:
                raise ProjectError(f"units_sql must return a column named '{need}'; it returned {sorted(types)}")
        cell = "h3_string_to_h3(cell)" if types["cell"] == "VARCHAR" else "CAST(cell AS UBIGINT)"
        eligible = "COALESCE(eligible, false)" if "eligible" in types else "true"
        has_cost = "cost" in types
        cost = "CAST(cost AS DOUBLE)" if has_cost else "0.0"
        size = ring_size(k)

        t0 = time.monotonic()
        try:
            con.execute(f"""
                CREATE TEMP TABLE u AS
                SELECT {cell} AS cell, CAST(score AS DOUBLE) AS score, {eligible} AS eligible, {cost} AS cost
                FROM ({units_sql})""")
        except duckdb.Error as e:
            raise ProjectError(f"SQL error: {str(e).splitlines()[0][:300]}") from None
        units_seconds = time.monotonic() - t0

        n_units, n_res = con.execute(
            "SELECT COUNT(DISTINCT cell), COUNT(DISTINCT h3_get_resolution(cell)) FROM u").fetchone()
        if n_units == 0:
            raise ProjectError("units_sql returned no planning units")
        if n_res != 1:
            raise ProjectError("planning units must all be H3 cells of one resolution")
        con.execute("""
            CREATE TEMP TABLE e AS
            SELECT cell, MAX(score) AS score, MAX(cost) AS cost FROM u
            WHERE eligible AND score IS NOT NULL AND NOT isnan(score) GROUP BY cell""")
        n_eligible = con.execute("SELECT COUNT(*) FROM e").fetchone()[0]
        con.execute(f"""
            CREATE TEMP TABLE p AS
            SELECT s.cell AS seed, SUM(x.score) AS score, SUM(x.cost) AS cost,
                   SUM(h3_cell_area(x.cell, 'km^2')) * 247.105 AS acres
            FROM e s CROSS JOIN UNNEST(h3_grid_disk(s.cell, {k})) AS r(nb)
            JOIN e x ON x.cell = r.nb
            GROUP BY s.cell HAVING COUNT(*) = {size}""")
        rows = con.execute("""
            SELECT h3_h3_to_string(seed), score, cost, acres, h3_cell_to_lat(seed), h3_cell_to_lng(seed)
            FROM p ORDER BY seed""").fetchall()
        if len(rows) > MAX_CANDIDATES:
            raise ProjectError(f"{len(rows)} candidate areas; the limit is {MAX_CANDIDATES}. Use a smaller area or larger k.")
        pairs = con.execute(f"""
            SELECT h3_h3_to_string(a.seed), h3_h3_to_string(b.seed)
            FROM p a CROSS JOIN UNNEST(h3_grid_disk(a.seed, {2 * k})) AS r(nb)
            JOIN p b ON b.seed = r.nb WHERE a.seed < b.seed""").fetchall()
        if len(pairs) > MAX_PAIRS:
            raise ProjectError(f"{len(pairs)} overlapping pairs; the limit is {MAX_PAIRS}. Use a smaller area.")
    finally:
        con.close()
    return {
        "seeds": [r[0] for r in rows], "score": [r[1] for r in rows], "cost": [r[2] for r in rows],
        "acres": [r[3] for r in rows], "lat": [r[4] for r in rows], "lng": [r[5] for r in rows],
        "pairs": pairs, "has_cost": has_cost,
        "stats": {"units": n_units, "eligible_units": n_eligible, "candidates": len(rows),
                  "overlapping_pairs": len(pairs), "k": k, "units_per_area": size,
                  "units_query_seconds": round(units_seconds, 2)},
    }


def spec(c: dict, n: int, budget: float | None) -> dict:
    seeds = c["seeds"]
    s = {
        "sets": {"P": seeds, "E": [list(p) for p in c["pairs"]]},
        "params": {"score": {"index": "P", "values": dict(zip(seeds, c["score"]))}, "n": n},
        "variables": {"x": {"index": "P", "type": "binary", "description": "choose project area p"}},
        "objective": {"sense": "max", "expr": "sum(score[p] * x[p] for p in P)", "description": "total score"},
        "constraints": {
            "count": {"expr": "sum(x[p] for p in P) <= n", "description": "at most n project areas"},
            "apart": {"expr": "x[p] + x[q] <= 1", "for": "p, q in E", "description": "areas may not overlap"},
        },
    }
    if budget is not None:
        s["params"]["cost"] = {"index": "P", "values": dict(zip(seeds, c["cost"]))}
        s["params"]["budget"] = budget
        s["constraints"]["budget"] = {"expr": "sum(cost[p] * x[p] for p in P) <= budget",
                                      "description": "total cost within the budget"}
    return s


def plan(units_sql: str, n: int, k: int = 2, method: str = "greedy", budget: float | None = None,
         time_limit: float = 60, solve=None) -> dict:
    if method not in METHODS:
        raise ProjectError(f"method must be one of {', '.join(METHODS)}")
    if not 0 <= k <= MAX_K:
        raise ProjectError(f"k must be between 0 and {MAX_K}")
    if not 1 <= n <= MAX_PROJECTS:
        raise ProjectError(f"n must be between 1 and {MAX_PROJECTS}")
    c = candidates(units_sql, k)
    if budget is not None and not c["has_cost"]:
        raise ProjectError("a budget needs a 'cost' column in units_sql")
    out = {"ok": True, "candidates": c["stats"]}
    if not c["seeds"]:
        out["message"] = "No candidate areas: no unit has all of its ring eligible. Try a smaller k."
        return out
    model = spec(c, n, budget)
    index = {s: i for i, s in enumerate(c["seeds"])}
    chosen = {}
    for solver in (("greedy", "highs") if method == "compare" else (method,)):
        r = solve(model, time_limit=time_limit, solver=solver)
        if r.get("status") not in ("optimal", "feasible", "time_limit") or "variables" not in r:
            out[solver] = r
            continue
        picked = sorted((index[s] for s in r["variables"].get("x", {})), key=lambda i: -c["score"][i])
        chosen[solver] = {c["seeds"][i] for i in picked}
        res = {k2: r[k2] for k2 in ("status", "message", "objective", "bound", "gap", "solve_seconds", "note")
               if k2 in r}
        res["projects"] = [
            {"rank": rank, "seed": c["seeds"][i], "lat": round(c["lat"][i], 4), "lng": round(c["lng"][i], 4),
             "score": round(c["score"][i], 4), "acres": round(c["acres"][i])}
            | ({"cost": round(c["cost"][i], 2)} if c["has_cost"] else {})
            for rank, i in enumerate(picked, 1)]
        out[solver] = res
    if method == "compare" and len(chosen) == 2:
        g, h = out["greedy"]["objective"], out["highs"]["objective"]
        out["comparison"] = {"greedy_total": g, "best_total": h,
                             "greedy_short_by_pct": round(100 * (h - g) / h, 2) if h else 0.0,
                             "areas_in_both": len(chosen["greedy"] & chosen["highs"])}
    out["draw"] = (f"Each project area is h3_grid_disk(seed, {k}): the seed cell and {k} rings, "
                   f"{c['stats']['units_per_area']} planning units.")
    return out
