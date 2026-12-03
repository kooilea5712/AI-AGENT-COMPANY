"""Cầu nối Claude gói Pro: hàng chờ, định tuyến LLMClient, máy trạng thái, và MCP server chạy thật (stdio) với backend riêng."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import external, health, settings
from app.db import DB
from app.jobs import machine as m
from app.llm.client import LLMClient

ROOT = Path(__file__).resolve().parents[2]
TOOLS = [{"type": "function", "function": {"name": "read_file", "description": "đọc", "parameters": {"type": "object", "properties": {"path": {}}}}}]


@pytest.fixture(autouse=True)
def fresh_broker(monkeypatch):
    monkeypatch.setattr(external, "broker", external.Broker())


def use_pro(*roles):
    settings.update({"roles": {r: [{"connection": "claude-pro", "model": "claude-pro"}] for r in roles}})


def no_network(monkeypatch):
    async def post(*a):
        raise AssertionError("vai dùng gói Pro không được gọi API")
    monkeypatch.setattr(LLMClient, "_post", staticmethod(post))


def test_pro_connection_needs_no_key():
    use_pro("director")
    c = settings.candidates("director")[0]
    assert c["skip"] is None and c["api_key"] == ""
    pub = settings.public()["connections"]["claude-pro"]
    assert pub["is_mcp"] and not pub["needs_key"]


async def test_llm_call_waits_for_claude_and_returns_tool_calls(monkeypatch):
    use_pro("director")
    no_network(monkeypatch)
    msgs = [{"role": "system", "content": "vai giám đốc"}, {"role": "user", "content": "đọc file"}]
    call = asyncio.create_task(LLMClient().chat("director", msgs, TOOLS))
    r = await external.broker.take(5)
    assert "vai giám đốc" in external.render(r) and "read_file(path)" in external.render(r)
    assert await external.broker.take(0) is None                      # đã giao thì không giao trùng
    with pytest.raises(ValueError):
        external.broker.reply(r["id"], tool_calls=[{"name": "rm_rf", "arguments": {}}])      # công cụ ngoài danh sách
    with pytest.raises(ValueError):
        external.broker.reply(r["id"], content="  ")
    external.broker.reply(r["id"], tool_calls=[{"name": "read_file", "arguments": {"path": "a.txt"}}])
    out = await call
    assert out["connection"] == "claude-pro" and out["usage"] is None
    assert json.loads(out["message"]["tool_calls"][0]["function"]["arguments"]) == {"path": "a.txt"}
    assert external.broker.pending == {}
    with pytest.raises(KeyError):
        external.broker.reply(r["id"], content="muộn")


def test_later_turns_only_send_new_results_unless_full():
    r = {"id": "x", "role": "director", "job_id": "j", "tools": [], "messages": [
        {"role": "system", "content": "CHI-DAN-DAI"}, {"role": "user", "content": "viec"},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "content": "NOI-DUNG-FILE"}]}
    assert "NOI-DUNG-FILE" in external.render(r) and "CHI-DAN-DAI" not in external.render(r)
    assert "CHI-DAN-DAI" in external.render(r, full=True)


async def test_cancelled_job_leaves_no_orphan_and_timeout_falls_through(monkeypatch):
    use_pro("director")
    call = asyncio.create_task(LLMClient().chat("director", [{"role": "user", "content": "x"}]))
    await external.broker.take(5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert external.broker.pending == {}
    monkeypatch.setattr(external, "TIMEOUT", 0.05)
    with pytest.raises(Exception, match="Mở Claude"):
        await LLMClient().chat("director", [{"role": "user", "content": "x"}])


async def test_unanswered_delivery_is_redelivered(monkeypatch):
    call = asyncio.create_task(external.broker.ask("director", [{"role": "user", "content": "x"}], None, "j"))
    first = await external.broker.take(5)
    monkeypatch.setattr(external, "REDELIVER_AFTER", 0)
    await asyncio.sleep(0.02)
    assert (await external.broker.take(0))["id"] == first["id"]
    external.broker.reply(first["id"], content="xong")
    assert (await call)["content"] == "xong"


async def test_real_job_intake_is_answered_by_claude(tmp_path, monkeypatch):
    """Máy trạng thái thật: bước tiếp nhận dùng gói Pro, câu trả lời qua hàng chờ đẩy job đi tiếp."""
    use_pro("director")
    no_network(monkeypatch)
    settings.update({"autopilot": False})
    monkeypatch.setattr(LLMClient, "budget_guard", None)      # móc cấp lớp có thể còn trỏ vào app.main của test khác
    monkeypatch.setattr(LLMClient, "usage_sink", None)
    o = m.Orchestrator(DB(tmp_path / "t.sqlite"), LLMClient(), tmp_path / "jobs", tmp_path / "l.md")
    jid = o.create_job("viết script đổi tên ảnh")
    run = asyncio.create_task(o.run(jid))
    r = await external.broker.take(5)
    assert r, (o.get(jid)["state"], o.get(jid).get("error"))
    assert r["job_id"] == jid and "đổi tên ảnh" in external.render(r)
    external.broker.reply(r["id"], content="CÂU HỎI: ảnh định dạng nào?")
    await asyncio.wait_for(run, 10)
    assert o.get(jid)["state"] == m.WAITING_ANSWER


async def test_role_check_does_not_hang_waiting_for_claude():
    use_pro("director")
    r = await asyncio.wait_for(health._role_check("director"), 2)
    assert r["ok"] is False and "Claude" in r["error"]
    await external.broker.take(0)
    assert (await health._role_check("director"))["ok"] is True


def test_external_api(tmp_path, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.sqlite")
    import importlib
    import app.main as main
    importlib.reload(main)
    c = TestClient(main.app)
    assert c.get("/external/next").json() == {"request": None}
    assert c.get("/external/status").json()["listening"] is True
    assert c.post("/external/reply", json={"request_id": "nope", "content": "x"}).status_code == 404
    assert c.get("/external/next?request_id=nope").status_code == 404
    s = c.get("/settings").json()
    assert s["mcp"]["script"].endswith("studio_mcp.py") and Path(s["mcp"]["script"]).is_file()
    pro = next(p for p in s["presets"] if p["id"] == "pro")
    r = c.put("/settings", json={"roles": pro["roles"]}).json()
    assert r["roles"]["director"] == [{"connection": "claude-pro", "model": "claude-pro"}]
    assert all(x["connection"] != "anthropic" for lst in r["roles"].values() for x in lst)      # không còn vai nào dùng API


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_mcp_server_end_to_end(tmp_path):
    """Chạy thật: backend riêng (DB/jobs/cài đặt tạm, không đụng dữ liệu của người dùng) + MCP server qua stdio, client MCP đóng vai Claude."""
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client

    data = tmp_path / "data"
    data.mkdir()
    pro = [{"connection": "claude-pro", "model": "claude-pro"}]
    (data / "settings.json").write_text(json.dumps({"roles": {"director": pro}, "autopilot": False}), encoding="utf-8")
    port = free_port()
    env = {**os.environ, "DB_PATH": str(tmp_path / "db.sqlite"), "JOBS_DIR": str(tmp_path / "jobs"), "STUDIO_DATA_DIR": str(data),
           "SANDBOX_MODE": "local", "PYTHONIOENCODING": "utf-8"}
    log = open(tmp_path / "backend.log", "wb")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], cwd=ROOT / "backend",
                              env=env, stdout=log, stderr=log)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(base + "/jobs", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        params = mcp.StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_server" / "studio_mcp.py")],
                                           env={**env, "STUDIO_URL": base})
        async with stdio_client(params) as (read, write):
            async with mcp.ClientSession(read, write) as s:
                info = await s.initialize()
                assert "Giám đốc" in info.instructions
                names = {t.name for t in (await s.list_tools()).tools}
                assert {"studio_next_request", "studio_reply", "studio_job", "studio_send_message"} <= names

                async def call(name, **args):
                    r = await s.call_tool(name, args)
                    assert not r.isError, r.content[0].text
                    return r.content[0].text

                jid = (await call("studio_create_job", description="viết script đổi tên ảnh")).split()[3].rstrip(".")
                turn = await call("studio_next_request", wait_seconds=20)
                assert "đổi tên ảnh" in turn
                rid = turn.split("request_id: ")[1].split()[0]
                await call("studio_reply", request_id=rid, content="CÂU HỎI: ảnh định dạng nào?")
                for _ in range(50):
                    if "waiting_answer" in await call("studio_list_jobs"):
                        break
                    await asyncio.sleep(0.2)
                detail = await call("studio_job", job_id=jid)
                assert "waiting_answer" in detail and "ảnh định dạng nào" in detail
                assert "log.md" in await call("studio_read_file", job_id=jid)
                bad = await s.call_tool("studio_reply", {"request_id": "khongco", "content": "x"})
                assert bad.isError and "không còn chờ" in bad.content[0].text
    finally:
        server.terminate()
        server.wait(10)
        log.close()
