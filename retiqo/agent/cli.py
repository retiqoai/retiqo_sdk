# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""retiqo-agent: set up, run and look at an agent on this computer."""
import argparse
import asyncio
import getpass
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from retiqo.agent.contract import RoleView
from retiqo.agent.limits import ALL, EVENTS, Limits
from retiqo.agent.member import Refused
from retiqo.agent.profile import Profile, ProfileError, all_profiles, find, slug
from retiqo.agent.service import AlreadyRunning, NotRunning, Service, ask, make_sure_it_runs
from retiqo.agent.tools import Tools

UUID = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
LOCAL = r"ws://(localhost|127\.0\.0\.1|\[::1\])([:/].*)?"


def _ask(what: str, pattern: str, hint: str, secret: bool = False) -> str:
    while True:
        try:
            answer = (getpass.getpass if secret and sys.stdin.isatty() else input)(f"{what}: ").strip()
        except EOFError:
            raise ProfileError(f"{what} is missing") from None
        if re.fullmatch(pattern, answer, re.IGNORECASE):
            return answer
        print(f"  That does not look right. {hint}")


def _from_file(path: Path) -> Tuple[Dict[str, Any], str]:
    """The setup file that the portal offers."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["retiqo_agent"] != 1:
            raise ProfileError("This setup file is for a newer version of retiqo-agent. Update it: pip install -U \"retiqo[agent]\"")
        contract, urls = data["contract"], data["host_urls"]
        text = contract["scd"]
        if RoleView(text, data["role"]).sha256 != contract["sha256"]:
            raise ProfileError("The contract in this file does not fit its fingerprint. Download the file again")
    except FileNotFoundError:
        raise ProfileError(f"There is no file {path}") from None
    except (KeyError, TypeError, ValueError) as exc:
        raise ProfileError(f"{path} is not a setup file from the portal ({type(exc).__name__}: {exc})") from None
    if not urls:
        raise ProfileError(f"{data.get('hosted_by') or 'The host company'} has not started a host for this contract yet. "
                           "Download the file again when it has")
    url = urls[0]
    if len(urls) > 1:
        print("The host company has several hosts for this. Ask which one the execution runs on:")
        for i, u in enumerate(urls, 1):
            print(f"  {i}  {u}")
        url = urls[int(_ask("Number", f"[1-{min(len(urls), 9)}]", "Give one of the numbers")) - 1]
    execution = data.get("execution") or _ask(
        f"Name of the execution (ask {data.get('hosted_by') or 'the host company'})", r"\S.{0,199}", "It cannot be empty")
    return {"host_url": url, "app_id": data["app_id"], "role": data["role"], "execution": execution,
            "hosted_by": data.get("hosted_by") or "", "hosted_by_id": data.get("hosted_by_id") or "", "contract": contract.get("name") or ""}, text


def _by_hand() -> Tuple[Dict[str, Any], str]:
    print("Without a setup file. The portal shows all of this.")
    settings: Dict[str, Any] = {
        "host_url": _ask("Host URL", r"wss?://\S+", "It begins with wss://"),
        "app_id": _ask("Application ID", UUID, "It has 36 characters"),
    }
    path = Path(_ask("The contract's file, as downloaded", r".+", "")).expanduser()
    if not path.is_file():
        raise ProfileError(f"There is no file {path}")
    with open(path, encoding="utf-8", newline="") as file:
        text = file.read()
    roles = json.loads(text).get("roles") or []
    settings["role"] = _ask("Role" + (f" ({', '.join(roles)})" if roles else ""), r"[a-z][a-z0-9_-]{0,31}", "Take one of the contract").lower()
    settings["execution"] = _ask("Name of the execution", r"\S.{0,199}", "It cannot be empty")
    contract_id = _ask("Contract ID, only if your company hosts it (else press Enter)", UUID + "|", "It has 36 characters")
    if contract_id:
        settings["contract_id"] = contract_id
    settings["contract"] = json.loads(text).get("name") or ""
    return settings, text


async def setup(options) -> int:
    settings, contract = _from_file(Path(options.file).expanduser()) if options.file else _by_hand()
    if settings["host_url"].startswith("ws://") and not re.fullmatch(LOCAL, settings["host_url"]):
        raise ProfileError("The host's address must begin with wss://. Without it, the connection is not encrypted")
    profile = Profile(options.agent or slug(settings["contract"]))
    before = profile.load().settings if profile.exists() else None
    if before and before["app_id"] != settings["app_id"]:
        raise ProfileError(f"There is an agent {profile.name} for another application. Give this one a name: --agent <name>")
    if options.file and before and before["role"] != settings["role"] and not options.new_token:
        # An invitation is for one role, and an agent of an invited company belongs to one invitation
        raise ProfileError(
            f"There is an agent {profile.name} on this computer already, in the role {before['role']}. This file is for the role "
            f"{settings['role']}, which needs an agent of its own.\nGive it a name: --agent {settings['role'][:40].replace('_', '-')}\n"
            "Or, to replace the one that is there, add --new-token")
    settings["agent_name"] = options.name or (before or {}).get("agent_name") or f"{settings['role']} agent"
    view = RoleView(contract, settings["role"])  # before the token is used up
    if profile.key() is None or options.new_token:
        from retiqo.ws.provisioning import provision_device
        token = _ask("Enrollment token of the agent (not shown)", UUID + r"\.\S+", "It is <agent ID>.<secret>. Copy it whole", secret=True)
        try:
            address, key = await provision_device(settings["host_url"], settings["app_id"], token)
        except Exception as exc:
            raise ProfileError(f"The host did not accept the agent: {exc}\nA token works once, within 7 days. Create a new one in "
                               "the portal if this one was used") from None
        profile.save_key(address, key, token.split(".")[0])
        print("The agent made its own key. It stays in", profile.folder)
    profile.save(settings, contract)
    try:
        await ask(profile, "stop")
        await _until_stopped(profile)
    except NotRunning:
        pass
    print(f"\n{profile.name} is set up as {settings['role']}. A model that uses it can do this, and nothing else:\n")
    for tool in Tools(view).list:
        print(f"  {tool['name']}")
    if (profile.folder / "limits.json").exists():
        print("\nYour company's limits still hold. Look whether they fit this version of the contract:\n")
        _show_limits(Limits.load(profile, view))
    _how_to_connect(profile)
    return 0


def _how_to_connect(profile: Profile) -> None:
    command = [sys.executable, "-m", "retiqo.agent", "mcp", "--agent", profile.name]
    name = f"retiqo-{profile.name}"
    quoted = " ".join(f'"{c}"' if " " in c else c for c in command)
    entry = json.dumps({"mcpServers": {name: {"command": command[0], "args": command[1:]}}}, indent=2)
    print(f"\nFor Claude Code:\n\n  claude mcp add --scope user {name} -- {quoted}\n")
    print(f"For Claude Desktop, in its settings under Developer, Edit config:\n\n{entry}\n")
    print("The agent starts with the first of them and then keeps running. On a server, let your service manager start:\n\n  "
          + quoted.replace(" mcp ", " run "))


async def _until_stopped(profile: Profile) -> None:
    for _ in range(100):
        try:
            await ask(profile, "status")
        except NotRunning:
            return
        await asyncio.sleep(0.2)


async def status(options) -> int:
    for profile in [find(options.agent)] if options.agent else all_profiles():
        try:
            now = await ask(profile, "status")
            print(f"{profile.name}: {now['status']}")
            for m in now["members"]:
                print(f"    {m['role']}: {m['name']}" + (f", {m['company']}" if m["company"] else ""))
            waiting = (await ask(profile, "approvals"))["waiting"]
            if waiting:
                print(f"    {len(waiting)} waiting for approval: retiqo-agent approvals")
        except NotRunning:
            print(f"{profile.name}: not running")
    return 0


async def start(options) -> int:
    profile = find(options.agent)
    await make_sure_it_runs(profile)
    print(f"{profile.name} runs. Its log is {profile.log}")
    return 0


async def stop(options) -> int:
    profile = find(options.agent)
    try:
        await ask(profile, "stop")
        await _until_stopped(profile)
        print(f"{profile.name} stopped. What it wrote stays, but newcomers get it only while the agent runs")
    except NotRunning:
        print(f"{profile.name} was not running")
    return 0


async def run(options) -> int:
    profile = find(options.agent)
    try:
        await Service(profile).run()
    except AlreadyRunning:
        print(f"{profile.name} runs already", file=sys.stderr)
        return 1
    return 0


async def mcp(options) -> int:
    from retiqo.agent.mcp_server import serve
    await serve(find(options.agent))
    return 0


async def actions(options) -> int:
    profile = find(options.agent)
    lines = profile.actions.read_text(encoding="utf-8").splitlines() if profile.actions.exists() else []
    for line in lines[-options.last:]:
        a = json.loads(line)
        print(f"{a['time']}  {a['action']}  {json.dumps(a['arguments'], ensure_ascii=False)}"
              + (f"  approved {a['approved']}" if a.get("approved") else "")
              + (f"\n    refused: {a['refused']}" if a.get("refused") else "")
              + (f"\n    waits for a person: {a['waiting']}" if a.get("waiting") else ""))
    return 0


# --- what the company allows ------------------------------------------------------------------------------------------

def _a_person(what: str) -> None:
    """A model that can run commands could otherwise allow itself something."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ProfileError(f"{what} is for a person at a terminal, not for a program")


async def limits(options) -> int:
    profile = find(options.agent)
    now = Limits.load(profile, profile.view())
    _show_limits(now)
    return 0


def _show_limits(now: Limits) -> None:
    print("Values:" if now.values else "Values: no limits")
    for line in now.in_words():
        print(f"  {line}")
    for name in now.outdated():
        print(f"  ! {name} is no longer in the contract. The agent does nothing until this limit is removed")
    print("A person has to approve: " + (
        "every action" if ALL in now.ask_first else ", ".join(now.ask_first) or "nothing"))
    for event, what in EVENTS.items():
        print(f"When {what}: " + (now.on.get(event) or "nothing is run"))


async def limit(options) -> int:
    _a_person("Changing limits")
    profile = find(options.agent)
    now = Limits.load(profile, profile.view())
    if options.remove:
        now.remove_value(options.value)
    else:
        now.set_value(options.value, options.at_least, options.at_most, options.one_of)
    now.save(profile)
    _show_limits(now)
    return 0


async def ask_first(options) -> int:
    _a_person("Changing limits")
    profile = find(options.agent)
    now = Limits.load(profile, profile.view())
    known = list(Tools(profile.view()).writes)
    chosen = options.actions
    for name in chosen:
        if name not in known and name not in now.ask_first and name != ALL:
            raise ProfileError(f"There is no action {name}. There are: {', '.join(known)}")
    before = [a for a in known if now.asks_first(a)] if options.remove and ALL in now.ask_first else now.ask_first
    if ALL in chosen:
        now.ask_first = [] if options.remove else [ALL]
    elif options.remove:
        now.ask_first = [a for a in before if a not in chosen]
    elif ALL not in before:
        now.ask_first = before + [a for a in chosen if a not in before]
    now.save(profile)
    _show_limits(now)
    return 0


async def on(options) -> int:
    _a_person("Setting a command")
    profile = find(options.agent)
    now = Limits.load(profile, profile.view())
    if options.remove:
        now.on.pop(options.event, None)
    elif options.run:
        now.on[options.event] = options.run
    else:
        raise ProfileError("Say which command to run, or --remove")
    now.save(profile)
    _show_limits(now)
    return 0


def _show_request(request: Dict[str, Any]) -> None:
    minutes = (time.time() - request["asked"]) / 60
    print(f"{request['number']}  {request['action']}, asked {minutes:.0f} minutes ago" + (f" by {request['by']}" if request["by"] else ""))
    for key, value in request["arguments"].items():
        print(f"     {key} = {_plain(value)}")
    then, now = request["then"], request["now"]
    if now:
        print("   The object now: " + ", ".join(f"{k} = {_plain(v)}" for k, v in now.items()))
    for key in sorted(set(then) | set(now)):
        if then and then.get(key) != now.get(key):
            print(f"   ! {key} has changed since it was asked: {_plain(then.get(key, 'nothing'))} -> {_plain(now.get(key, 'nothing'))}")


def _plain(value: Any) -> str:
    """Others wrote some of this. Nothing of it may move the cursor or hide a line."""
    return "".join(c if c.isprintable() else "?" for c in str(value))[:300]


async def approvals(options) -> int:
    waiting = (await ask(find(options.agent), "approvals"))["waiting"]
    for request in waiting:
        _show_request(request)
    if not waiting:
        print("Nothing waits for approval")
    return 0


async def _decide(options, kind: str) -> int:
    profile = find(options.agent)
    request = next((r for r in (await ask(profile, "approvals"))["waiting"] if r["number"] == options.number), None)
    if request is None:
        raise ProfileError(f"Nothing with the number {options.number} is waiting")
    _show_request(request)
    if kind == "approve":
        _a_person("Approving")
        if input("Type yes to let it happen: ").strip().lower() != "yes":
            print("Nothing happened. It still waits")
            return 1
    result = await ask(profile, kind, number=options.number, reason=getattr(options, "reason", "") or "")
    if kind == "decline":
        print("Declined")
    else:
        print("Done" + (f": {result['done']}" if isinstance(result.get("done"), str) else ""))
        for key, what in (("token_file", "The lease is in"), ("handed_over", "Your command says"), ("not_handed_over", "Your command failed")):
            if key in result:
                print(f"{what}: {_plain(result[key])}")
    return 0


async def approve(options) -> int:
    return await _decide(options, "approve")


async def decline(options) -> int:
    return await _decide(options, "decline")


async def work(options) -> int:
    from retiqo.agent.work import Model, ModelError, Worker
    profile = find(options.agent)
    path = Path(options.instructions).expanduser()
    if not path.is_file() or not path.read_text(encoding="utf-8").strip():
        raise ProfileError(f"There are no instructions in {path}. Write there what your company wants, as you would for a new colleague")
    model = Model(options.model_url, options.model, os.environ.get("RETIQO_MODEL_KEY", ""), options.timeout,
                  options.max_tokens)
    worker = Worker(profile, model, path.read_text(encoding="utf-8"), options.dry_run, options.max_actions,
                    lambda text: print(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {_plain(text)}", flush=True))
    now = Limits.load(profile, profile.view())
    free = [a for a in worker.tools.writes if not now.asks_first(a)]
    _show_limits(now)
    if free and not options.dry_run:
        print("Without asking anybody, the model can use: " + ", ".join(free))
    print()
    try:
        await worker.probe()
        await worker.run()
    except ModelError as exc:
        raise ProfileError(str(exc)) from None
    return 0


def main(arguments: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="retiqo-agent", description="An agent for RetiQo that a model such as Claude can use")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name: str, does, text: str):
        c = commands.add_parser(name, help=text, description=text)
        c.set_defaults(does=does)
        c.add_argument("--agent", metavar="NAME", help="which agent on this computer, if there are several")
        return c

    c = command("setup", setup, "Set up an agent, or give it a new version of the contract")
    c.add_argument("file", nargs="?", help="the setup file from the portal")
    c.add_argument("--name", help="the name the other companies see")
    c.add_argument("--new-token", action="store_true", help="make a new key with a new enrollment token")
    command("status", status, "What the agents on this computer do")
    command("actions", actions, "What was done through an agent, and what was refused").add_argument(
        "--last", type=int, default=50, metavar="N", help="how many (50)")
    command("limits", limits, "What your company allows the agent")
    c = command("limit", limit, "Set a limit for a value")
    c.add_argument("value", metavar="CLASS.VALUE", help="for example Offer.price")
    c.add_argument("--at-least", metavar="BOUND", help="a number, or a date as YYYY-MM-DD")
    c.add_argument("--at-most", metavar="BOUND", help="a number, or a date as YYYY-MM-DD")
    c.add_argument("--one-of", nargs="+", metavar="TEXT", help="the only values that are allowed")
    c.add_argument("--remove", action="store_true", help="remove the limit")
    c = command("ask-first", ask_first, "Actions that a person has to approve")
    c.add_argument("actions", nargs="+", metavar="ACTION", help="names of actions, or: all")
    c.add_argument("--remove", action="store_true", help="these no longer need approval")
    c = command("on", on, "Run a command of yours when something happens")
    c.add_argument("event", choices=list(EVENTS), help="; ".join(f"{e}: {w}" for e, w in EVENTS.items()))
    c.add_argument("run", nargs="?", metavar="COMMAND", help="the command, in quotes")
    c.add_argument("--remove", action="store_true", help="run nothing any more")
    command("approvals", approvals, "Actions that wait for a person")
    c = command("approve", approve, "Let a waiting action happen")
    c.add_argument("number", type=int)
    c = command("decline", decline, "Refuse a waiting action")
    c.add_argument("number", type=int)
    c.add_argument("--reason", help="the model is told")
    c = command("work", work, "Let a model of your own work with the agent, without a person")
    c.add_argument("--model-url", required=True, metavar="URL", help="an OpenAI-compatible server, such as http://localhost:8000/v1. "
                   "If it needs a key, put it in RETIQO_MODEL_KEY")
    c.add_argument("--model", required=True, metavar="NAME", help="the model's name on that server")
    c.add_argument("--instructions", required=True, metavar="FILE", help="what your company wants, in plain words")
    c.add_argument("--dry-run", action="store_true", help="only show what the model would do")
    c.add_argument("--max-actions", type=int, default=30, metavar="N", help="pause after so many actions within an hour (30)")
    c.add_argument("--max-tokens", type=int, default=4000, metavar="N", help="longest answer of the model, with what it thinks (4000)")
    c.add_argument("--timeout", type=float, default=300, metavar="SECONDS", help="for one answer of the model (300)")
    command("start", start, "Start an agent in the background")
    command("stop", stop, "Stop an agent")
    command("run", run, "Run an agent until it is stopped, for a service manager")
    command("mcp", mcp, "Serve an agent to Claude. Claude starts this itself")
    options = parser.parse_args(arguments)
    try:
        return asyncio.run(options.does(options))
    except NotRunning as exc:
        print(f"{exc} is not running. Start it: retiqo-agent start", file=sys.stderr)
        return 1
    except (ProfileError, Refused, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
