"""LogicMonitor settings for the common generated.py registrar (see its hooks)."""
import re

from . import generated_ops as _ops

# A change is sent once, its redirect is not followed, and only a clear JSON (or 204) answer confirms it.
WRITE_KWARGS = {"strict_write": True}
EMPTY_WRITE_UNKNOWN = True  # an empty answer to a change confirms nothing
READ_POST_KWARGS = {"read_only": True}
PAGING_PARAMS = (("size", "offset"),)
FILE_BODY_KEYS = ("content", "fileContent", "installerFile")

_ADDS = frozenset(
    o["name"] for o in _ops.OPS
    if o["cls"] == "write" and o["method"] == "POST" and re.match(r"logicmonitor_(add|create)_", o["name"])
    and not re.search(r"note|import", o["name"])
)
ADDITIVE = _ADDS
# LogicMonitor answers a create with the new record, whose id is what the caller needs to undo or follow up.
# (the property creates answer with name/type/value, the async group create with a jobId)
ACK_ID = frozenset(n for n in _ADDS if n not in (
    "logicmonitor_add_device_property", "logicmonitor_add_device_group_property", "logicmonitor_add_dashboard_group_asynchronously"))
ACK_KEY = "id"

SECRET_TOOLS = {
    "logicmonitor_add_api_token_by_admin_id": "[write: creates an API token; the answer holds its access key, shown only once]",
    "logicmonitor_get_collector_download_token_by_id": "[sensitive data: returns the collector download token]",
}
