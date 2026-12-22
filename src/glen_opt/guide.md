# Optimization modeling guide

## Workflow

1. Identify the decisions, the objective, and the constraints in the user's question.
2. Ask the user for missing inputs (budget, targets, limits). Do not invent numbers.
3. Get data. For dataset values, use a SQL source (below) instead of copying rows into the spec.
4. Write the spec and call `check_model`. Fix every error and call it again.
5. If `solvable` is false: rewrite exactly (see Patterns) if possible. Otherwise describe an approximation to the user in plain terms (what it simplifies, how the answer may differ) and ask before using it.
6. Call `solve_model`.
7. Explain the result in the user's terms (see Results).

## Spec

```json
{
  "sets":        { "A": ["a1", "a2", "a3"] },
  "params":      { "cost":    { "index": "A", "values": { "a1": 3, "a2": 5, "a3": 2 } },
                   "benefit": { "index": "A", "values": [4, 7, 2] },
                   "budget": 6 },
  "variables":   { "x": { "index": "A", "type": "binary", "description": "fund action a" } },
  "objective":   { "sense": "max", "expr": "sum(benefit[a] * x[a] for a in A)", "description": "total benefit" },
  "constraints": { "budget": { "expr": "sum(cost[a] * x[a] for a in A) <= budget", "description": "stay within budget" } },
  "report":      { "spent": "sum(cost[a] * x[a] for a in A)" }
}
```

| Section | Form |
|---|---|
| `sets` | List of labels `["a", "b"]`; list of tuples `[["a", "b"], ["b", "c"]]` (e.g. edges); `{"range": n}` for 0..n-1 (allows `i+1`); or a SQL source |
| `params` | Number; `{"value": v}`; `{"index": "A" or ["A", "B"], "values": {...}}` with nested objects per index (or a list in set order for one index); or a SQL source. Optional `default` for missing entries. Values may be numbers or labels. |
| `variables` | `index` (optional), `type`: `continuous` (default), `integer`, `binary`; `lb` (default 0), `ub` (default none): number, `null` (unbounded), or a param name; `description` |
| `objective` | `sense`: `min` or `max`; `expr`; `description`. Omit to find any feasible solution. |
| `constraints` | name → `{"expr", "for"?, "description"?}`. `expr` uses `<=`, `>=`, `==`, or `lo <= e <= hi`. `for` repeats the constraint, e.g. `"r in R"`, `"i, j in E"`, `"r in R for t in T if cap[r, t] > 0"`. |
| `report` | name → expression (or `{"expr", "for"}`), evaluated at the solution. Use for totals the user will ask about. |

Variables default to `lb = 0`. Set `"lb": null` for variables that can be negative.

## Expressions

Python syntax, restricted to:

- numbers, labels (`"north"`), names, indexing `x[a]`, `d[i, j]`
- `+ - * / ** %`
- `sum(expr for a in A if cond)`, nested `for`s allowed
- conditions on params and labels: `== != < <= > >=`, `in` / `not in` a set, `and`, `or`, `not`
- `a if cond else b` (cond must not involve variables)
- `len(A)`, and on params only: `abs`, `min`, `max`, `exp`, `log`, `sqrt`, `sin`, `cos`

`x[a] * y[a]`, `x[a]**2`, `abs(x[a])` and functions of variables are nonlinear. HiGHS (the current solver) handles linear models only: LP, ILP, MILP.

## SQL data sources

Sets and params can be filled by a DuckDB query against the same S3 Parquet data the data tools use. Rows go to the solver, not through the conversation.

```json
"sets":   { "P": { "source": "sql", "query": "SELECT parcel_id FROM read_parquet('s3://bucket/parcels.parquet') WHERE county = 'Marin'" } },
"params": { "cost": { "index": "P", "source": "sql", "query": "SELECT parcel_id, cost FROM read_parquet('s3://bucket/parcels.parquet') WHERE county = 'Marin'" } }
```

- Set: one column (labels) or several (tuples).
- Indexed param: index column(s) first, value column last.
- Scalar param: one row, one column.
- One SELECT per source. Filter out NULLs or give the param a `default`.
- Check row counts with the data tools first; keep models under ~100k variables.

## Patterns

Exact rewrites (same answer):

| Situation | Rewrite |
|---|---|
| `x*y`, both binary | New binary `z`; `z <= x`, `z <= y`, `z >= x + y - 1`; use `z` |
| `b*y`, `b` binary, `0 <= y <= U` | New `z`; `z <= U*b`, `z <= y`, `z >= y - U*(1 - b)` |
| minimize `abs(e)` | New `t`; `t >= e`, `t >= -e`; minimize `t` |
| minimize the max of `e[i]` | New `t`; `t >= e[i]` for all i; minimize `t` |
| maximize the min of `e[i]` | New `t`; `t <= e[i]` for all i; maximize `t` |
| fixed cost if used | Binary `open`; `y <= U * open`; cost `F * open` |
| at most k chosen | `sum(x[a] for a in A) <= k` |
| if a then b | `x[a] <= x[b]` |
| either constraint 1 or 2 | Binary `s`; `e1 <= M*s`, `e2 <= M*(1 - s)` with M a valid upper bound |
| neighbors chosen together (pairs set `E`) | Binary `z[i, j]` per pair, product rewrite above |

Approximations (ask the user first):

| Situation | Approximation | What changes |
|---|---|---|
| Integer model too slow | Solve with a time limit; report the gap | May not be the best; the gap bounds how far |
| Integer model too slow | Make variables continuous (LP relaxation) | Fractional decisions; objective is an optimistic bound |
| Nonlinear curve f(y), y in [0, U] | Piecewise-linear: split y into segments `y[k]` with `0 <= y[k] <= width[k]`, `y = sum(y[k])`, f ≈ `sum(slope[k] * y[k])` | Accuracy depends on the number of segments. Exact formulation without binaries only for concave f when maximizing (convex when minimizing). |
| Too many units | Aggregate units (e.g. coarser regions) | Less spatial detail |

### Project areas that may not overlap (ForSys, Planscape)

For H3 planning units with a score, call the `plan_projects` tool instead of writing this model: it builds the candidates and overlaps from one SQL query and solves with `greedy`, `highs` or both. Write the model yourself only when it needs constraints that tool lacks.

`units_sql` returns a row per unit with `score`, the cell as `cell` or named by its resolution (`h8`; the finest `h<res>` column is used, so `h0` alongside is fine), and optionally `eligible` and `cost`. If the app has a query or token that already scores the planning units, pass that rather than rebuilding it.

`plan_projects` builds areas in one of two shapes:

- `shape='ring'` (default): a unit and its `k` rings, all eligible. Every area is the same hexagon; draw one with `h3_grid_disk(seed, k)`.
- `shape='grown'`: grown from each seed by adding the adjacent eligible unit with the highest score, as Planscape's Patchmax does, until a size limit (`area_units`, default the ring size for `k`; `max_acres`; optionally `max_cost` per area). Areas follow high-scoring ground, so each scores higher than a ring of the same size. Left to follow high scores alone their shapes are irregular and leave gaps, so fewer fit in a study area; `compactness` (below) keeps them rounder. Each area comes back with its `cells`; draw those, not a ring. Seeds that run out of eligible neighbours before the limit are dropped, and identical areas are kept once.

`compactness` (grown only, 0–10, default 0.5) discounts a unit's score by its distance from the seed while an area grows: score / (1 + d)^compactness, with d in cell spacings. At 0 an area follows the best ground wherever it leads and can snake along a ridge of high scores, which leaves gaps and fits fewer areas. On Tahoe National Forest (37-unit areas), 0.5 brought the units' mean distance from the seed from 6.5 cells to 3.0 (a ring's is 2.3). For 50 areas it fit all 50 instead of 39 and raised the best total from 770 to 1,074, 17% above rings. It cost about 1% for 8 areas. Higher values change little more and make the exact solve slower (1: 58 s; 2: not proven optimal in 120 s), so 0.5 is the default. Use 0 to let areas follow the best ground wherever it leads, and say which value you used.

To map a plan, pass its `draw_sql` unchanged to the data server's `register_hex_tiles` with `agg='MAX'`, and colour by `proj` (the area's rank). It reads a file of the plan's cells (cell, `h0`, `proj`, `score`) that the server keeps for 30 days, for rings and grown areas alike, so no cell lists need copying into a query. It can also be joined to other hex data on the cell and `h0`. Without `draw_sql` (the server stores no plans, or `draw_error` says the write failed), draw rings with `h3_grid_disk(seed, k)` and grown areas from their `cells`.

When the user asks which shape is better for their area, run both with `method='compare'` and report the totals and how many areas each fits.

Fuel-treatment planners pick project areas from candidates: each candidate is a patch of planning units (for example an H3 cell and its rings) with a score, chosen areas may not share a unit, and at most `n` are chosen. Write it with one binary per candidate and one row per overlapping pair. Get both sets from SQL so no rows pass through the conversation:

```json
"sets": {
  "P": {"source": "sql", "query": "SELECT h3_h3_to_string(seed) FROM <candidates>"},
  "E": {"source": "sql", "query": "SELECT h3_h3_to_string(a.seed), h3_h3_to_string(b.seed) FROM <candidates> a CROSS JOIN UNNEST(h3_grid_disk(a.seed, 2 * k)) AS r(nb) JOIN <candidates> b ON b.seed = r.nb WHERE a.seed < b.seed"}
},
"constraints": {
  "count": "sum(x[p] for p in P) <= n",
  "apart": {"expr": "x[p] + x[q] <= 1", "for": "p, q in E"}
}
```

Two patches of radius `k` overlap exactly when their centers are at most `2k` steps apart. Do not write one row per unit as `sum(x[p] for p, u in C if u == h)`: the filter scans every pair for every unit and is far too slow at a few thousand candidates.

Solvers for this model:

- `solver: "greedy"` is the rule ForSys and Planscape use: the best area, then the best area that does not overlap those already chosen, and so on. It is fast and easy to explain, but not optimal. Its result has status `feasible` and a bound from the LP relaxation, which is loose for this formulation: its `gap` is a worst case, often several times the real shortfall. To tell the user how far greedy falls short, solve exactly as well (`method='compare'` in `plan_projects`) rather than quoting the gap.
- `solver: "highs"` (the default) finds the best set. On national-forest instances with 1,000–3,000 candidates it took 0.2–11 s.
- When the user asks how good the ForSys answer is, solve both and compare totals and the areas chosen. In tests greedy was within about 1% for up to 20 areas and 3–8% short when 50–100 areas filled the landscape.

Multiple objectives: optimize one and cap the others as constraints (ε-constraint); re-solve with different caps to show the trade-off. Or combine with weights the user agrees on.

## Results

| `status` | Meaning |
|---|---|
| `optimal` | No better solution exists |
| `time_limit` | Best found so far; `gap` = how far from the best possible (0.02 = within 2%) |
| `infeasible` | Constraints conflict; `conflicting_constraints` lists a conflicting set when available |
| `unbounded` | A constraint or bound is missing |
| `feasible` | A heuristic solver's answer (e.g. `greedy`): valid but not proven best; `gap` is a worst case from the LP bound, and the real shortfall is often much smaller |
| `unsupported` | No available solver handles the model class |

- `binding_constraints`: limits that hold the solution back. For LPs, `dual` = change in objective per unit increase of the constraint's right-hand side.
- Translate for non-experts: "The budget is the limiting factor; each extra $1,000 adds about 12 acres" rather than "the budget constraint is binding with dual 0.012".
- State quality: "optimal", or "within 1.5% of the best possible".
- For infeasible models, say which requirements cannot all be met and ask which to relax.
