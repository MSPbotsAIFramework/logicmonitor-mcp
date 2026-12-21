from collections.abc import Callable
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .._json import dump_json_capped
from ..api_client import LogicMonitorClient, LogicMonitorError
from ._common import DEFAULT_PAGE_SIZE, NO_TOKEN, clamp_size

RecordId = Annotated[
    int,
    Field(strict=True, ge=1, le=2147483647, description="ID returned by the report or group list."),
]
Offset = Annotated[
    int, Field(strict=True, ge=0, le=2147483647, description="Offset of the visible list page.")
]


def _payload(response: object) -> dict | None:
    if not isinstance(response, dict):
        return None
    if "status" in response:
        status = response["status"]
        if not ((type(status) is int and status in (0, 200)) or status == "200"):
            return None
        if "data" not in response:
            return None
    payload = response.get("data", response)
    return payload if isinstance(payload, dict) else None


async def _summary(client: LogicMonitorClient | None, route: str, key: int, offset: int) -> str:
    if client is None:
        return NO_TOKEN
    missing = LogicMonitorError(404, "Report or group unavailable.").to_envelope()
    try:
        # Keep legacy list semantics; only the detail endpoint opts into v3.
        page = await client.get(route, params={"size": DEFAULT_PAGE_SIZE, "offset": offset})
        data = _payload(page)
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return missing
        matches = [
            r
            for r in items[:DEFAULT_PAGE_SIZE]
            if isinstance(r, dict) and type(r.get("id")) is int and r["id"] == key
        ]
        if len(matches) != 1 or not isinstance(matches[0].get("name"), str):
            return missing
        detail = _payload(await client.get(f"{route}/{key}", params={"v": 3}))
        if (
            not isinstance(detail, dict)
            or type(detail.get("id")) is not int
            or detail["id"] != key
            or detail.get("name") != matches[0]["name"]
        ):
            return missing
        return dump_json_capped({"id": key, "name": detail["name"]})
    except LogicMonitorError as exc:
        return LogicMonitorError(exc.status_code, "Report or group unavailable.").to_envelope()


def register(mcp: FastMCP, client_factory: Callable[[], LogicMonitorClient | None]) -> None:

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def logicmonitor_get_reports(
        size: Annotated[
            int, Field(description="Page size (default 50, max 1000).")
        ] = DEFAULT_PAGE_SIZE,
        offset: Annotated[int, Field(description="Pagination offset (default 0).")] = 0,
        filter: Annotated[str | None, Field(description="LogicMonitor filter expression.")] = None,
        fields: Annotated[
            str | None, Field(description="Comma-separated list of fields to return.")
        ] = None,
    ) -> str:
        """List reports configured for the portal."""
        client = client_factory()
        if client is None:
            return NO_TOKEN
        try:
            result = await client.get(
                "/report/reports",
                params={
                    "size": clamp_size(size),
                    "offset": offset,
                    "filter": filter,
                    "fields": fields,
                },
            )
            return dump_json_capped(result)
        except LogicMonitorError as e:
            return e.to_envelope()

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def logicmonitor_get_report_groups(
        size: Annotated[
            int, Field(description="Page size (default 50, max 1000).")
        ] = DEFAULT_PAGE_SIZE,
        offset: Annotated[int, Field(description="Pagination offset (default 0).")] = 0,
        filter: Annotated[str | None, Field(description="LogicMonitor filter expression.")] = None,
    ) -> str:
        """List report groups configured for the portal."""
        client = client_factory()
        if client is None:
            return NO_TOKEN
        try:
            result = await client.get(
                "/report/groups",
                params={"size": clamp_size(size), "offset": offset, "filter": filter},
            )
            return dump_json_capped(result)
        except LogicMonitorError as e:
            return e.to_envelope()

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
        meta={"category": "reports", "tags": ["reports", "summary"]},
    )
    async def logicmonitor_get_report_summary(report_id: RecordId, offset: Offset = 0) -> str:
        """Check a visible report ID and return its name without running the report."""
        return await _summary(client_factory(), "/report/reports", report_id, offset)

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
        meta={"category": "reports", "tags": ["reports", "groups"]},
    )
    async def logicmonitor_get_report_group_summary(group_id: RecordId, offset: Offset = 0) -> str:
        """Check a visible report group ID and return its name."""
        return await _summary(client_factory(), "/report/groups", group_id, offset)
