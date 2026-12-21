import pytest

from glen_opt.data import run_query
from glen_opt.server import solve


def test_select_values():
    cols, rows = run_query("SELECT * FROM (VALUES ('a', 3), ('b', 5)) t(id, cost)")
    assert cols == ["id", "cost"]
    assert rows == [("a", 3), ("b", 5)]


@pytest.mark.parametrize("sql, fragment", [
    ("SELECT * FROM read_csv('/etc/passwd')", "disabled by configuration"),
    ("SELECT 1; SELECT 2", "exactly one SELECT"),
    ("SET threads=1", "exactly one SELECT"),
    ("COPY (SELECT 1) TO 'x.csv'", "exactly one SELECT"),
    ("SELECT nope FROM", "SQL error"),
    # No caller-chosen URLs: only the configured S3 endpoint.
    ("SELECT * FROM read_text('http://127.0.0.1:9/x')", "disabled by configuration"),
    ("SELECT * FROM read_csv('https://example.org/x.csv')", "disabled by configuration"),
])
def test_rejected(sql, fragment):
    with pytest.raises(ValueError, match=fragment):
        run_query(sql)


def test_spec_with_sql_sources():
    data = "(VALUES ('a', 3, 4), ('b', 5, 7), ('c', 2, 2)) t(id, cost, benefit)"
    spec = {
        "sets": {"A": {"source": "sql", "query": f"SELECT id FROM {data}"}},
        "params": {
            "cost": {"index": "A", "source": "sql", "query": f"SELECT id, cost FROM {data}"},
            "benefit": {"index": "A", "source": "sql", "query": f"SELECT id, benefit FROM {data}"},
            "budget": {"source": "sql", "query": "SELECT 7"},
        },
        "variables": {"x": {"index": "A", "type": "binary"}},
        "objective": {"sense": "max", "expr": "sum(benefit[a] * x[a] for a in A)"},
        "constraints": {"budget": "sum(cost[a] * x[a] for a in A) <= budget"},
    }
    r = solve(spec)
    assert r["objective"] == 9  # b + c


def test_huge_power_fails_fast():
    r = solve({"variables": {"x": {}}, "objective": {"sense": "max", "expr": "x + 9**9**9"}})
    assert not r["ok"]
    r = solve({"variables": {"x": {"ub": 2 ** 3}}, "objective": {"sense": "max", "expr": "x"}})
    assert r["objective"] == 8


def test_huge_range_rejected():
    r = solve({"sets": {"A": {"range": 10 ** 9}}, "variables": {"x": {"index": "A"}},
               "objective": {"sense": "max", "expr": "sum(x[a] for a in A)"}})
    assert not r["ok"] and "range" in r["errors"][0]["message"]


def test_spills_to_temp_dir_and_cleans_up(tmp_path, monkeypatch):
    from glen_opt import data
    monkeypatch.setattr(data, "MEMORY_LIMIT", "64MB")
    monkeypatch.setattr(data, "TEMP_DIR", str(tmp_path / "duckdb"))
    q = "SELECT count(*) FROM (SELECT DISTINCT i, i::VARCHAR || repeat('x', 50) s FROM range(3000000) t(i))"
    assert run_query(q)[1] == [(3000000,)]
    assert list((tmp_path / "duckdb").iterdir()) == []
