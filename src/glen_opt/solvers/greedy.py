"""Greedy backend for packing models: the selection rule of ForSys and Planscape.

A packing model has binary variables, a maximized objective, and only `<=` constraints with
nonnegative coefficients (project areas that may not overlap, a count or budget cap). Greedy takes
the variables in order of objective coefficient, best first, and sets each to 1 if every constraint
still holds. That is how ForSys picks project areas: the best area, then the best one that does not
overlap it, and so on.

It is fast and simple to explain, but not optimal. The LP relaxation, solved with HiGHS, gives an
upper bound, so the result reports how far from the best possible it can be at most.
"""

from __future__ import annotations

import dataclasses
import math
import time

from .base import Solution, SolverBackend
from .highs import HighsBackend

TOL = 1e-9


def packing_problem(model) -> str | None:
    """Why the model is not a packing model, or None if it is."""
    if model.sense != "max":
        return "the objective must be maximized"
    for i, name in enumerate(model.col_names):
        if not (model.integer[i] and model.lb[i] == 0 and model.ub[i] == 1):
            return f"variable {name} is not binary"
    for r in model.rows:
        if r.lo != -math.inf and r.lo > 0:
            return f"constraint {r.name} has a lower limit; only <= limits are allowed"
        if r.hi < 0:
            return f"constraint {r.name} has a negative limit"
        if any(c < 0 for c in r.coefs.values()):
            return f"constraint {r.name} has a negative coefficient"
    return None


class GreedyBackend(SolverBackend):
    name = "greedy"
    classes = frozenset({"ILP"})
    global_optimal = False

    def solve(self, model, time_limit: float, mip_gap: float | None) -> Solution:
        why = packing_problem(model)
        if why:
            return Solution("error", False, message=f"greedy solves only packing models: {why}. Use highs.")

        t0 = time.monotonic()
        n = len(model.col_names)
        cost = [0.0] * n
        for col, c in model.objective.coefs.items():
            cost[col] = c
        rows_of: list[list[int]] = [[] for _ in range(n)]
        for i, r in enumerate(model.rows):
            for col in r.coefs:
                rows_of[col].append(i)
        activity = [0.0] * len(model.rows)
        x = [0.0] * n
        # Best first; ties keep the order the variables were declared in.
        for col in sorted(range(n), key=lambda j: -cost[j]):
            if cost[col] <= 0:
                break
            if all(activity[i] + model.rows[i].coefs[col] <= model.rows[i].hi + TOL for i in rows_of[col]):
                x[col] = 1.0
                for i in rows_of[col]:
                    activity[i] += model.rows[i].coefs[col]
        objective = sum(c * v for c, v in zip(cost, x)) + model.objective.const

        relaxed = dataclasses.replace(model, integer=[False] * n)
        lp = HighsBackend().solve(relaxed, max(1.0, time_limit - (time.monotonic() - t0)), None)
        sol = Solution("feasible", True, objective=objective, x=x, row_activity=activity)
        if lp.status == "optimal":
            sol.bound = lp.objective
            sol.gap = max(0.0, lp.objective - objective) / max(abs(lp.objective), TOL)
            if sol.gap <= TOL:
                sol.status = "optimal"
        sol.solve_seconds = round(time.monotonic() - t0, 3)
        return sol
