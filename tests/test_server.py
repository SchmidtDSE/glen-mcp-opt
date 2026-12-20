import json

import pytest
from starlette.testclient import TestClient

from glen_opt.server import create_app, mcp

pytestmark = pytest.mark.anyio


async def test_tools_listed():
    names = {t.name for t in await mcp.list_tools()}
    assert names == {"modeling_guide", "check_model", "solve_model", "list_solvers", "plan_projects"}


async def test_check_model_accepts_object_and_string():
    spec = {"variables": {"x": {"ub": 3}}, "objective": {"sense": "max", "expr": "x"}}
    for arg in (spec, json.dumps(spec)):
        r = await mcp.call_tool("check_model", {"spec": arg})
        out = json.loads(r.content[0].text)
        assert out["ok"] and out["class"] == "LP" and out["solvable"]


async def test_solve_model_tool():
    spec = {"variables": {"x": {"ub": 3}}, "objective": {"sense": "max", "expr": "2*x"}}
    r = await mcp.call_tool("solve_model", {"spec": spec, "time_limit": 5})
    out = json.loads(r.content[0].text)
    assert out["status"] == "optimal" and out["objective"] == 6


async def test_modeling_guide():
    r = await mcp.call_tool("modeling_guide", {})
    assert "## Patterns" in r.content[0].text


def test_healthz():
    with TestClient(create_app()) as c:
        assert c.get("/healthz").text == "ok"


def test_auth_off_without_tokens():
    with TestClient(create_app(tokens={})) as c:
        assert c.post("/mcp", json={}).status_code != 401


def test_auth_requires_token():
    with TestClient(create_app(tokens={"glen": "s3cret"})) as c:
        assert c.get("/healthz").text == "ok"
        assert c.post("/mcp", json={}).status_code == 401
        assert c.post("/mcp", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = c.post("/mcp", headers={"Authorization": "Bearer s3cret", "Accept": "application/json, text/event-stream"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert ok.status_code == 200 and "solve_model" in ok.text
        # Browsers send preflights without the token; CORS answers them.
        pre = c.options("/mcp", headers={"Origin": "https://example.org", "Access-Control-Request-Method": "POST",
                                         "Access-Control-Request-Headers": "authorization,content-type"})
        assert pre.status_code == 200


def test_tokens_from_env(tmp_path, monkeypatch):
    from glen_opt import auth
    (tmp_path / "glen").write_text("abc\n")
    (tmp_path / ".hidden").write_text("x")
    monkeypatch.setenv("MCP_AUTH_TOKENS_DIR", str(tmp_path))
    assert auth.tokens_from_env() == {"glen": "abc"}
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("MCP_AUTH_TOKENS_DIR", str(empty))
    with pytest.raises(SystemExit):
        auth.tokens_from_env()


async def test_busy_when_slots_full(monkeypatch):
    import asyncio

    from glen_opt import server
    monkeypatch.setattr(server, "_slots", asyncio.Semaphore(0))
    spec = {"variables": {"x": {"ub": 3}}, "objective": {"sense": "max", "expr": "x"}}
    out = json.loads((await mcp.call_tool("solve_model", {"spec": spec})).content[0].text)
    assert out["status"] == "busy"
