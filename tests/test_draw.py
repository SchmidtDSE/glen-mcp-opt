"""plan_projects writes each plan's cells to S3 and returns SQL that reads them (PLAN_OUTPUT_S3)."""

import io
import os
import tempfile

import duckdb
import pytest

from glen_opt import draw
from glen_opt.server import plan_projects_sync
from test_grown import UNITS as GROWN_UNITS
from test_projects import UNITS


@pytest.fixture
def puts(monkeypatch):
    sent = {}
    monkeypatch.setattr(draw, "OUTPUT", "s3://public-output/glen-opt/plans")
    monkeypatch.setattr(draw, "_put", lambda bucket, key, body: sent.__setitem__((bucket, key), body))
    return sent


def _rows(body: bytes, sql: str) -> list[tuple]:
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "plan.parquet")
        open(path, "wb").write(body)
        con = duckdb.connect()
        con.execute("LOAD h3")
        uri = sql.split("read_parquet('")[1].split("'")[0]
        return con.execute(sql.replace(uri, path)).fetchall()


def test_ring_plan_file(puts):
    r = plan_projects_sync(UNITS, n=3, k=1)
    g = r["greedy"]
    assert g["draw_sql"].startswith("SELECT h8, h0, proj, score FROM read_parquet('s3://public-output/glen-opt/plans/")
    assert g["draw_file"].endswith(".parquet") and "register_hex_tiles" in r["draw"]
    (bucket, key), body = next(iter(puts.items()))
    assert bucket == "public-output" and key.startswith("glen-opt/plans/") and g["draw_file"].endswith(key)
    rows = _rows(body, g["draw_sql"])
    assert len(rows) == 3 * 7 and {p for _, _, p, _ in rows} == {1, 2, 3}
    con = duckdb.connect()
    con.execute("LOAD h3")
    seed1 = g["projects"][0]["seed"]
    ring = {x for (x,) in con.execute(f"SELECT unnest(h3_grid_disk(h3_string_to_h3('{seed1}'), 1))").fetchall()}
    assert {h for h, _, p, _ in rows if p == 1} == ring
    assert all(h0 == con.execute(f"SELECT h3_cell_to_parent({h}::UBIGINT, 0)::BIGINT").fetchone()[0]
               for h, h0, _, _ in rows[:3])


def test_grown_plan_file_matches_cells(puts):
    r = plan_projects_sync(GROWN_UNITS, n=4, k=1, shape="grown")
    g = r["greedy"]
    rows = _rows(puts[("public-output", g["draw_file"].split("public-output/")[1])], g["draw_sql"])
    con = duckdb.connect()
    con.execute("LOAD h3")
    for p in g["projects"]:
        want = {con.execute(f"SELECT h3_string_to_h3('{c}')").fetchone()[0] for c in p["cells"]}
        assert {h for h, _, proj, _ in rows if proj == p["rank"]} == want


def test_compare_writes_each_plan(puts):
    r = plan_projects_sync(UNITS, n=5, k=1, method="compare")
    assert "draw_sql" in r["greedy"] and "draw_sql" in r["highs"]
    assert 1 <= len(puts) <= 2  # identical plans share one file


def test_failed_write_keeps_plan(monkeypatch):
    def fail(*a):
        raise OSError("connection refused")
    monkeypatch.setattr(draw, "OUTPUT", "s3://public-output/glen-opt/plans")
    monkeypatch.setattr(draw, "_put", fail)
    r = plan_projects_sync(UNITS, n=2, k=1)
    assert r["ok"] and r["greedy"]["projects"] and "draw_sql" not in r["greedy"]
    assert "connection refused" in r["greedy"]["draw_error"]


def test_off_without_output():
    r = plan_projects_sync(UNITS, n=2, k=1)
    assert "draw_sql" not in r["greedy"] and "draw_error" not in r["greedy"]
    assert "register_hex_tiles" not in r["draw"]
