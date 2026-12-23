"""LogicMonitor specifics for generated tools: paging text for list answers, and a check that filters cannot reach withheld fields."""
import json
import re
from typing import Any

from . import generated as G

# Query parameters that name fields: a filter, a field list, a sort order. They may not name a withheld field, or the answer
# (a count, an order, a match) would tell what the withheld value is.
_FIELD_PARAMS = frozenset(("filter", "fields", "sort", "netflowFilter", "customColumns"))
_OPERATOR = re.compile(r"""^\s*[+-]?\s*([A-Za-z0-9_.\[\]]+)\s*(?:!?[:~]|[<>]=?|:|$)""")


def _withheld(name: str) -> bool:
    head = re.split(r"[.\[]", name.strip())[0].lower()
    if re.search(r"properties(\[\d+\])?\.(value|display)", name.lower()):  # the values of property lists are withheld
        return True
    parts = [x.lower() for x in re.split(r"[.\[\]]", name.strip()) if x]
    return head in G.DROP_FIELDS or any(x in G.DROP_FIELDS for x in parts) or bool(G.DROP_PATTERN.search(name)) or G._secret_name(head)


def _names(param: str, text: str):
    if param in ("fields", "customColumns", "sort"):
        yield from (part for part in re.split(r"[,\s]+", text) if part.strip("+-"))
        return
    for part in text.split(","):  # filter expression: field<operator>value, comma separated
        m = _OPERATOR.match(re.sub(r"\s*([.\[\]])\s*", r"\1", part).lstrip(" !"))
        if m:
            yield m.group(1)


async def guard(op: dict, kw: dict, client) -> str | None:
    if op["cls"] not in ("read", "restricted_read"):
        return None
    for p in op["params"]:
        v = kw.get(p["py"])
        if p["loc"] != "query" or p["wire"] not in _FIELD_PARAMS or not isinstance(v, str):
            continue
        for name in _names(p["wire"], v.lstrip("+-") if p["wire"] == "sort" else v):
            if _withheld(name.strip("+-")):
                return G.error_envelope("invalid_argument", f"'{name}' is withheld by this server (secrets, scripts, configuration "
                                        f"text and custom properties); remove it from {p['wire']}.")
    return None


def _items(data: Any):
    if isinstance(data, dict) and isinstance(data.get("data"), dict):  # v1-style envelope
        data = data["data"]
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data, data["items"]
    return data, None


# The only tools that return a secret: it is shown once, here, and nowhere else.
_PLAIN = {"logicmonitor_add_api_token_by_admin_id": ("accessKey", "accessId", "id", "adminName", "adminId", "note", "status", "createdOn"),
          "logicmonitor_get_collector_download_token_by_id": None}


def _plain(op: dict, data: Any) -> str | None:
    keep = _PLAIN[op["name"]]
    box = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    if keep is not None and isinstance(box, dict):
        box = {k: box[k] for k in keep if k in box}
    return json.dumps(box, ensure_ascii=False, separators=(",", ":"))


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["name"] in _PLAIN and isinstance(data, (dict, str)):
        return _plain(op, data)
    if op["method"] != "GET" or not isinstance(data, dict):
        return None
    box, items = _items(data)
    if items is None:
        return None
    out = json.loads(G.render(data, frozenset(p["py"] for p in op["params"])))
    paged = any(p["py"] == "offset" for p in op["params"])
    offset = kw.get("offset") or 0
    size = kw.get("size") or 50
    total = box.get("total")
    got = len(items)
    cut = (out.get("truncated") is True and "partial" in out) or got > G.MAX_ITEMS
    notes = []
    if cut:
        if paged:
            notes.append(f"This page was cut to fit. Repeat the call with size={min(25, G.MAX_ITEMS)} and offset={offset} "
                         "to see every row of it, then continue with the next offset.")
        else:
            notes.append("This answer was cut to fit. Narrow it with the filters.")
    more = isinstance(total, int) and (total < 0 or offset + got < total)
    if paged and more and got and not cut:
        notes.append(f"More rows exist (total {total if total >= 0 else 'unknown'}). "
                     f"For the next page repeat the same call with offset={offset + got}.")
    if notes:
        out["paging"] = " ".join(notes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
