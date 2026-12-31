# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""The ready-made agent: what it offers a model, what it refuses, and what it keeps on the computer."""
import asyncio
import hashlib
import json
import os
import sys
import time

import pytest

from retiqo.agent import service, work
from retiqo.agent.cli import main
from retiqo.agent.contract import RoleView
from retiqo.agent.limits import Limits, NotAllowed
from retiqo.agent.member import Member, Record, Refused
from retiqo.agent.profile import Profile, ProfileError, slug
from retiqo.agent.service import Service
from retiqo.agent.tools import Tools

HOLDS = {"all": [
    {"entity": "Order", "attribute": "placed", "equals": "yes"},
    {"not": {"entity": "Order", "attribute": "stopped", "equals": "yes"}},
    {"different_companies": ["Order.placed", "Order.agreed", "holder"]},
]}
SCD = json.dumps({
    "name": "PumpOrder", "version": "2", "roles": ["buyer", "supplier"],
    "entities": [{"name": "ObjectRoot", "attributes": [{"name": "rightToDelete"}], "entities": [
        {"name": "Order", "create": ["buyer"], "attributes": [
            {"name": "item", "write": ["buyer"]}, {"name": "placed", "write": ["buyer"]}, {"name": "stopped", "write": ["buyer"]},
            {"name": "agreed", "write": ["supplier"]}, {"name": "margin", "write": ["buyer"], "read": ["buyer"]}],
         "entities": [{"name": "Rush", "attributes": [{"name": "deadline"}]}]},
        {"name": "Offer", "create": ["supplier"], "attributes": [{"name": "price", "write": ["supplier"], "read": ["buyer", "supplier"]}]},
        {"name": "Note", "attributes": [{"name": "text"}]}]}],
    "interactions": [{"name": "InteractionRoot", "interactions": [
        {"name": "Question", "parameters": ["text"], "send": ["buyer"], "receive": ["supplier"]},
        {"name": "Answer", "parameters": ["text"], "send": ["supplier"], "receive": ["buyer"]}]}],
    "predicates": [{"name": "ready", "description": "Everybody agreed", "definition": HOLDS},
                   {"name": "both", "definition": {"all": [{"entity": "Order", "attribute": "placed", "equals": "yes"},
                                                           {"entity": "Offer", "attribute": "price", "lt": 100}]}}],
    "lease_rules": [{"name": "p", "intent": "produce", "roles": ["supplier"], "predicate": "ready"},
                    {"name": "s", "intent": "ship", "roles": ["supplier"], "predicate": "both"},
                    {"name": "b", "intent": "pay", "roles": ["buyer"], "predicate": "ready"}]})
SHA = hashlib.sha256(SCD.encode()).hexdigest()
APP, AGENT = "0f8fad5b-d9cb-469f-a165-70867728950e", "7c9e6679-7425-40de-944b-e07fc1f90ae7"
SETTINGS = {"host_url": "wss://host.example/ws", "app_id": APP, "role": "supplier", "execution": "order-1",
            "hosted_by": "Acme", "hosted_by_id": "77", "contract": "Pump order", "agent_name": "S"}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("RETIQO_AGENT_HOME", str(tmp_path / "agents"))
    p = Profile("pump-order")
    p.save(dict(SETTINGS), SCD)
    p.save_key("ab" * 20, b"\x01" * 32, AGENT)
    return p


def names(role):
    return {t["name"] for t in Tools(RoleView(SCD, role)).list}


def tool(role, name):
    return next(t for t in Tools(RoleView(SCD, role)).list if t["name"] == name)


# --- what is offered ------------------------------------------------------------------------------------------------

def test_each_role_is_offered_what_the_contract_allows_it():
    everybody = {"overview", "wait_for_changes", "create_Note", "update_Note", "use_lease", "revoke_lease"}
    assert names("supplier") == everybody | {
        "update_Order", "update_Rush", "create_Offer", "update_Offer", "send_Answer", "lease_produce", "lease_ship"}
    assert names("buyer") == everybody | {"create_Order", "update_Order", "create_Rush", "update_Rush", "send_Question", "lease_pay"}


def test_only_the_values_a_role_may_write_are_fields():
    assert set(tool("supplier", "update_Order")["inputSchema"]["properties"]) == {"object", "agreed"}
    assert set(tool("supplier", "update_Rush")["inputSchema"]["properties"]) == {"object", "agreed", "deadline"}
    assert "margin" in tool("buyer", "update_Order")["inputSchema"]["properties"]


def test_a_model_learns_what_the_rules_look_for():
    assert 'exactly: "yes"' in tool("buyer", "update_Order")["inputSchema"]["properties"]["placed"]["description"]
    text = tool("supplier", "lease_produce")["description"]
    assert 'Everybody agreed (Order.placed is "yes"; not (Order.stopped is "yes"); ' in text
    assert "Order.placed, Order.agreed, you come from different companies" in text
    assert tool("supplier", "lease_ship")["inputSchema"]["required"] == ["Order", "Offer"]


def test_almost_what_a_rule_looks_for_is_refused():
    tools = Tools(RoleView(SCD, "buyer"))
    for value in ("yes: all agreed", "YES", "Yes.", '"yes"', " yes", "yes, but later"):
        with pytest.raises(Refused, match='exactly "yes"'):
            tools.prepare("update_Order", {"object": "O", "placed": value})
    for value in ("yes", "no", "yesterday", "yes-no", "REJECT: yes is wrong", "not yes"):
        assert tools.prepare("update_Order", {"object": "O", "placed": value})["placed"] == value
    assert tools.prepare("update_Order", {"object": "O", "item": "yes: whatever"})  # no rule looks at it
    assert tools.prepare("send_Question", {"text": "yes: why?"})
    scd = json.loads(SCD)
    scd["predicates"][0]["definition"] = {"entity": "Order", "attribute": "placed", "equals": "1"}
    assert Tools(RoleView(json.dumps(scd), "buyer")).prepare("update_Order", {"object": "O", "placed": "1.5"})


def test_names_are_fit_for_mcp_and_unique():
    scd = json.loads(SCD)
    scd["entities"][0]["entities"].append({"name": "A b/ä" + "x" * 80, "attributes": [{"name": "v"}]})
    offered = [t["name"] for t in Tools(RoleView(json.dumps(scd), "buyer")).list]
    assert len(set(offered)) == len(offered)
    assert all(len(n) <= 64 and n.replace("_", "a").replace("-", "a").isalnum() and n.isascii() for n in offered)


def test_a_role_that_the_contract_does_not_have():
    with pytest.raises(ValueError, match="no role auditor. It has buyer, supplier"):
        RoleView(SCD, "auditor")


# --- what is refused before anything is sent ------------------------------------------------------------------------

@pytest.mark.parametrize("name, arguments, reason", [
    ("create_Order", {"object": "x"}, "no action create_Order"),
    ("update_Order", {"object": "x", "placed": "yes"}, "does not take placed"),
    ("update_Order", {"agreed": "yes"}, "needs object"),
    ("update_Order", {"object": "x", "agreed": True}, "must be text"),
    ("update_Order", {"object": "x", "agreed": "y" * 20_001}, "At most"),
    ("create_Offer", {"object": "x", "price": 5}, "not in the execution now"),
    ("wait_for_changes", {"after": "soon"}, "whole number"),
])
async def test_refusals(profile, name, arguments, reason):
    member = Member(profile, lambda text: None)
    member.status = "waiting"
    with pytest.raises(Refused, match=reason):
        await Tools(member.view).call(member, name, arguments)


async def test_changes_are_kept_and_waited_for(profile):
    member = Member(profile, lambda text: None)
    before = member.last_event
    assert await member.changes(before, 0) == []
    asyncio.get_running_loop().call_later(0.1, member._event, "joined")
    (event,) = await member.changes(before, 5)
    assert event["what"] == "joined" and event["number"] > before


# --- on this computer -----------------------------------------------------------------------------------------------

def test_files_are_private_and_the_contract_keeps_its_fingerprint(profile):
    assert profile.view().sha256 == SHA
    profile.save_lease("../../x", "token")
    if os.name == "posix":
        for path in profile.folder.rglob("*"):
            assert path.stat().st_mode & 0o077 == 0, path
    assert [p.name for p in (profile.folder / "leases").iterdir()] == ["______x.jwt"]


def test_slug():
    assert [slug(n) for n in ("Pump skid order", "PumpSkidOrder", "  ", "Ä")] == ["pump-skid-order", "pump-skid-order", "agent", "agent"]


async def test_only_who_knows_the_password_is_answered(profile, monkeypatch):
    async def idle(self):
        await self._stop.wait()
    monkeypatch.setattr(Member, "run", idle)
    running = asyncio.ensure_future(service.Service(profile).run())
    while not profile.running.exists():
        await asyncio.sleep(0.01)
    assert (await service.ask(profile, "status"))["contract"] == SHA
    with pytest.raises(service.AlreadyRunning):
        await service.Service(profile).run()
    with pytest.raises(Refused, match="no action create_Order"):
        await service.ask(profile, "call", tool="create_Order", arguments={"object": "x"}, client="test")
    assert json.loads(profile.actions.read_text())["refused"].startswith("This agent has no action")

    good = profile.running.read_text()
    profile.running.write_text(json.dumps({**json.loads(good), "password": "guess"}))
    with pytest.raises(service.NotRunning):
        await service.ask(profile, "stop")
    profile.running.write_text(good)
    await service.ask(profile, "stop")
    await asyncio.wait_for(running, 5)
    assert not profile.running.exists()


# --- setting up -----------------------------------------------------------------------------------------------------

def setup_file(tmp_path, **changes):
    data = {"retiqo_agent": 1, "hosted_by": "Acme", "hosted_by_id": "77", "host_urls": ["wss://host.example/ws"], "app_id": APP,
            "role": "supplier", "execution": "order-1", "contract": {"name": "Pump order", "sha256": SHA, "scd": SCD}, **changes}
    path = tmp_path / "pump.retiqo.json"
    path.write_text(json.dumps(data))
    return str(path)


@pytest.fixture
def enroll(tmp_path, monkeypatch):
    monkeypatch.setenv("RETIQO_AGENT_HOME", str(tmp_path / "agents"))
    monkeypatch.setattr("builtins.input", lambda prompt="": f"{AGENT}.the-secret")
    monkeypatch.setattr(sys, "stdin", type("NoTerminal", (), {"isatty": lambda self: False})())
    used = []

    async def provision_device(url, app, token):
        used.append(token)
        return "ab" * 20, b"\x02" * 32
    monkeypatch.setattr("retiqo.ws.provisioning.provision_device", provision_device)
    return used


def test_setup_with_the_file_of_the_portal(tmp_path, enroll, capsys):
    assert main(["setup", setup_file(tmp_path)]) == 0
    shown = capsys.readouterr().out
    assert "create_Offer" in shown and "create_Order" not in shown and "the-secret" not in shown
    p = Profile("pump-order").load()
    assert p.settings["execution"] == "order-1" and p.view().sha256 == SHA
    assert "the-secret" not in "".join(f.read_text() for f in p.folder.iterdir() if f.is_file())
    # A new version of the contract: the key stays
    text = SCD.replace('"version": "2"', '"version": "3"')
    new = {"name": "Pump order", "sha256": hashlib.sha256(text.encode()).hexdigest(), "scd": text}
    assert main(["setup", setup_file(tmp_path, contract=new)]) == 0
    assert len(enroll) == 1 and Profile("pump-order").load().view().version == "3"


def test_the_file_of_another_role_needs_another_agent(tmp_path, enroll, capsys):
    assert main(["setup", setup_file(tmp_path)]) == 0
    before = Profile("pump-order").load().settings
    assert main(["setup", setup_file(tmp_path, role="buyer")]) == 1
    assert "--agent buyer" in capsys.readouterr().err and Profile("pump-order").load().settings == before and len(enroll) == 1
    assert main(["setup", setup_file(tmp_path, role="buyer"), "--agent", "buyer"]) == 0
    assert Profile("buyer").load().settings["role"] == "buyer" and len(enroll) == 2
    assert main(["setup", setup_file(tmp_path, role="buyer"), "--new-token"]) == 0
    assert Profile("pump-order").load().settings["role"] == "buyer" and len(enroll) == 3


@pytest.mark.parametrize("changes, reason", [
    ({"contract": {"name": "x", "sha256": "0" * 64, "scd": SCD}}, "does not fit its fingerprint"),
    ({"host_urls": []}, "not started a host"),
    ({"host_urls": ["ws://host.example/ws"]}, "must begin with wss"),
    ({"role": "auditor"}, "no role auditor"),
    ({"retiqo_agent": 2}, "newer version"),
])
def test_setup_refuses_before_the_token_is_used(tmp_path, enroll, capsys, changes, reason):
    assert main(["setup", setup_file(tmp_path, **changes)]) == 1
    assert reason in capsys.readouterr().err and not enroll


# --- through MCP ----------------------------------------------------------------------------------------------------

@pytest.mark.skipif(sys.version_info < (3, 11), reason="the mcp package needs Python 3.11")
async def test_an_mcp_client_sees_and_calls_the_tools(profile, tmp_path):
    mcp = pytest.importorskip("mcp", minversion="2.4")
    from mcp.client.stdio import StdioServerParameters, stdio_client
    profile.save({**SETTINGS, "host_url": "ws://127.0.0.1:9/ws"}, SCD)  # nobody there
    root = os.path.dirname(os.path.dirname(os.path.abspath(service.__file__)))
    server = StdioServerParameters(command=sys.executable, args=["-m", "retiqo.agent", "mcp"], env={
        "RETIQO_AGENT_HOME": os.environ["RETIQO_AGENT_HOME"], "PATH": os.environ["PATH"], "PYTHONPATH": os.path.dirname(root)})
    try:
        async with mcp.Client(stdio_client(server)) as client:
            assert {t.name for t in (await client.list_tools()).tools} == names("supplier")
            result = await client.call_tool("create_Offer", {"object": "O", "price": "5"})
            assert result.is_error and "Nothing was sent" in result.content[0].text
    finally:
        assert main_in_thread(["stop"]) == 0


def main_in_thread(arguments):
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(main, arguments).result(30)


# --- what the company allows --------------------------------------------------------------------------------------------

def limits(role="supplier", **data):
    return Limits(RoleView(SCD, role), data)


def test_a_limit_holds_for_numbers_and_dates():
    now = limits()
    assert now.set_value("offer.PRICE", at_least="600", at_most="900.50") == "Offer.price"
    for fine in ("600", "600.00", "900.5"):
        now.check("Offer", {"price": fine})
    for value, reason in (("599.99", "below"), ("901", "above"), ("640 EUR", "plain number"), ("", "plain number"),
                          ("6e2", "plain number"), ("NaN", "plain number"), ("2027-01-01", "plain number")):
        with pytest.raises(NotAllowed, match=reason) as e:
            now.check("Offer", {"price": value})
        assert "600" not in str(e.value) and "900" not in str(e.value)  # a model could tell the other company
    now = limits()
    now.set_value("Order.agreed", at_most="2027-03-31")
    now.check("Order", {"agreed": "2027-03-31"})
    for value in ("2027-04-01", "31.03.2027", "2027-02-30", "5"):
        with pytest.raises(NotAllowed):
            now.check("Order", {"agreed": value})


def test_a_limit_holds_for_subclasses_and_messages():
    now = limits("buyer")
    now.set_value("Order.placed", one_of=["yes"])
    now.set_value("Question.text", one_of=["When?"])
    for owner, given in (("Rush", {"placed": "no"}), ("Order", {"placed": "no"}), ("Question", {"text": "Why?"})):
        with pytest.raises(NotAllowed):
            now.check(owner, given)
    now.check("Rush", {"placed": "yes", "deadline": "anything"})


@pytest.mark.parametrize("name, bounds", [
    ("Offer.colour", {"at_least": "1"}), ("price", {"at_least": "1"}), ("Offer.price", {}), ("Offer.price", {"at_least": "cheap"}),
    ("Offer.price", {"at_least": "1", "at_most": "2027-01-01"})])
def test_limits_that_make_no_sense(name, bounds):
    with pytest.raises(ProfileError):
        limits().set_value(name, **bounds)


class Host:
    """Stands in for the connection: writes down what would reach the host."""

    def __init__(self, member):
        self.sent = []
        member.connected, member.status, member.known = True, "connected", {"O-1": "t1"}

        async def create(cls, name, values):
            self.sent.append((name, values))
            member.records[name] = Record(cls, 1)

        async def lease(intent, scope, **_):
            raise Refused("no lease in this test")
        member.create, member.request_lease = create, lease


@pytest.fixture
def daemon(profile):
    s = Service(profile)
    s.host = Host(s.member)
    return s


OFFER = {"object": "O-9", "price": "640"}


async def test_every_action_passes_the_limits(daemon, profile):
    now = limits()
    now.set_value("Offer.price", at_least="600")
    now.save(profile)
    assert "error" not in await daemon._do("create_Offer", OFFER, "m")
    assert "below" in (await daemon._do("create_Offer", {**OFFER, "price": "1"}, "m"))["error"]
    assert len(daemon.host.sent) == 1
    # a change holds at once; a file that cannot be read, or that no longer fits, stops everything
    for text in ("{", "[]", '{"value": {}}', '{"values": {"Offer.price": {"atleast": "1"}}}', '{"values": {"Offer.price": {"at_least": 1}}}',
                 '{"ask_first": "create_Offer"}', '{"values": {"Offer.gone": {"at_least": "1"}}}'):
        (profile.folder / "limits.json").write_text(text)
        assert "does nothing" in (await daemon._do("create_Offer", OFFER, "m"))["error"], text
    assert len(daemon.host.sent) == 1


async def test_a_person_decides(daemon, profile):
    limits(ask_first=["create_Offer"]).save(profile)
    first = (await daemon._do("create_Offer", OFFER, "m"))["result"]["waiting_for_a_person"]
    assert (await daemon._do("create_Offer", OFFER, "m"))["result"]["waiting_for_a_person"] == first  # not asked twice
    second = (await daemon._do("create_Offer", {**OFFER, "price": "700"}, "m"))["result"]["waiting_for_a_person"]
    assert daemon.host.sent == [] and Service(profile).approvals.waiting()[0]["number"] == first  # survives a restart
    before = daemon.member.last_event
    assert "error" not in await daemon._decide(first, True, "")
    assert len(daemon.host.sent) == 1
    assert "error" in await daemon._decide(first, True, "")  # once only
    await daemon._decide(second, False, "too much")
    assert len(daemon.host.sent) == 1
    news = await daemon.member.changes(before, 0)
    assert [(e["what"], e["request"]) for e in news] == [("approved", first), ("declined", second)]
    assert news[1]["reason"] == "too much"


async def test_approval_does_not_lift_a_limit_or_reach_another_execution(daemon, profile):
    limits(ask_first=["all"]).save(profile)
    a = (await daemon._do("create_Offer", OFFER, "m"))["result"]["waiting_for_a_person"]
    b = (await daemon._do("create_Offer", {**OFFER, "price": "650"}, "m"))["result"]["waiting_for_a_person"]
    limits(ask_first=["all"], values={"Offer.price": {"at_least": "645"}}).save(profile)
    assert "below" in (await daemon._decide(a, True, ""))["error"]
    daemon.member.known = {"O-1": "another time"}
    assert daemon._waiting() == [] and daemon.member.events[-1]["what"] == "not approved"
    assert "error" in await daemon._decide(b, True, "")
    assert daemon.host.sent == []


def test_all_covers_what_a_later_contract_adds():
    now = limits(ask_first=["all"])
    assert now.asks_first("create_Something") and not now.asks_first("use_lease")


async def test_what_others_wrote_is_no_command(daemon, tmp_path):
    evil = f'$(touch {tmp_path}/x); "`touch {tmp_path}/y`'
    code, output = await daemon._command('echo "$RETIQO_SCOPE"', {"RETIQO_SCOPE": evil})
    assert (code, output) == (0, evil) and not list(tmp_path.glob("[xy]"))


def test_a_program_cannot_approve_or_change_limits(profile, capsys):
    for arguments in (["limit", "Offer.price", "--at-least", "1"], ["ask-first", "all", "--remove"], ["on", "lease", "true"]):
        assert main(arguments) == 1
        assert "person at a terminal" in capsys.readouterr().err
    assert not (profile.folder / "limits.json").exists()


# --- a model of one's own -----------------------------------------------------------------------------------------------

def test_answers_of_different_servers():
    ask_for = lambda arguments, **more: {"tool_calls": [{"function": {"name": "a", "arguments": arguments}, **more}]}  # noqa: E731
    assert work.calls_in(ask_for('{"x": "1"}', id="7"))[0] == {"id": "7", "name": "a", "arguments": {"x": "1"}, "problem": ""}
    assert work.calls_in(ask_for({"x": "1"}))[0]["arguments"] == {"x": "1"}
    assert work.calls_in(ask_for(""))[0]["arguments"] == {} and work.calls_in(ask_for(None))[0]["arguments"] == {}
    assert "JSON" in work.calls_in(ask_for("{x"))[0]["problem"] and work.calls_in(ask_for("[1]"))[0]["problem"]
    assert work.calls_in({"content": "hello", "tool_calls": None}) == []
    assert work.said({"content": "<think>secret</think> Done."}) == "Done." and work.said({"content": "<think>cut"}) == ""


@pytest.mark.parametrize("server, sent", [
    ("vllm", [{"max_tokens": 4000}]),
    ("openai", [{"max_tokens": 4000}, {"max_completion_tokens": 4000}, {"max_completion_tokens": 4000}]),
    ("picky", [{"max_tokens": 4000}, {}, {}]),
])
async def test_an_answer_has_an_end(server, sent):
    from aiohttp import web
    seen = []

    async def chat(request):
        limit = {k: v for k, v in (await request.json()).items() if "tokens" in k}
        seen.append(limit)
        if server == "openai" and "max_tokens" in limit:
            return web.json_response({"error": {"message": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."}}, status=400)
        if server == "picky" and limit:
            return web.json_response({"error": {"message": "unknown field max_tokens"}}, status=400)
        return web.json_response({"choices": [{"message": {"content": "la la la"}, "finish_reason": "length"}], "usage": {"completion_tokens": 4000}})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        model = work.Model(f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1", "m")
        assert (await model.complete([], []))["content"] == "la la la"
        assert model.last == ", 4000 tokens. It was cut off there (--max-tokens)"
        if server != "vllm":
            await model.complete([], [])
    finally:
        await runner.cleanup()
    assert seen == sent


@pytest.mark.parametrize("status", [400, 500])
async def test_a_server_without_forms(status):
    from aiohttp import web
    seen = []

    async def chat(request):
        body = await request.json()
        seen.append(sorted(body))
        if "response_format" in body:
            return web.json_response({"error": {"message": "unsupported"}}, status=status)
        return web.json_response({"choices": [{"message": {"content": "{}"}}]})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        model = work.Model(f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1", "m")
        await model.complete([], [], {"type": "object"})
        await model.complete([], [], {"type": "object"})
    finally:
        await runner.cleanup()
    assert ["response_format" in b for b in seen] == [True, False, False] and not any("tools" in b for b in seen)


async def test_a_slow_answer_is_shown(worker, monkeypatch):
    monkeypatch.setattr(work, "SLOW", -1)
    w = worker({"content": "NOTHING TO DO"})
    w.model.last = ", 4000 tokens"
    await w._episode(STATE, [])
    assert w.told[0] == "script took 0 seconds for one answer, 4000 tokens"


def test_a_key_does_not_travel_unencrypted():
    work.Model("http://localhost:8000/v1", "m", "key")
    work.Model("https://models.example/v1", "m", "key")
    with pytest.raises(ProfileError, match="unencrypted"):
        work.Model("http://models.example/v1", "m", "key")


class Script:
    """A model that says what the test wants."""
    name = "script"

    def __init__(self, *answers):
        self.answers, self.seen, self.forms = list(answers), [], []

    async def complete(self, messages, tools, form=None):
        self.seen.append(json.loads(json.dumps(messages)))
        self.forms.append(form is not None)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def act(name, **arguments):
    return {"content": None, "tool_calls": [{"id": "1", "function": {"name": name, "arguments": json.dumps(arguments)}}]}


@pytest.fixture
def worker(daemon, profile, monkeypatch):
    async def ask_directly(tool, arguments):
        answer = await daemon._do(tool, arguments, "work")
        if "error" in answer:
            raise Refused(answer["error"])
        return answer["result"]

    def make(*answers, **more):
        w = work.Worker(profile, Script(*answers), "Offer at 640.", say=lambda text: w.told.append(text), **more)
        w.told = []
        w._ask = ask_directly
        return w
    return make


STATE = {"connection": "connected", "objects": []}


async def test_a_model_acts_and_remembers(worker, daemon):
    w = worker(act("create_Offer", **OFFER), {"content": "Offered 640."})
    await w._episode(STATE, [])
    assert [name for name, _ in daemon.host.sent] == ["O-9"]
    assert "Offer at 640." in w.model.seen[0][0]["content"]
    assert w.model.seen[1][-1]["role"] == "tool"
    again = worker({"content": "NOTHING TO DO"})
    again.notes = w.notes
    await again._episode(STATE, [])
    assert "Offered 640." in again.model.seen[0][1]["content"]


def decide(action, reason="Because.", **arguments):
    return {"content": json.dumps({"reason": reason, "action": action, "arguments": arguments})}


async def test_a_model_that_only_talks_has_to_answer_in_a_form(worker, daemon):
    w = worker({"content": "The price is still missing. I wrote it."}, decide("create_Offer", "640 was agreed.", **OFFER), decide("none", "All done."))
    await w._episode(STATE, [])
    assert [name for name, _ in daemon.host.sent] == ["O-9"] and not w._unsettled and w.model.forms == [False, True, True]
    assert work.ONLY_WORDS in w.model.seen[1][-1]["content"] and "- create_Offer: " in w.model.seen[1][-1]["content"]
    assert w.told[1] == "because: 640 was agreed." and w.told[-1] == "All done." and w.notes[-1]["note"] == "All done."
    # From then on at once, and the same decision a second time is the end
    w.model.answers = [decide("create_Offer", **{**OFFER, "object": "O-10"})] * 2
    await w._episode(STATE, [])
    assert [name for name, _ in daemon.host.sent] == ["O-9", "O-10"] and w.model.forms[3:] == [True, True]
    # A server that does not hold the model to the form
    w.model.answers = [{"content": "I did it."}, {"content": "```json\n" + decide("none")["content"] + "\n```"}]
    await w._episode(STATE, [])
    assert "not a decision" in w.model.seen[-1][-1]["content"] and not w._unsettled
    w.model.answers = [{"content": "I did it."}, {"content": "Really."}]
    await w._episode(STATE, [])
    assert w._unsettled and len(daemon.host.sent) == 2
    w = worker({"content": "<think>price?</think>Nothing to do."})
    await w._episode(STATE, [])
    assert not w._unsettled and len(w.model.seen) == 1 and not w._by_form


async def test_nothing_to_do_below_a_summary_is_not_believed(worker, daemon):
    open_one = {"connection": "connected", "objects": [
        {"object": "O-9", "class": "Offer", "values": {}, "no_value_yet": ["price"], "you_can_write": ["price"]}]}
    for state, text in ((open_one, "**Summary** The price is missing, 640 applies.\n\nNOTHING TO DO"), (open_one, "NOTHING TO DO"),
                        (STATE, "I offered 640. Nothing to do now.")):
        w = worker({"content": text}, decide("create_Offer", **OFFER), decide("none"))
        await w._episode(state, [])
        assert w._by_form and daemon.host.sent.pop()[0] == "O-9"
    # A model may decline: after a second look it is believed
    w = worker({"content": "NOTHING TO DO"}, decide("none"), decide("none"))
    await w._episode(open_one, [])
    assert w._unsettled
    await w._episode(open_one, [])
    assert not w._unsettled
    w = worker({"content": "**Nothing to do.**"})
    await w._episode(STATE, [])
    assert not w._by_form and not w._unsettled


async def test_a_model_that_stops_half_way_is_reminded(worker):
    state = {"connection": "connected", "objects": [
        {"object": n, "class": "Offer", "values": {}, "no_value_yet": ["price", "date", "theirs"], "you_can_write": ["price", "date"]}
        for n in ("O-1", "O-2")]}

    def update(**values):
        return {"tool_calls": [{"id": "1", "type": "function", "function": {
            "name": "update_Offer", "arguments": json.dumps({"object": "O-1", **values})}}]}

    async def ask(tool, arguments):
        sent.append(arguments)
        return {}

    words, sent = {"content": "I wrote the price."}, []
    # It goes on after the reminder, which names this object alone
    w = worker(update(price="1"), words, update(date="2"), words)
    w._ask = ask
    await w._episode(state, [])
    assert [list(a) for a in sent] == [["object", "price"], ["object", "date"]] and not w._unsettled and not w._by_form
    assert "- O-1: date\n" in w.model.seen[2][-1]["content"] and "O-2" not in w.model.seen[2][-1]["content"]
    # It does not: one reminder, then a second look
    w = worker(update(price="1"), words, words)
    w._ask = ask
    await w._episode(state, [])
    assert len(w.model.seen) == 3 and w._unsettled
    # In a form, a no is believed. The same decision again is no answer
    for second in (decide("none"), decide("update_Offer", object="O-1", price="1")):
        w = worker(decide("update_Offer", object="O-1", price="1"), second, decide("none"))
        w._ask, w._by_form = ask, True
        await w._episode(state, [])
        assert "- O-1: date\n" in w.model.seen[2][-1]["content"] and not w._unsettled
    w.model.answers = [decide("update_Offer", object="O-1", price="1"), decide("none")]
    await w._episode(state, [])
    assert not w.model.answers and not w._unsettled


def test_the_form_has_every_action(profile):
    tools = Tools(profile.view()).list
    choices = work.as_form(tools)["anyOf"]
    assert [c["properties"]["action"]["enum"][0] for c in choices] == [t["name"] for t in tools if t["name"] != "wait_for_changes"] + ["none"]
    assert all(list(c["properties"]) == ["reason", "action", "arguments"] for c in choices)
    assert work.decision_in(decide("overview", object="O-1"), "1")["call"]["arguments"] == {"object": "O-1"}
    for text in ("", "words", "{", "[1]", '{"action": "overview", "arguments": "x"}', '{"reason": "x"}'):
        assert work.decision_in({"content": text}, "1")["call"]["problem"], text


async def test_it_looks_again_although_nothing_changed(worker, daemon, monkeypatch):
    clock = [1000.0]

    class Time:
        strftime, localtime, time = staticmethod(time.strftime), staticmethod(time.localtime), staticmethod(time.time)
        monotonic = staticmethod(lambda: clock[0])
    monkeypatch.setattr(work, "time", Time)
    state = {"connection": "connected", "latest_change": 1, "objects": [
        {"object": "S-1", "class": "Offer", "values": {}, "no_value_yet": ["price"], "you_can_write": ["price"]}]}
    w = worker({"content": "Somebody should do it."}, *[decide("none")] * 4)
    real, waited = w._ask, []

    class End(Exception):
        pass

    async def ask(tool, arguments):
        if tool == "wait_for_changes":
            waited.append(arguments["seconds"])
            clock[0] += arguments["seconds"]
            if clock[0] > 2000:
                raise End
            arguments = {**arguments, "seconds": 0}
        return state if tool == "overview" else await real(tool, arguments)
    w._ask = ask
    with pytest.raises(End):
        await w.run()
    assert len(w.model.seen) == 3  # at the start, once more in the form, and a second look that confirms it
    assert waited[:3] == [0, 21, 45] and waited[-1] == 45
    assert [n["note"] for n in w.notes] == ["Because."]  # not what it only talked about


async def test_work_says_why_it_waits(worker):
    w = worker()
    lines = ["starting", "waiting: O is not open yet", "waiting: O is not open yet", "problem: another contract", "connected: in O", "connected: in O"]

    class End(Exception):
        pass

    async def ask(tool, arguments):
        if tool == "overview":
            return {"connection": "connected", "objects": []}
        if not lines:
            raise End
        return {"connection": lines.pop(0), "latest_change": 1, "changes": []}

    async def nothing(*_):
        pass
    w._ask, w._episode = ask, nothing
    real = asyncio.sleep
    work.asyncio.sleep, before = (lambda _: real(0)), work.asyncio.sleep
    try:
        with pytest.raises(End):
            await w.run()
    finally:
        work.asyncio.sleep = before
    assert w.told[1:] == ["not in the execution. waiting: O is not open yet", "not in the execution. problem: another contract",
                          "the agent is connected: in O"]


async def test_a_model_is_told_what_is_missing(worker):
    state = {"connection": "connected", "objects": [
        {"object": "S-1", "class": "SignOff", "values": {"mode": "shadow"}, "no_value_yet": ["ours", "theirs"], "you_can_write": ["ours"]},
        {"object": "S-2", "class": "SignOff", "values": {"ours": "x"}, "no_value_yet": ["theirs"], "you_can_write": ["ours"]}]}
    w = worker({"content": "Something is missing."}, decide("none"))
    await w._episode(state, [])
    for messages in w.model.seen:
        assert messages[-1]["content"].count("\n- S-") == 1 and "- S-1: ours\n  The object says: {\"mode\": \"shadow\"}" in messages[-1]["content"]
    assert work._missing(STATE) == ""
    many = {"objects": [{**state["objects"][0], "object": f"S-{i}"} for i in range(9)]}
    assert work._missing(many).endswith("and 4 older ones") and "S-8" in work._missing(many) and "S-3:" not in work._missing(many)


def big_state(count):
    def one(i, **more):
        return {"object": f"O-{i}", "class": "Offer", "values": {"price": "1", "note": "x" * 300}, "registered_by": "Acme", **more}
    return {"connection": "connected", "objects": [one(i, **({"no_value_yet": ["price"], "you_can_write": ["price"]} if i == 3 else {}))
                                                   for i in range(count)], "latest_change": 9}


def test_a_large_state_keeps_what_matters():
    small = big_state(5)
    assert json.loads(work._fit(small)) == small
    for count in (100, 3000):
        text = work._fit(big_state(count), {"O-1", None})
        state = json.loads(text)
        shown = [o["object"] for o in state["objects"]]
        assert len(text) <= work.MAX_RESULT and state["latest_change"] == 9
        assert shown[:2] == ["O-1", "O-3"] and shown[-1] == f"O-{count - 1}"  # changed, unfinished, newest
        names = state["older_objects_only_by_name"]["Offer"]
        assert "O-0" not in shown and (names[-1] == "O-0" or names[-1].endswith("older ones"))
        assert not set(names) & set(shown)
    changes = [{"number": i, "what": "changed", "object": f"O-{i}", "note": "y" * 100} for i in range(500)]
    kept = json.loads(work._latest(changes))
    assert kept[-1]["object"] == "O-499" and "earlier changes" in kept[0] and json.loads(work._latest(changes[:3])) == changes[:3]
    huge = json.loads(json.dumps(big_state(2)))
    huge["objects"][1]["values"]["note"] = "z" * 60000
    assert json.loads(work._fit(huge))["older_objects_only_by_name"] == {"Offer": ["O-1"]}


async def test_a_model_that_goes_wrong(worker, daemon):
    w = worker(act("delete_everything"), act("create_Offer", price="5"), {"content": "I give up."})
    await w._episode(STATE, [])
    assert daemon.host.sent == []
    assert [m[-1]["content"][:7] for m in w.model.seen[1:]] == ["Refused", "Refused"]
    w = worker(*[act("create_Offer", object=f"O-{i}", price="1") for i in range(99)], max_actions=3)
    await w._episode(STATE, [])  # ends although the model does not
    assert len(daemon.host.sent) == 3 and w._pause()


async def test_a_dry_run_sends_nothing(worker, daemon, profile):
    limits(values={"Offer.price": {"at_least": "600"}}).save(profile)
    w = worker(act("create_Offer", object="A", price="1"), act("create_Offer", **OFFER), {"content": "Done."}, dry_run=True)
    await w._episode(STATE, [])
    assert daemon.host.sent == [] and not (profile.folder / "work.json").exists()
    assert w.told[0].startswith("would be refused") and w.told[1].startswith("would do")


async def test_a_change_during_an_outage_is_not_lost(worker, daemon, monkeypatch):
    async def no_wait(seconds):
        pass
    monkeypatch.setattr(work.asyncio, "sleep", no_wait)

    class End(Exception):
        pass
    w = worker(work.ModelUnavailable("down"), {"content": "NOTHING TO DO"}, work.ModelUnavailable("down"), {"content": "Nothing to do."}, End())
    real = w._ask

    async def ask_and_change(tool, arguments):
        if tool == "wait_for_changes":
            arguments = {**arguments, "seconds": 0}
            if len(w.model.seen) >= 2:
                daemon.member._event("changed", object=f"X-{len(w.model.seen)}")
        return await real(tool, arguments)
    w._ask = ask_and_change
    with pytest.raises(End):
        await w.run()
    assert "X-2" in w.model.seen[2][1]["content"]
    assert "X-2" in w.model.seen[3][1]["content"] and "X-3" in w.model.seen[3][1]["content"]
    assert "X-2" not in w.model.seen[4][1]["content"].split("What changed")[1]
