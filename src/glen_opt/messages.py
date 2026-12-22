"""Wording shared by solve_model and plan_projects."""


def heuristic_message(gap: float, sense, measure: str) -> str:
    """A heuristic's gap is against the LP bound, which can be far from the true optimum: for
    50 ring areas greedy reported 31.42% while HiGHS found it 7.39% short (#2). So the gap is
    stated as a worst case, with how to measure the real shortfall."""
    side = "above" if sense == "min" else "below"
    return (f"Heuristic solution, not proven optimal. The LP bound limits how far it can be from the "
            f"best possible objective: at most {gap:.2%} {side} it. That is a worst case, and the real "
            f"shortfall is often much smaller. {measure}")
