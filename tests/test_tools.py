"""tools/list snapshot + error-envelope mapping tests.

No network calls: tool enumeration goes through FastMCP's in-process
list_tools(), and the error-code mapping is tested directly against
LogicMonitorError, independent of any real HTTP request.
"""

import pytest

from logicmonitor_mcp.api_client import LogicMonitorError
from logicmonitor_mcp.config import Settings
from logicmonitor_mcp.server import create_mcp_server

EXPECTED_TOOLS = {
    "logicmonitor_get_devices": set(),
    "logicmonitor_get_device_groups": set(),
    "logicmonitor_get_device_properties": {"device_id"},
    "logicmonitor_get_device_datasources": {"device_id"},
    "logicmonitor_get_device_datasource_data": {"device_id", "source_id"},
    "logicmonitor_get_alerts": set(),
    "logicmonitor_get_alert_detail": {"alert_id"},
    "logicmonitor_get_alert_rules": set(),
    "logicmonitor_get_users": set(),
    "logicmonitor_get_roles": set(),
    "logicmonitor_get_reports": set(),
    "logicmonitor_get_report_summary": {"report_id"},
    "logicmonitor_get_report_group_summary": {"group_id"},
    "logicmonitor_get_report_groups": set(),
    "logicmonitor_get_sdts": set(),
}


@pytest.mark.asyncio
async def test_tools_list_snapshot():
    mcp = create_mcp_server(Settings())
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    from logicmonitor_mcp.tools.generated_ops import OPS

    assert not (names & {o["name"] for o in OPS}), "generated tools must be default-off"
    assert names == set(EXPECTED_TOOLS), f"unexpected tool set: {names}"

    by_name = {t.name: t for t in tools}
    for name, expected_required in EXPECTED_TOOLS.items():
        tool = by_name[name]
        required = set(tool.inputSchema.get("required", []))
        assert required == expected_required, f"{name}: required={required}"
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True
        assert len(tool.description or "") <= 500, f"{name}: description too long"
        first_line = (tool.description or "").strip().splitlines()[0]
        assert len(first_line) <= 100, f"{name}: first line too long: {first_line!r}"


@pytest.mark.asyncio
async def test_service_instructions_present_and_bounded():
    mcp = create_mcp_server(Settings())
    assert mcp.instructions
    assert len(mcp.instructions) <= 1500


@pytest.mark.parametrize(
    "status_code,expected_code,expected_retryable",
    [
        (0, "upstream_error", True),
        (400, "invalid_argument", False),
        (401, "unauthorized", False),
        (403, "unauthorized", False),
        (404, "not_found", False),
        (422, "invalid_argument", False),
        (429, "rate_limited", True),
        (500, "upstream_error", True),
        (503, "upstream_error", True),
    ],
)
def test_error_envelope_mapping(status_code, expected_code, expected_retryable):
    import json

    err = LogicMonitorError(status_code, "boom")
    envelope = json.loads(err.to_envelope())
    assert envelope["error"]["code"] == expected_code
    assert envelope["error"]["retryable"] is expected_retryable
    assert envelope["error"]["message"] == "boom"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/report/reports", "/report/groups"])
@pytest.mark.parametrize(
    "mode", ["direct", "legacy", "hidden", "renamed", "wrong", "error", "outside"]
)
async def test_visible_summary(path, mode):
    import json
    from unittest.mock import AsyncMock, call

    from logicmonitor_mcp.tools.reports import _summary

    row = {"id": 1, "name": "Monthly", "description": "omit"}
    items = [row]
    if mode == "outside":
        items = [{}] * 50 + items
    listing = {"items": [] if mode == "hidden" else items}
    if mode == "legacy":
        listing = {"status": 0, "data": listing}
    detail = {**row}
    if mode == "wrong":
        detail["id"] = True
    if mode == "renamed":
        detail["name"] = "Other"
    client = AsyncMock()
    client.get.side_effect = [
        listing,
        LogicMonitorError(403, "omit") if mode == "error" else detail,
    ]
    result = json.loads(await _summary(client, path, 1, 30))
    if mode in ("legacy", "direct"):
        assert result == {"id": 1, "name": "Monthly"}
    else:
        assert "error" in result and "omit" not in str(result)
    expected = [call(path, params={"size": 50, "offset": 30})]
    if mode not in ("hidden", "outside"):
        expected.append(call(path + "/1", params={"v": 3}))
    assert client.get.await_args_list == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/report/reports", "/report/groups"])
@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("status", [0, 200, "200", False, True, 200.0, "0", " 200", 403, None])
async def test_summary_status(path, detail, status):
    import json
    from unittest.mock import AsyncMock

    from logicmonitor_mcp.tools.reports import _summary

    row = {"id": 7, "name": "Report", "description": "excluded"}
    page = {"items": [row]}
    client = AsyncMock()
    client.get.side_effect = [
        {"status": 200 if detail else status, "data": page},
        {"status": status, "data": row} if detail else row,
    ]
    result = json.loads(await _summary(client, path, 7, 0))
    if (type(status) is int and status in (0, 200)) or status == "200":
        assert result == {"id": 7, "name": "Report"}
    else:
        assert "error" in result and client.get.await_count == 1 + int(detail)
    assert "excluded" not in str(result)
