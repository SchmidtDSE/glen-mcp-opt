"""A chosen plan's cells as a parquet file in S3, so a map can draw it from SQL.

A plan of 50 grown areas has about 1,850 cells: too many for the LLM to copy into a query. With
PLAN_OUTPUT_S3 set (for example s3://public-output/glen-opt/plans), plan_projects writes each plan
it returns to `<PLAN_OUTPUT_S3>/<hash>.parquet` and returns a `draw_sql` that reads it, which the
app passes to duckdb-geo's register_hex_tiles. The file is named by a hash of its rows, so the same
plan is written once.

The write is an anonymous PUT: public-output accepts one, and expires every object after 30 days
(boettiger-lab/glen-ops, k8s/public-output-bucket-policy.json). It goes through a DuckDB connection
of its own, never the locked one that runs callers' SQL.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import urllib.request

import duckdb

OUTPUT = os.environ.get("PLAN_OUTPUT_S3", "").rstrip("/")


def _put(bucket: str, key: str, body: bytes) -> None:
    endpoint = os.environ.get("S3_DEFAULT_ENDPOINT", "rook-ceph-rgw-nautiluss3.rook")
    use_ssl = os.environ.get("S3_DEFAULT_USE_SSL") or ("false" if endpoint.startswith("rook") else "true")
    scheme = "https" if use_ssl == "true" else "http"
    req = urllib.request.Request(f"{scheme}://{endpoint}/{bucket}/{key}", data=body, method="PUT",
                                 headers={"Content-Type": "application/vnd.apache.parquet"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status not in (200, 201):
            raise OSError(f"PUT returned HTTP {r.status}")


def plan_file(areas: list[tuple[int, str, float, list[str] | None]], k: int) -> dict:
    """Write one plan. `areas` holds (rank, seed, score, cells); cells None means the seed's k-ring.

    Returns {"draw_sql": ..., "draw_file": ...}, {} when PLAN_OUTPUT_S3 is unset, or
    {"draw_error": ...} when the write fails; a plan is returned either way."""
    if not OUTPUT or not areas:
        return {}
    rows = sorted([(rank, seed, score, cells) for rank, seed, score, cells in areas])
    digest = hashlib.sha256(json.dumps([rows, k]).encode()).hexdigest()[:32]
    bucket, _, prefix = OUTPUT.removeprefix("s3://").partition("/")
    key = f"{prefix + '/' if prefix else ''}{digest}.parquet"
    try:
        con = duckdb.connect(":memory:")
        con.execute("LOAD h3")
        con.execute("CREATE TABLE a (proj INTEGER, seed VARCHAR, score DOUBLE, cells VARCHAR[])")
        con.executemany("INSERT INTO a VALUES (?, ?, ?, ?)", rows)
        res = con.execute("SELECT h3_get_resolution(h3_string_to_h3(seed)) FROM a LIMIT 1").fetchone()[0]
        col = f"h{res}"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "plan.parquet")
            con.execute(f"""
                COPY (
                  SELECT c AS {col}, h3_cell_to_parent(c, 0)::BIGINT AS h0, proj, score
                  FROM (SELECT proj, score, h3_string_to_h3(x) AS c
                        FROM (SELECT proj, score, UNNEST(cells) AS x FROM a WHERE cells IS NOT NULL)
                        UNION ALL
                        SELECT proj, score, UNNEST(h3_grid_disk(h3_string_to_h3(seed), {int(k)})) AS c
                        FROM a WHERE cells IS NULL)
                  ORDER BY h0, {col}
                ) TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)""")
            con.close()
            with open(path, "rb") as f:
                _put(bucket, key, f.read())
    except (duckdb.Error, OSError) as e:
        return {"draw_error": f"could not write the plan's cells: {str(e).splitlines()[0][:200]}"}
    uri = f"s3://{bucket}/{key}"
    return {"draw_sql": f"SELECT {col}, h0, proj, score FROM read_parquet('{uri}')", "draw_file": uri}
