# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
The running agent. It listens on this computer only, for programs of the same user: they prove that by a password from
a file that only this user can read.
"""
import asyncio
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from retiqo.agent.approvals import KEEP, Approvals
from retiqo.agent.limits import Limits, NotAllowed
from retiqo.agent.member import Member, Refused
from retiqo.agent.profile import Profile, ProfileError, write_private
from retiqo.agent.tools import Tools

MAX_REQUEST = 4 * 1024 * 1024
START_WAIT = 15
COMMAND_TIMEOUT = 60
MAX_WAITING = 20


class AlreadyRunning(Exception):
    pass


class _OnlyOne:
    """Two agents with one key would take each other's place in the execution."""

    def __init__(self, path):
        self.file = open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise AlreadyRunning() from None


class Service:
    def __init__(self, profile: Profile):
        self.profile = profile
        self.member = Member(profile, self.say)
        self.tools = Tools(self.member.view)
        self.approvals = Approvals(profile)
        self.password = secrets.token_urlsafe(32)
        self._running: set = set()

    @staticmethod
    def say(what: str) -> None:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {what}", flush=True)

    async def run(self) -> None:
        lock = _OnlyOne(self.profile.folder / "lock")
        server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=MAX_REQUEST)
        port = server.sockets[0].getsockname()[1]
        write_private(self.profile.running, json.dumps({"port": port, "password": self.password, "pid": os.getpid()}))
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                asyncio.get_running_loop().add_signal_handler(sig, self.member.stop)
            except NotImplementedError:  # Windows
                pass
        self.say(f"{self.profile.name} runs. It takes part as {self.member.view.role}")
        try:
            await self.member.run()
        finally:
            self.profile.running.unlink()
            server.close()
            lock.file.close()
            self.say("stopped")

    async def _serve(self, reader, writer) -> None:
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 10))
            if not hmac.compare_digest(str(request.get("password", "")).encode(), self.password.encode()):
                return  # not one of ours
            writer.write(json.dumps(await self._answer(request)).encode() + b"\n")
            await writer.drain()
        except (ValueError, AttributeError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _answer(self, request: Dict[str, Any]) -> Dict[str, Any]:
        kind = request.get("kind")
        if kind == "status":
            m = self.member
            return {"result": {"status": m.status, "connected": m.connected, "company": m.me.get("company", ""),
                               "members": list(m.others.values()), "objects": len(m.records), "pid": os.getpid(),
                               "contract": m.view.sha256}}
        if kind == "stop":
            self.member.stop()
            return {"result": {"status": "stopping"}}
        by = str(request.get("client") or "")
        if kind == "call":
            return await self._do(str(request.get("tool")), request.get("arguments") or {}, by)
        if kind == "approvals":
            return {"result": {"waiting": [self._describe(r) for r in self._waiting()]}}
        if kind in ("approve", "decline"):
            return await self._decide(int(request.get("number") or 0), kind == "approve", str(request.get("reason") or ""))
        return {"error": f"unknown request {kind}"}

    # --- acting -------------------------------------------------------------------------------------------------

    async def _do(self, name: str, arguments: Dict[str, Any], by: str, approved: bool = False) -> Dict[str, Any]:
        """One action, with a note of it and of what became of it."""
        result, refused = None, None
        try:
            result = await self._act(name, arguments, by, approved)
        except (Refused, NotAllowed) as exc:
            refused = str(exc)
        except asyncio.TimeoutError:
            refused = "The host did not answer in time. Look with overview whether it happened."
        except Exception as exc:
            self.say(f"{name} failed: {type(exc).__name__}: {exc}")
            refused = f"It failed: {type(exc).__name__}: {exc}. Look with overview whether it happened."
        if name in self.tools.writes or name not in ("overview", "wait_for_changes"):
            note: Dict[str, Any] = {"action": name, "arguments": arguments, "by": by}
            if approved:
                note["approved"] = "by a person"
            if refused:
                note["refused"] = refused
            elif "waiting_for_a_person" in result:
                note["waiting"] = result["waiting_for_a_person"]
            else:
                note["done"] = True
            if result and "lease" in result:
                note["lease"] = result["lease"]["id"]
            self.profile.note_action(**note)
        return {"error": refused} if refused else {"result": result}

    async def _act(self, name: str, arguments: Dict[str, Any], by: str, approved: bool) -> Dict[str, Any]:
        given = self.tools.prepare(name, arguments)
        m = self.member
        limits = self._limits()  # read each time, so that a change holds at once
        if name in self.tools.writes:
            outdated = limits.outdated()
            if outdated:
                raise NotAllowed(f"The contract no longer has {', '.join(outdated)}, for which your company set a limit. Until a "
                                 "person has looked at the limits, this agent does nothing. Tell them")
            owner = self.tools.writes[name]
            if owner:
                limits.check(owner, {k: v for k, v in given.items() if k != "object"})
            if limits.asks_first(name) and not approved:
                await m.settled(10)
                m._need_connection()
                return self._ask_a_person(name, given, by, limits)
        result = await self.tools.run(m, name, given)
        if name == "overview":
            waiting = [{k: r[k] for k in ("number", "action", "arguments")} for r in self._waiting()]
            if waiting:
                result["waiting_for_a_person"] = waiting
            if limits.ask_first:
                result["a_person_has_to_approve"] = [a for a in self.tools.writes if limits.asks_first(a)]
        if "token_file" in result and limits.on.get("lease"):
            result.update(await self._hand_over(limits.on["lease"], result))
        return result

    def _limits(self) -> Limits:
        try:
            return Limits.load(self.profile, self.member.view)
        except (ValueError, AttributeError, TypeError) as exc:
            raise NotAllowed("The file with your company's limits cannot be read, so this agent does nothing. Tell the person "
                             "who set it up") from exc

    # --- a person decides ---------------------------------------------------------------------------------------

    def _waiting(self) -> List[Dict[str, Any]]:
        for request in self.approvals.drop(self._is_over):
            self.member._event("not approved", request=request["number"], action=request["action"],
                               note="It was for an earlier execution, or nobody answered within a day. It did not happen.")
        return self.approvals.waiting()

    def _is_over(self, request: Dict[str, Any]) -> bool:
        if time.time() - request["asked"] > KEEP or request["execution"] != self.member.execution:
            return True
        # The same name can be opened again. Then none of the objects of that time is there
        known, now = request["state"]["known"], self.member.known
        return self.member.connected and bool(known) and not any(now.get(name) == at for name, at in known.items())

    def _ask_a_person(self, name: str, given: Dict[str, Any], by: str, limits: Limits) -> Dict[str, Any]:
        if len(self._waiting()) >= MAX_WAITING:
            raise NotAllowed(f"{MAX_WAITING} actions already wait for a person. Wait for the answers")
        record = self.member.records.get(given.get("object", ""))
        request = self.approvals.ask(name, given, by, self.member.execution, {
            "known": dict(list(self.member.known.items())[-200:]), "values": dict(record.values) if record else {}})
        if request["new"]:
            self.say(f"number {request['number']} waits for a person: {name} {json.dumps(given, ensure_ascii=False)}")
            command = limits.on.get("approval")
            if command:
                task = asyncio.ensure_future(self._tell(command, request))
                self._running.add(task)
                task.add_done_callback(self._running.discard)
        return {"waiting_for_a_person": request["number"],
                "note": "This has not happened yet. A person has to approve it, and you will find the answer among the changes. "
                        "Do not ask again, and do not try another way."}

    async def _tell(self, command: str, request: Dict[str, Any]) -> None:
        code, output = await self._command(command, {
            "RETIQO_NUMBER": str(request["number"]), "RETIQO_ACTION": request["action"],
            "RETIQO_ARGUMENTS": json.dumps(request["arguments"], ensure_ascii=False),
            "RETIQO_MESSAGE": f"The RetiQo agent {self.profile.name} asks for approval: {request['action']} "
                              f"{json.dumps(request['arguments'], ensure_ascii=False)}. To allow it: retiqo-agent approve "
                              f"{request['number']} --agent {self.profile.name}"})
        if code != 0:
            self.say(f"the command for approvals failed ({code}): {output}")

    def _describe(self, request: Dict[str, Any]) -> Dict[str, Any]:
        record = self.member.records.get(request["arguments"].get("object", ""))
        return {**{k: request[k] for k in ("number", "action", "arguments", "by", "asked")},
                "then": request["state"]["values"], "now": dict(record.values) if record else {}}

    async def _decide(self, number: int, allow: bool, reason: str) -> Dict[str, Any]:
        request = next((r for r in self._waiting() if r["number"] == number), None)
        if request is None:
            return {"error": f"Nothing with the number {number} is waiting"}
        what = {"request": number, "action": request["action"], "arguments": request["arguments"]}
        if not allow:
            self.approvals.take(number)
            self.member._event("declined", **what, **({"reason": reason} if reason else {}), note="It did not happen.")
            self.profile.note_action(action=request["action"], arguments=request["arguments"], by=request["by"],
                                     refused="declined by a person" + (f": {reason}" if reason else ""))
            return {"result": {"declined": number}}
        if not self.member.connected:
            return {"error": f"The agent is not in the execution now ({self.member.status}). {number} still waits"}
        self.approvals.take(number)
        answer = await self._do(request["action"], request["arguments"], request["by"], approved=True)
        self.member._event("approved", **what, **({"it_failed": answer["error"]} if "error" in answer else {"result": answer["result"]}))
        return answer

    # --- the company's own commands -----------------------------------------------------------------------------

    async def _hand_over(self, command: str, result: Dict[str, Any]) -> Dict[str, Any]:
        """Give a lease to the system that checks it."""
        code, output = await self._command(command, {
            "RETIQO_LEASE_FILE": result["token_file"], "RETIQO_LEASE_ID": result["lease"]["id"],
            "RETIQO_INTENT": result["lease"]["intent"], "RETIQO_SCOPE": result["lease"]["scope"]})
        if code == 0:
            return {"handed_over": output or "The system that checks the lease accepted it.",
                    "next": "Call use_lease, so that it cannot be used again."}
        self.say(f"the command for leases failed ({code}): {output}")
        return {"not_handed_over": output or f"The system that checks the lease refused it ({code}).",
                "next": "Call revoke_lease, and tell the person you work for."}

    async def _command(self, command: str, environment: Dict[str, str]):
        """Run a command that a person set. What others wrote reaches it only in variables, never as part of the command."""
        process = await asyncio.create_subprocess_shell(
            command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "RETIQO_AGENT": self.profile.name, **environment})
        try:
            output, _ = await asyncio.wait_for(process.communicate(), COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return -1, f"it took longer than {COMMAND_TIMEOUT} seconds"
        return process.returncode, output.decode("utf-8", errors="replace").strip()[:500]


# --- for the other programs -----------------------------------------------------------------------------------------

class NotRunning(Exception):
    pass


async def ask(profile: Profile, kind: str, timeout: float = 90, **request: Any) -> Dict[str, Any]:
    """Ask the running agent. Raises NotRunning, or Refused with the reason."""
    try:
        running = json.loads(profile.running.read_text(encoding="utf-8"))
        reader, writer = await asyncio.open_connection("127.0.0.1", running["port"], limit=MAX_REQUEST)
    except (OSError, ValueError):
        raise NotRunning(profile.name) from None
    try:
        writer.write(json.dumps({"password": running["password"], "kind": kind, **request}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
    except ConnectionError:
        line = b""
    finally:
        writer.close()
    if not line:
        raise NotRunning(profile.name)
    answer = json.loads(line)
    if "error" in answer:
        raise Refused(answer["error"])
    return answer["result"]


async def make_sure_it_runs(profile: Profile) -> Optional[Dict[str, Any]]:
    """Start the agent on its own if it does not run. It goes on when the program that started it ends."""
    try:
        return await ask(profile, "status", timeout=10)
    except NotRunning:
        pass
    options: Dict[str, Any] = {"start_new_session": True}
    if os.name == "nt":
        options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    with open(os.open(profile.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as log:
        subprocess.Popen([sys.executable, "-m", "retiqo.agent", "run", "--agent", profile.name], stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, cwd=str(profile.folder), **options)
    deadline = time.monotonic() + START_WAIT
    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        try:
            return await ask(profile, "status", timeout=10)
        except NotRunning:
            pass
    raise ProfileError(f"The agent did not start. {profile.log} says why")
