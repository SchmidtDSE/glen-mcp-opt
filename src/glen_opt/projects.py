"""Project areas from planning units: the ForSys and Planscape setup, built in the server.

The caller gives one SELECT that returns a row per H3 planning unit with a score. Every eligible
unit is the seed of a candidate project area, built in one of two shapes:

- `ring`: the seed and its `k` rings, kept only when every unit in it is eligible. Two areas overlap
  when their seeds are at most `2k` steps apart.
- `grown`: grown from the seed one unit at a time, as Planscape's Patchmax does. Each step adds the
  eligible unit next to the area with the highest score, until the area reaches its size limit
  (units, acres, and optionally cost). Areas follow high-scoring ground instead of a hexagon. Two
  areas overlap when they share a unit. Areas that run out of eligible neighbours before reaching
  their limit are dropped, and areas identical to an earlier one are kept once.

The candidates and their overlaps become a packing model (see the modeling guide's project-areas
pattern), which the greedy solver (the ForSys rule) or HiGHS (the best set) solves.

Building the candidates here keeps tens of thousands of rows out of the conversation.
"""

from __future__ import annotations

import heapq
import re
import math
import time

import duckdb

from . import data, draw
from .expr import Affine
from .model import Model, Row, Var
from .messages import heuristic_message

METHODS = ("greedy", "highs", "compare")
SHAPES = ("ring", "grown")
MAX_AREA_UNITS = 500
MAX_COMPACTNESS = 10.0
DEFAULT_COMPACTNESS = 0.5  # for grown areas; see the guide for the Tahoe numbers behind it
MAX_GROWTH_STEPS = 20_000_000
MAX_K = 5
MAX_PROJECTS = 1000
MAX_CANDIDATES = 100_000
MAX_PAIRS = 2_000_000


class ProjectError(ValueError):
    pass


def ring_size(k: int) -> int:
    return 1 + 3 * k * (k + 1)


def candidates(units_sql: str, k: int, shape: str = "ring", area_units: int | None = None,
               max_acres: float | None = None, max_cost: float | None = None, compactness: float = 0.0) -> dict:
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
        # The H3 column is `cell`, or else the finest `h<res>` column, so a query in the lab's hex
        # layout (h0 for the partition, h8 for the unit) can be passed as it is.
        res_cols = sorted((int(c[1:]), c) for c in types if re.fullmatch(r"h(1[0-5]|[1-9])", c))
        cell_col = "cell" if "cell" in types else (res_cols[-1][1] if res_cols else None)
        if cell_col is None or "score" not in types:
            raise ProjectError("units_sql must return a column named 'score' and the H3 cell as 'cell' or "
                               f"h<resolution> (such as h8); it returned {sorted(types)}")
        cell = (f'h3_string_to_h3("{cell_col}")' if types[cell_col] == "VARCHAR"
                else f'CAST("{cell_col}" AS UBIGINT)')
        eligible = "COALESCE(eligible, false)" if "eligible" in types else "true"
        has_cost = "cost" in types
        cost = "CAST(cost AS DOUBLE)" if has_cost else "0.0"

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
        if shape == "ring":
            built = _rings(con, k)
        else:
            built = _grown(con, area_units, max_acres, max_cost, compactness)
        rows, pairs = built["rows"], built["pairs"]
    finally:
        con.close()
    stats = {"units": n_units, "eligible_units": n_eligible, "candidates": len(rows), "shape": shape}
    if shape == "ring":
        stats["overlapping_pairs"] = len(pairs)
    stats |= built["stats"]
    stats["units_query_seconds"] = round(units_seconds, 2)
    return {
        "seeds": [r[0] for r in rows], "score": [r[1] for r in rows], "cost": [r[2] for r in rows],
        "acres": [r[3] for r in rows], "lat": [r[4] for r in rows], "lng": [r[5] for r in rows],
        "cells": built.get("cells"), "pairs": pairs, "shared": built.get("shared"), "has_cost": has_cost,
        "stats": stats,
    }


def _check_counts(rows, pairs) -> None:
    if len(rows) > MAX_CANDIDATES:
        raise ProjectError(f"{len(rows)} candidate areas; the limit is {MAX_CANDIDATES}. "
                           "Use a smaller study area or larger areas.")
    if len(pairs) > MAX_PAIRS:
        raise ProjectError(f"{len(pairs)} overlapping pairs; the limit is {MAX_PAIRS}. Use a smaller study area.")


def _rings(con, k: int) -> dict:
    """Candidates that are the seed and its k rings, all eligible; overlap from seed distance."""
    size = ring_size(k)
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
        _check_counts(rows, [])
    pairs = con.execute(f"""
        SELECT h3_h3_to_string(a.seed), h3_h3_to_string(b.seed)
        FROM p a CROSS JOIN UNNEST(h3_grid_disk(a.seed, {2 * k})) AS r(nb)
        JOIN p b ON b.seed = r.nb WHERE a.seed < b.seed""").fetchall()
    _check_counts(rows, pairs)
    return {"rows": rows, "pairs": pairs, "stats": {"k": k, "units_per_area": size}}


def _grown(con, area_units: int | None, max_acres: float | None, max_cost: float | None,
           compactness: float = 0.0) -> dict:
    """Candidates grown best-first from every eligible seed; overlap from shared units."""
    units = con.execute("""
        SELECT cell, score, COALESCE(cost, 0.0), h3_cell_area(cell, 'km^2') * 247.105 AS acres,
               h3_cell_to_lat(cell), h3_cell_to_lng(cell), h3_h3_to_string(cell)
        FROM e ORDER BY cell""").fetchall()
    info = {u[0]: u[1:] for u in units}
    nbrs: dict[int, list[int]] = {u[0]: [] for u in units}
    for a, b in con.execute("""
            SELECT s.cell, r.nb FROM e s CROSS JOIN UNNEST(h3_grid_disk(s.cell, 1)) AS r(nb)
            JOIN e x ON x.cell = r.nb WHERE r.nb <> s.cell""").fetchall():
        nbrs[a].append(b)
    cap_units = area_units if area_units is not None else MAX_AREA_UNITS
    if len(units) * cap_units > MAX_GROWTH_STEPS:
        raise ProjectError(f"{len(units)} eligible units with areas of up to {cap_units} units is too much "
                           "growing. Use a smaller study area or smaller areas.")

    seen: set[frozenset] = set()
    rows, cells, dropped, duplicates = [], [], 0, 0
    for seed in info:
        area = _grow(seed, info, nbrs, cap_units, max_acres, max_cost, compactness)
        if area is None:
            dropped += 1
            continue
        key = frozenset(area)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        _, _, _, lat, lng, name = info[seed]
        rows.append((name, sum(info[c][0] for c in area), sum(info[c][1] for c in area),
                     sum(info[c][2] for c in area), lat, lng))
        cells.append(sorted(info[c][5] for c in area))
        if len(rows) > MAX_CANDIDATES:
            _check_counts(rows, [])

    # Two areas overlap when they share a unit, so each unit held by two or more areas becomes one
    # packing row: at most one chosen area may hold it. This is far smaller than listing every
    # overlapping pair (each pair of areas in a row) and gives a tighter LP bound.
    holders: dict[str, list[int]] = {}
    for i, area in enumerate(cells):
        for c in area:
            holders.setdefault(c, []).append(i)
    shared = [(c, held) for c, held in sorted(holders.items()) if len(held) > 1]
    sizes = [len(a) for a in cells]
    stats = {"area_units_limit": area_units, "max_acres": max_acres, "max_cost": max_cost,
             "compactness": compactness,
             "units_per_area": [min(sizes), max(sizes)] if sizes else None,
             "seeds_stopped_short": dropped, "duplicate_areas": duplicates}
    stats["shared_units"] = len(shared)
    return {"rows": rows, "pairs": [], "shared": shared, "cells": cells,
            "stats": {k: v for k, v in stats.items() if v is not None}}


def _grow(seed, info, nbrs, cap_units, max_acres, max_cost, compactness=0.0):
    """Grow one area from seed: add the highest-priority eligible neighbour that fits, until a limit binds.

    A unit's priority is its score, discounted by its distance from the seed when compactness w > 0:
    score / (1 + d)^w, with d in cell spacings (score * (1 + d)^w for a negative score, so a far
    unit is always worth less). With w = 0 areas follow the best ground wherever it leads, and can
    snake along a ridge of high scores; larger w keeps them closer to the seed, toward a ring.
    Patchmax weights distance from the seed for the same reason; this form is our own.

    Returns the area's units, or None when it runs out of neighbours before any limit binds.
    Ties go to the lower cell index, so results do not depend on input order.
    """
    score, cost, acres = info[seed][0], info[seed][1], info[seed][2]
    if compactness:
        lat0, lng0 = math.radians(info[seed][3]), math.radians(info[seed][4])
        # Distance between neighbouring cell centres: a hexagon of this area, edge to edge.
        spacing = math.sqrt(2 * (acres / 247.105) / math.sqrt(3))

        def priority(c):
            lat, lng = math.radians(info[c][3]), math.radians(info[c][4])
            h = math.sin((lat - lat0) / 2) ** 2 + math.cos(lat0) * math.cos(lat) * math.sin((lng - lng0) / 2) ** 2
            f = (1 + 2 * 6371.0088 * math.asin(math.sqrt(h)) / spacing) ** compactness
            s = info[c][0]
            return -(s / f if s >= 0 else s * f)
    else:
        def priority(c):
            return -info[c][0]
    if (max_acres is not None and acres > max_acres) or (max_cost is not None and cost > max_cost):
        return None
    area = {seed}
    frontier = [(priority(n), n) for n in nbrs[seed]]
    heapq.heapify(frontier)
    queued = set(nbrs[seed]) | {seed}
    limited = False
    while len(area) < cap_units:
        if not frontier:
            break
        _, c = heapq.heappop(frontier)
        c_cost, c_acres = info[c][1], info[c][2]
        # Acres and cost only grow, so a unit that does not fit now never will.
        if (max_acres is not None and acres + c_acres > max_acres) or \
                (max_cost is not None and cost + c_cost > max_cost):
            limited = True
            continue
        area.add(c)
        acres += c_acres
        cost += c_cost
        for n in nbrs[c]:
            if n not in queued:
                queued.add(n)
                heapq.heappush(frontier, (priority(n), n))
    else:
        limited = True
    return area if limited else None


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


def packing_model(c: dict, n: int, budget: float | None) -> Model:
    """The same packing model as spec(), compiled directly, with one row per shared unit.

    Grown areas can overlap in hundreds of thousands of pairs; written as a JSON spec they exceed
    the spec size limit, and as per-unit rows the expression evaluator is slow. Built here it is fast.
    """
    seeds = c["seeds"]
    m = Model()
    m.sets["P"] = [(s,) for s in seeds]
    m.vars["x"] = Var("x", ["P"], "binary", {(s,): i for i, s in enumerate(seeds)}, "choose project area p")
    m.col_names = [f"x[{s}]" for s in seeds]
    m.col_var = [("x", (s,)) for s in seeds]
    m.lb, m.ub, m.integer = [0.0] * len(seeds), [1.0] * len(seeds), [True] * len(seeds)
    m.sense = "max"
    m.objective = Affine({i: float(v) for i, v in enumerate(c["score"]) if v})
    m.rows.append(Row("count", {i: 1.0 for i in range(len(seeds))}, -math.inf, float(n)))
    if budget is not None:
        m.rows.append(Row("budget", {i: float(v) for i, v in enumerate(c["cost"]) if v}, -math.inf, float(budget)))
    for cell, held in c["shared"]:
        m.rows.append(Row(f"unit[{cell}]", {i: 1.0 for i in held}, -math.inf, 1.0))
    m.terms = sum(len(r.coefs) for r in m.rows)
    return m


def plan(units_sql: str, n: int, k: int = 2, method: str = "greedy", budget: float | None = None,
         time_limit: float = 60, solve=None, shape: str = "ring", area_units: int | None = None,
         max_acres: float | None = None, max_cost: float | None = None,
         compactness: float | None = None) -> dict:
    if method not in METHODS:
        raise ProjectError(f"method must be one of {', '.join(METHODS)}")
    if shape not in SHAPES:
        raise ProjectError(f"shape must be one of {', '.join(SHAPES)}")
    if not 0 <= k <= MAX_K:
        raise ProjectError(f"k must be between 0 and {MAX_K}")
    if not 1 <= n <= MAX_PROJECTS:
        raise ProjectError(f"n must be between 1 and {MAX_PROJECTS}")
    if shape == "ring":
        if area_units is not None or max_acres is not None or max_cost is not None or compactness is not None:
            raise ProjectError("area_units, max_acres, max_cost and compactness apply only to shape='grown'; "
                               "ring areas are sized by k")
    else:
        if area_units is None and max_acres is None:
            area_units = ring_size(k)  # the same number of units as a ring area of this k
        if area_units is not None and not 1 <= area_units <= MAX_AREA_UNITS:
            raise ProjectError(f"area_units must be between 1 and {MAX_AREA_UNITS}")
        if max_acres is not None and max_acres <= 0:
            raise ProjectError("max_acres must be positive")
        if max_cost is not None and max_cost < 0:
            raise ProjectError("max_cost must not be negative")
        if compactness is None:
            compactness = DEFAULT_COMPACTNESS
        if not 0 <= compactness <= MAX_COMPACTNESS:
            raise ProjectError(f"compactness must be between 0 and {MAX_COMPACTNESS:g}")
    c = candidates(units_sql, k, shape, area_units, max_acres, max_cost, compactness)
    if budget is not None and not c["has_cost"]:
        raise ProjectError("a budget needs a 'cost' column in units_sql")
    if max_cost is not None and not c["has_cost"]:
        raise ProjectError("max_cost needs a 'cost' column in units_sql")
    out = {"ok": True, "candidates": c["stats"]}
    if not c["seeds"]:
        out["message"] = ("No candidate areas: no unit has all of its ring eligible. Try a smaller k."
                          if shape == "ring" else
                          "No candidate areas: no seed can grow to the size limit through eligible units. "
                          "Try a smaller area_units or max_acres.")
        return out
    model = spec(c, n, budget) if shape == "ring" else packing_model(c, n, budget)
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
            | ({"units": len(c["cells"][i]), "cells": c["cells"][i]} if c["cells"] is not None else {})
            for rank, i in enumerate(picked, 1)]
        res.update(draw.plan_file(
            [(rank, c["seeds"][i], c["score"][i], c["cells"][i] if c["cells"] is not None else None)
             for rank, i in enumerate(picked, 1)], k))
        if solver == "greedy" and r["status"] == "feasible" and "gap" in r:
            res["message"] = heuristic_message(
                r["gap"], "max", "The comparison gives the real shortfall." if method == "compare"
                else "Run method='compare' to measure it.")
        out[solver] = res
    if method == "compare" and len(chosen) == 2:
        g, h = out["greedy"]["objective"], out["highs"]["objective"]
        out["comparison"] = {"greedy_total": g, "best_total": h,
                             "greedy_short_by_pct": round(100 * (h - g) / h, 2) if h else 0.0,
                             "areas_in_both": len(chosen["greedy"] & chosen["highs"])}
    if shape == "ring":
        out["draw"] = (f"Each project area is h3_grid_disk(seed, {k}): the seed cell and {k} rings, "
                       f"{c['stats']['units_per_area']} planning units.")
    else:
        out["draw"] = ("Each project area is the H3 cells listed in its `cells`. Grown areas are not rings, "
                       "so h3_grid_disk(seed, k) does not draw them.")
    if any("draw_sql" in v for v in out.values() if isinstance(v, dict)):
        out["draw"] += (" To map a plan, pass its `draw_sql` unchanged to the data server's register_hex_tiles "
                        "with agg='MAX', and colour by `proj` (the area's rank). It returns a row per cell with "
                        "`h0`, `proj` and the area's `score`, and can be joined to other hex data on the cell "
                        "and h0. The file is kept for 30 days.")
    return out
