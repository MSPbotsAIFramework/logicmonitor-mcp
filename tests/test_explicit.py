# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Generated tools shipped switched off, over HTTP as a gateway or the Context Engine calls this server (T-725). Mocked transport only."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from logicmonitor_mcp.__main__ import _build_http_app
from logicmonitor_mcp.config import Settings
from logicmonitor_mcp.server import create_mcp_server
from logicmonitor_mcp.tools import explicit
from logicmonitor_mcp.tools.generated_ops import OPS

OPEN = {explicit.HEADER: "1"}
CREDS = {"X-LogicMonitor-Company": "acme", "X-LogicMonitor-Access-Id": "id", "X-LogicMonitor-Access-Key": "key"}


def _ops(cls):
    return [o["name"] for o in OPS if o["cls"] == cls]


@pytest.fixture
def rpc(monkeypatch):
    sent = []

    async def send(client, request, **kw):
        sent.append(request)
        return httpx.Response(200, json={"data": {}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    settings = Settings()
    mcp = create_mcp_server(settings, check_grant=explicit.opened)
    with TestClient(_build_http_app(mcp, settings)) as client:

        def call(method, params=None, headers=None):
            r = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={"Accept": "application/json, text/event-stream", **CREDS, **(headers or {})},
            )
            assert r.status_code == 200, r.text
            if r.headers["content-type"].startswith("text/event-stream"):
                data = next(line[5:] for line in r.text.splitlines() if line.startswith("data:"))
                return json.loads(data)["result"]
            return r.json()["result"]

        call.sent = sent
        yield call


def tools(result):
    return {t["name"]: t for t in result["tools"]}


def test_listed_only_with_the_header(rpc):
    before = tools(rpc("tools/list"))
    after = tools(rpc("tools/list", headers=OPEN))
    new = set(after) - set(before)
    assert new == {o["name"] for o in OPS} and new
    assert all(after[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: after[n] for n in before} == before
    assert set(tools(rpc("tools/list"))) == set(before)
    assert not set(before) & set(_ops("read"))  # no generated tool is visible without the header
    assert not rpc.sent


def test_a_generated_read_is_refused_without_the_header_and_runs_with_it(rpc):
    name = _ops("read")[0]
    refused = rpc("tools/call", {"name": name, "arguments": {}})
    assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent
    opened = rpc("tools/call", {"name": name, "arguments": {}}, OPEN)
    assert "Unknown tool" not in opened["content"][0]["text"]  # past the gate: it ran, or failed on its own arguments
    assert len(rpc.sent) <= 1


@pytest.mark.parametrize("cls", ["read", "restricted_read", "write", "high_risk"])
def test_every_class_is_listed_only_with_the_header_and_marked(rpc, cls):
    plain = tools(rpc("tools/list"))
    listed = tools(rpc("tools/list", headers=OPEN))
    assert set(_ops(cls)) <= set(listed) and not set(_ops(cls)) & set(plain)
    assert all(listed[n]["_meta"][explicit.MARK] is True for n in _ops(cls))
    for name in _ops(cls)[:3]:
        assert rpc("tools/call", {"name": name, "arguments": {}})["isError"]
    assert not rpc.sent


def test_secret_tool_is_listed_with_the_header_only(rpc):
    name = "logicmonitor_get_collector_download_token_by_id"
    assert name in tools(rpc("tools/list", headers=OPEN)) and name not in tools(rpc("tools/list"))
    assert tools(rpc("tools/list", headers=OPEN))[name]["description"].startswith("Returns a password / secret in plain text")
