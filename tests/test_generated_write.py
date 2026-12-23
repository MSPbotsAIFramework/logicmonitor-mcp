"""Write, delete, import, restricted-read and secret-returning generated tools (all served, all behind the explicit grant).

Every case uses a fake upstream (httpx.MockTransport); no network, no credentials.
"""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from logicmonitor_mcp import api_client as api
from logicmonitor_mcp.tools import generated as G
from logicmonitor_mcp.tools import generated_shape
from logicmonitor_mcp.tools.generated_ops import DROP_FIELDS, EFFECTS, OPS

ALL = ("read", "restricted_read", "write", "high_risk")
WRITES = [o for o in OPS if o["cls"] in ("write", "high_risk")]
RESTRICTED = [o for o in OPS if o["cls"] == "restricted_read"]
READS = [o for o in OPS if o["cls"] == "read"]
UNKNOWN = "may already have been carried out"


def _client(http):
    return lambda: api.LogicMonitorClient("acme", "id", "key")


@pytest.fixture
def upstream(monkeypatch):
    """Route the shared pooled client to a handler for the duration of a test."""
    def install(handler):
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        monkeypatch.setattr(api, "_http_client", http)
    return install


def _app():
    mcp = FastMCP("t")
    G.register(mcp, lambda: api.LogicMonitorClient("acme", "id", "key"), check_grant=lambda n: True,
               guard=generated_shape.guard, shape=generated_shape.shape, served=ALL)
    return mcp


APP = _app()


async def call(name, args):
    res = await APP.call_tool(name, args)
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(c.text for c in content)


def _val(p):
    t = p["type"]
    if t == "array":
        return [p["enum"][0]] if p.get("enum") else ["a"]
    if p.get("enum"):
        return p["enum"][0]
    return {"string": "v1", "integer": 7, "number": 1.5, "boolean": True, "object": {"k": "v"}}[t]


def _args(op, only_required=False):
    a = {p["py"]: _val(p) for p in op["params"] if p["req"] or not only_required}
    if op["body"]:
        a["body"] = {"file": "<x/>"} if op["body"]["kind"] == "multipart" else {"k": "v"}
    return a


def _err(text):
    return json.loads(text)["error"]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def fast(_):
        return None

    monkeypatch.setattr(api.asyncio, "sleep", fast)


def test_all_four_classes_are_served_and_counts():
    assert G.SERVED == ALL and not G.NEVER_SERVED
    assert len(OPS) == 403 and len(READS) + len(RESTRICTED) + len(WRITES) == 403
    assert len([o for o in OPS if o["method"] == "DELETE"]) == 43
    assert all(o["cls"] == "high_risk" for o in OPS if o["method"] == "DELETE")


def test_every_spec_operation_is_a_tool():
    import json as j
    import pathlib
    spec = pathlib.Path("/work/in/allspecs/logicmonitor-v3.oas.spec")
    if not spec.exists():
        pytest.skip("spec not available")
    want = {(m.upper(), p) for p, v in j.loads(spec.read_text())["paths"].items() for m in v if m in ("get", "post", "put", "patch", "delete")}
    assert want == {(o["method"], o["path"]) for o in OPS}


@pytest.mark.parametrize("op", WRITES, ids=lambda o: o["name"])
def test_description_says_what_changes_and_is_untested(op):
    tool = APP._tool_manager.get_tool(op["name"])
    assert "confirm" not in tool.parameters["properties"]
    assert EFFECTS[op["name"]] and EFFECTS[op["name"]] in tool.description
    assert "[not yet tested with a live account]" in tool.description
    assert tool.annotations.readOnlyHint is False and tool.meta["requiresExplicitGrant"] is True
    if op["method"] == "DELETE":
        assert "Permanently deletes" in tool.description and tool.annotations.destructiveHint is True


@pytest.mark.parametrize("op", RESTRICTED + READS, ids=lambda o: o["name"])
def test_read_tools_are_gated_and_untested(op):
    tool = APP._tool_manager.get_tool(op["name"])
    assert tool.meta["requiresExplicitGrant"] is True and tool.annotations.readOnlyHint is True
    assert "[not yet tested with a live account]" in tool.description
    assert ("[sensitive data" in tool.description) is (op["cls"] == "restricted_read")


def test_every_operation_is_registered_by_default():
    mcp = FastMCP("t")
    G.register(mcp, lambda: None, check_grant=lambda n: True)
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert names == {o["name"] for o in OPS}


@pytest.mark.asyncio
@pytest.mark.parametrize("op", WRITES, ids=lambda o: o["name"])
async def test_write_is_sent_once_with_a_signed_body(upstream, op):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": 5})

    upstream(handler)
    out = json.loads(await call(op["name"], _args(op)))
    assert len(seen) == 1 and seen[0].method == op["method"] and out == {"id": 5}
    assert seen[0].headers["authorization"].startswith("LMv1 id:") and seen[0].headers["x-version"] == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("op", WRITES, ids=lambda o: o["name"])
@pytest.mark.parametrize("status", [500, 503, 408, 302])
async def test_unclear_outcome_is_said_and_never_resent(upstream, op, status):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, headers={"Location": "https://evil.example/x"})

    upstream(handler)
    err = _err(await call(op["name"], _args(op)))
    assert len(seen) == 1 and seen[0].url.host != "evil.example"
    assert UNKNOWN in err["message"] and "do not run it again" in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.RemoteProtocolError])
async def test_timeout_or_disconnect_is_unknown(upstream, exc):
    seen = []

    def handler(request):
        seen.append(request)
        raise exc("x", request=request)

    upstream(handler)
    for op in (BYOID["deleteDeviceById"], BYOID["updateDevice"], BYOID["addDevice"]):
        err = _err(await call(op["name"], _args(op)))
        assert UNKNOWN in err["message"] and err["retryable"] is False
    assert len(seen) == 3


BYOID = {o["oid"]: o for o in OPS}


@pytest.mark.asyncio
async def test_connect_failure_says_not_sent(upstream):
    def handler(request):
        raise httpx.ConnectError("x", request=request)

    upstream(handler)
    op = BYOID["deleteDeviceById"]
    err = _err(await call(op["name"], _args(op)))
    assert "was not sent" in err["message"] and UNKNOWN not in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
async def test_429_is_not_executed_and_retryable_and_not_resent(upstream):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(429, json={"errorMessage": "slow down"}, headers={"Retry-After": "1"})

    upstream(handler)
    op = BYOID["patchDeviceById"] if "patchDeviceById" in BYOID else BYOID["patchDevice"]
    err = _err(await call(op["name"], _args(op)))
    assert len(seen) == 1 and err["retryable"] is True and err["code"] == "rate_limited"
    assert "Not carried out" in err["message"] and "send it again" in err["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [(400, "invalid_argument"), (401, "unauthorized"), (403, "unauthorized"),
                                         (404, "not_found"), (409, "conflict"), (422, "invalid_argument")])
async def test_other_4xx_gives_the_vendor_reason(upstream, status, code):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json={"errorCode": status, "errorMessage": "device 7 does not exist"})

    upstream(handler)
    op = BYOID["deleteDeviceById"]
    err = _err(await call(op["name"], _args(op)))
    assert len(seen) == 1 and err["code"] == ("invalid_argument" if code == "conflict" else code) and err["http_status"] == status
    assert "device 7 does not exist" in err["message"] and UNKNOWN not in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
async def test_204_is_done_but_empty_200_and_non_json_are_not_a_confirmation(upstream):
    op = BYOID["deleteDeviceById"]
    upstream(lambda r: httpx.Response(204))
    assert json.loads(await call(op["name"], _args(op))) == {"no_content": True}
    for resp in (httpx.Response(200), httpx.Response(200, text="<html>ok</html>", headers={"content-type": "text/html"})):
        upstream(lambda r, resp=resp: resp)
        err = _err(await call(op["name"], _args(op)))
        assert UNKNOWN in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
async def test_string_path_value_cannot_escape(upstream):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={}))
    op = BYOID["deleteDevicePropertyByName"]
    a = {p["py"]: "../x" if p["wire"] == "name" else _val(p) for p in op["params"]}
    assert "invalid_argument" in await call(op["name"], a) and not seen
    a = {p["py"]: "a b" if p["wire"] == "name" else _val(p) for p in op["params"]}
    await call(op["name"], a)
    assert seen[0].url.raw_path.decode().endswith("/properties/a%20b")


@pytest.mark.asyncio
async def test_import_sends_the_file_as_multipart_once(upstream):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": 1})

    upstream(handler)
    for oid, ext in (("importDataSource", ".xml"), ("importDataSourceJson", ".json")):
        op = BYOID[oid]
        out = await call(op["name"], {"body": {"file": "<datasource/>"}, **{p["py"]: _val(p) for p in op["params"] if p["req"]}})
        req = seen[-1]
        assert json.loads(out) == {"id": 1} and req.method == "POST" and req.url.path.endswith(op["path"])
        assert req.headers["content-type"].startswith("multipart/form-data") and f'filename="import{ext}"'.encode() in req.content
        assert b"<datasource/>" in req.content
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_import_needs_an_object_body(upstream):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={}))
    op = BYOID["importDataSource"]
    assert "invalid_argument" in await call(op["name"], {"body": {}})
    assert not seen


@pytest.mark.asyncio
async def test_generated_calls_ask_for_api_v3_and_the_old_get_does_not(upstream):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"items": []}))
    op = BYOID["getDeviceList"]
    await call(op["name"], {})
    assert seen[-1].headers["x-version"] == "3"
    await api.LogicMonitorClient("acme", "id", "key").get("/device/devices")
    assert "x-version" not in seen[-1].headers


@pytest.mark.asyncio
async def test_download_bytes_are_never_returned(upstream):
    upstream(lambda r: httpx.Response(200, content=b"\x00\x01secret-installer", headers={"content-type": "application/octet-stream"}))
    op = BYOID["getCollectorInstaller"]
    out = await call(op["name"], {p["py"]: _val(p) for p in op["params"] if p["req"]})
    assert "secret-installer" not in out and json.loads(out)["downloaded_bytes"] == 18


@pytest.mark.asyncio
async def test_post_query_read_is_not_a_change(upstream):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(500, json={"errorMessage": "x"})

    upstream(handler)
    op = BYOID["fetchDeviceInstancesData"]
    err = _err(await call(op["name"], _args(op)))
    assert op["cls"] == "read" and err["retryable"] is True and UNKNOWN not in err["message"]


def test_no_two_step_write_exists():
    assert all(len({p["py"] for p in o["params"]}) == len(o["params"]) for o in WRITES)  # one call each: no first step to report


# ---- withheld content ---------------------------------------------------------------------------------------------

SECRET = "TOPSECRET-value"


def _doc():
    d = {k: SECRET for k in DROP_FIELDS}
    d["safe"] = "visible"
    d["id"] = 3
    d["nested"] = [{"customProperties": [{"name": "ssh.pass", "value": SECRET}], "id": 3, "systemProperties": [
        {"name": "system.hostname", "value": "host1"}, {"name": "snmp.community", "value": SECRET},
        {"name": "wmi.pass", "value": SECRET}, {"name": "backup_pwd", "value": SECRET}]}]
    return d


@pytest.mark.parametrize("cls", ["restricted_read", "write", "high_risk"])
def test_withheld_fields_are_dropped_in_restricted_and_changing_answers(cls):
    out = G.render(_doc(), frozenset(), True)
    assert SECRET not in out
    assert "visible" in out and "system.hostname" in out and "host1" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("op", [o for o in RESTRICTED + WRITES if o["name"] not in ("logicmonitor_get_collector_download_token_by_id", "logicmonitor_add_api_token_by_admin_id")], ids=lambda o: o["name"])
async def test_tool_answers_never_carry_withheld_values(upstream, op):
    upstream(lambda r: httpx.Response(200, json=_doc()))
    out = await call(op["name"], _args(op))
    assert SECRET not in out and "visible" in out


def test_properties_with_secret_names_keep_their_value_out():
    doc = [{"name": n, "value": SECRET, "type": "custom"} for n in
           ("ssh.pass", "snmp.community", "snmp.authToken", "aws.secretkey", "api.key", "device.password")]
    doc.append({"name": "location", "value": "Berlin", "type": "custom"})
    out = G.render(doc, frozenset(), True)
    assert SECRET not in out and "Berlin" in out


RECLASSIFIED = [
    ("GET", "/setting/datasources"), ("GET", "/setting/datasources/{id}"), ("GET", "/setting/propertyrules"),
    ("GET", "/setting/diagnosticsources/{id}"), ("GET", "/setting/remediationsources"), ("GET", "/setting/configsources"),
    ("GET", "/dashboard/dashboards"), ("GET", "/dashboard/groups/{id}"), ("GET", "/setting/collector/collectors/{id}"),
    ("GET", "/device/devices/{id}"), ("GET", "/setting/admins"), ("GET", "/setting/admins/apitokens"),
    ("GET", "/website/websites"), ("GET", "/setting/collector/collectors/{id}/downloadToken"),
    ("GET", "/setting/collector/collectors/{collectorId}/installers/{osAndArch}"),
    ("GET", "/device/devices/{deviceId}/devicedatasources/{hdsId}/instances/{instanceId}/config"),
]


@pytest.mark.parametrize("method,path", RECLASSIFIED)
def test_reads_that_carry_secrets_are_restricted(method, path):
    op = next(o for o in OPS if (o["method"], o["path"]) == (method, path))
    assert op["cls"] == "restricted_read"


def test_dangerous_changes_are_high_risk():
    for oid in ("executeDebugCommand", "restartCollectorById", "addAdmin", "addRole", "addApiTokenByAdminId",
                "executeDiagnosticsManually", "executeRemediationManually", "addDataSourceById", "importDataSource"):
        op = BYOID.get(oid) or next(o for o in OPS if o["oid"].lower().startswith(oid.lower().rstrip("byid")))
        assert op["cls"] == "high_risk", oid


# ---- filters cannot reach withheld fields -------------------------------------------------------------------------

LISTS = [o for o in OPS if o["cls"] in ("read", "restricted_read") and any(p["wire"] == "filter" for p in o["params"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("flt", ['customProperties.value~"x"', 'name:"a",customProperties.name:"ssh.pass"', 'password~"a"',
                                 "script~abc", "inheritedProperties.value>1", 'accessKey:"x"', "ssh.pass:1", 'groovyScript~"x"'])
async def test_filter_naming_a_withheld_field_is_refused(upstream, flt):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"items": []}))
    op = BYOID["getDeviceList"]
    assert "invalid_argument" in await call(op["name"], {"filter": flt}) and not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", ["id,customProperties", "password", "id,name,bearerToken", "systemProperties,config"])
async def test_field_list_naming_a_withheld_field_is_refused(upstream, fields):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"items": []}))
    assert "invalid_argument" in await call(BYOID["getDeviceList"]["name"], {"fields": fields}) and not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("op", LISTS, ids=lambda o: o["name"])
async def test_ordinary_filter_goes_through_on_every_list(upstream, op):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"items": [{"id": 1}], "total": 1}))
    a = _args(op)
    a["filter"] = 'name~"web",id>3'
    out = await call(op["name"], a)
    assert "error" not in json.loads(out) and seen[-1].url.params["filter"] == 'name~"web",id>3'


# ---- paging -------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_next_page_is_explained(upstream):
    upstream(lambda r: httpx.Response(200, json={"items": [{"id": i} for i in range(10)], "total": 95}))
    out = json.loads(await call(BYOID["getDeviceList"]["name"], {"size": 10, "offset": 20}))
    assert "offset=30" in out["paging"] and len(out["items"]) == 10


@pytest.mark.asyncio
async def test_last_page_has_no_note(upstream):
    upstream(lambda r: httpx.Response(200, json={"items": [{"id": 1}], "total": 21}))
    out = json.loads(await call(BYOID["getDeviceList"]["name"], {"size": 10, "offset": 20}))
    assert "paging" not in out


@pytest.mark.asyncio
async def test_cut_page_says_how_to_continue(upstream):
    upstream(lambda r: httpx.Response(200, json={"items": [{"id": i} for i in range(120)], "total": 500}))
    out = json.loads(await call(BYOID["getDeviceList"]["name"], {"size": 120}))
    assert "size=25" in out["paging"] and "offset=0" in out["paging"] and len(out["items"]) == G.MAX_ITEMS + 1
    upstream(lambda r: httpx.Response(200, json={"items": [{"id": i, "t": "x" * 590} for i in range(50)], "total": 50}))
    out = json.loads(await call(BYOID["getAlertList"]["name"], {}))
    assert out.get("truncated") is True and "size=25" in out["paging"]


def test_server_registers_every_generated_tool():
    from logicmonitor_mcp.config import Settings
    from logicmonitor_mcp.server import create_mcp_server

    mcp = create_mcp_server(Settings(), check_grant=lambda n: True)
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert {o["name"] for o in OPS} <= names


SECRET_TOOLS = ("logicmonitor_add_api_token_by_admin_id", "logicmonitor_get_collector_download_token_by_id")


@pytest.mark.parametrize("name", SECRET_TOOLS)
def test_secret_tools_say_so_first(name):
    assert APP._tool_manager.get_tool(name).description.startswith("Returns a password / secret in plain text")
    assert not [t.name for t in APP._tool_manager.list_tools()
                if t.name not in SECRET_TOOLS and t.description.startswith("Returns a password / secret")]


@pytest.mark.asyncio
async def test_new_api_token_shows_its_key_once_and_only_there(upstream):
    token = {"id": 9, "accessId": "AID", "accessKey": "SECRETKEY123", "adminId": 2, "note": "n", "roles": ["x"]}
    upstream(lambda r: httpx.Response(200, json=token))
    out = await call("logicmonitor_add_api_token_by_admin_id", {"admin_id": "2", "body": {"note": "n"}})
    assert "SECRETKEY123" in out and "AID" in out
    for name in ("logicmonitor_update_api_token_by_admin_id", "logicmonitor_patch_api_token_by_admin_id"):
        upstream(lambda r: httpx.Response(200, json=token))
        other = await call(name, {"admin_id": "2", "apitoken_id": "9", "body": {"note": "n"}})
        assert "SECRETKEY123" not in other
    upstream(lambda r: httpx.Response(200, json={"total": 1, "items": [token]}))
    assert "SECRETKEY123" not in await call("logicmonitor_get_api_token_list", {})


@pytest.mark.asyncio
async def test_download_token_is_returned_by_its_tool_only(upstream):
    upstream(lambda r: httpx.Response(200, json={"data": {"token": "DLTOKEN42"}}))
    assert "DLTOKEN42" in await call("logicmonitor_get_collector_download_token_by_id", {"id": "3"})
    upstream(lambda r: httpx.Response(200, json={"id": 3, "token": "DLTOKEN42", "name": "c"}))
    assert "DLTOKEN42" not in await call("logicmonitor_get_collector_by_id", {"id": "3"})


@pytest.mark.asyncio
async def test_secret_is_not_in_the_error_text(upstream):
    upstream(lambda r: httpx.Response(500, text="server busy"))
    out = await call("logicmonitor_add_api_token_by_admin_id", {"admin_id": "2", "body": {"note": "n"}})
    assert "SECRETKEY123" not in out and UNKNOWN in out and json.loads(out)["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_more_secret_shapes_stay_out_of_device_answers(upstream):
    doc = {"id": 1, "displayName": "h", "systemProperties": [{"name": "snmp.privToken", "value": "PRIVSECRET"}, {"name": "ssh.key", "value": "PRIVSECRET"},
                                                           {"name": "gcp.serviceaccountkey", "value": "PRIVSECRET"}, {"name": "system.hostname", "value": "host1"}],
           "cmdline": "run --password PRIVSECRET", "HTTPBody": "user=a&password=PRIVSECRET"}
    upstream(lambda r: httpx.Response(200, json=doc))
    out = await call("logicmonitor_get_device_by_id", {"id": "1"})
    assert "PRIVSECRET" not in out and "host1" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("flt", ["systemProperties.value~x", "autoProperties.value:x", "customProperties[0].value:x"])
async def test_filter_on_property_values_is_refused(upstream, flt):
    upstream(lambda r: httpx.Response(200, json={"items": [], "total": 0}))
    assert "invalid_argument" in await call("logicmonitor_get_device_list", {"filter": flt})


def test_httpx_url_logging_is_off():
    import logging
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


@pytest.mark.asyncio
async def test_more_secret_pair_names_and_fields_are_withheld(upstream):
    names = ("snmpv3.privpass", "authpass", "cisco.enable", "psk", "rocommunity", "tls.pem", "keytab", "jwt", "ldap.bindpw")
    doc = {"id": 1, "displayName": "h", "systemProperties": [{"name": n, "value": "PAIRSECRET"} for n in names] + [{"name": "system.hostname", "value": "host1"}],
           "eriDiscoveryConfig": {"winCmdline": "PAIRSECRET"}, "raw_response": "PAIRSECRET"}
    upstream(lambda r: httpx.Response(200, json=doc))
    out = await call("logicmonitor_get_device_by_id", {"id": "1"})
    assert "PAIRSECRET" not in out and "host1" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("flt", [" systemProperties . value :a", "!systemProperties.value", "eriDiscoveryConfig.winCmdline:x"])
async def test_filter_bypass_forms_are_refused(upstream, flt):
    upstream(lambda r: httpx.Response(200, json={"items": [], "total": 0}))
    assert "invalid_argument" in await call("logicmonitor_get_device_list", {"filter": flt})


@pytest.mark.asyncio
@pytest.mark.parametrize("flt", ["name:x||customProperties.value~a", "name:x||password:a", "name:x&&password:a", "name:x;password:a",
                                 "password:a||name:x", 'name:"a||b",password:a', "name:x||!systemProperties.value", "name:x && accessKey~y",
                                 'name:"x||password:a', "name:x,id>1||(token:a)"])
async def test_filter_guard_checks_every_part_of_the_filter(upstream, flt):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"items": [], "total": 0}))
    assert "invalid_argument" in await call("logicmonitor_get_device_list", {"filter": flt}) and not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("flt", ['name:"a||password:b"', "name:x||id>3", 'name~"web"&&id>:2;displayName:y', "name:x,id:1||id:2"])
async def test_filter_guard_lets_ordinary_or_and_filters_through(upstream, flt):
    upstream(lambda r: httpx.Response(200, json={"items": [], "total": 0}))
    assert "error" not in json.loads(await call("logicmonitor_get_device_list", {"filter": flt}))


@pytest.mark.asyncio
async def test_filter_group_string_is_guarded(upstream):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"items": [], "total": 0}))
    assert "invalid_argument" in await call("logicmonitor_get_admin_list", {"filter_group_string": "name:x||password:a"}) and not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,doc", [
    ("logicmonitor_get_collector_download_token_by_id", {"id": "3"}, {"data": {"token": "T" * 2500}}),
    ("logicmonitor_add_api_token_by_admin_id", {"admin_id": "2", "body": {"note": "n"}}, {"id": 9, "accessId": "AID", "accessKey": "K" * 2500}),
])
async def test_secret_tools_return_long_values_whole(upstream, name, args, doc):
    upstream(lambda r: httpx.Response(200, json=doc))
    out = await call(name, args)
    assert ("T" * 2500 in out) or ("K" * 2500 in out)


@pytest.mark.asyncio
@pytest.mark.parametrize("arg", [{"filter": 'value~"h*"'}, {"fields": "name,display"}])
async def test_property_lists_refuse_bare_value_and_display(upstream, arg):
    seen = []
    upstream(lambda r: seen.append(r) or httpx.Response(200, json={"total": 0, "items": []}))
    out = await call("logicmonitor_get_device_property_list", {"device_id": "1", **arg})
    assert "withheld" in out and not seen


@pytest.mark.asyncio
async def test_property_create_without_id_is_not_reported_unknown(upstream):
    upstream(lambda r: httpx.Response(200, json={"name": "site", "type": "custom", "value": "hq", "inheritList": []}))
    out = await call("logicmonitor_add_device_property", {"device_id": "1", "body": {"name": "site", "value": "hq"}})
    assert UNKNOWN not in out and "Result unknown" not in out
