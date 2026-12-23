"""LogicMonitor specifics for generated tools: paging text for list answers, and a check that filters cannot reach withheld fields."""
import json
import re
from typing import Any

from . import generated as G

# Query parameters that name fields: a filter, a field list, a sort order. They may not name a withheld field, or the answer
# (a count, an order, a match) would tell what the withheld value is.
_FIELD_PARAMS = frozenset(("filter", "fields", "sort", "netflowFilter", "filterGroupString", "customColumns"))
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'")
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.\[\]]*")
_COMPARED = re.compile(r"([A-Za-z_][A-Za-z0-9_.\[\]]*)\s*(?:!?[:~]|[<>]=?:?)")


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
    # Filter expression: field<operator>value joined by , || && ; and so on. Quoted values are dropped, then every name that is
    # compared anywhere is checked. A stray quote makes the text unreadable, so then every word counts as a name.
    bare = _QUOTED.sub("0", re.sub(r"\s*([.\[\]])\s*", r"\1", text))
    if '"' in bare or "'" in bare:
        yield from _TOKEN.findall(bare)
        return
    for m in _COMPARED.finditer(bare):
        yield m.group(1)
    for piece in re.split(r"[,;|&()]+", bare):  # a piece that starts with a bare name ("!name") counts too
        m = _TOKEN.match(piece.lstrip(" !"))
        if m:
            yield m.group(0)


async def guard(op: dict, kw: dict, client) -> str | None:
    if op["cls"] not in ("read", "restricted_read"):
        return None
    for p in op["params"]:
        v = kw.get(p["py"])
        if p["loc"] != "query" or p["wire"] not in _FIELD_PARAMS or not isinstance(v, str):
            continue
        for name in _names(p["wire"], v.lstrip("+-") if p["wire"] == "sort" else v):
            bare = name.strip("+-").lower()
            if _withheld(name.strip("+-")) or (re.search(r"/properties(/\{[^}]+\})?$", op["path"]) and bare.split(".")[-1] in ("value", "display")):
                return G.error_envelope("invalid_argument", f"'{name}' is withheld by this server (secrets, scripts, configuration "
                                        f"text and custom properties); remove it from {p['wire']}.")
    return None


def _items(data: Any):
    if isinstance(data, dict) and isinstance(data.get("data"), dict):  # v1-style envelope
        data = data["data"]
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data, data["items"]
    return data, None


def shape(op: dict, kw: dict, data: Any) -> str | None:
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
