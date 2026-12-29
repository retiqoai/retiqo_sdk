# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
Lets a model work on its own: one that a company runs itself, or any other behind the OpenAI chat completions API.

It wakes the model when something changes in the execution, hands it the state and the actions of its role, and carries
out what it asks for through the running agent, so the contract, the company's limits and the approvals hold as always.
The model starts each time with the state as it is now and a short memory, not with everything that was ever said. That
keeps it within a small context, and a mistake does not follow it around.
"""
import asyncio
import json
import re
import time
from typing import Any, Callable, Dict, List
from urllib.parse import urlparse

from retiqo.agent.limits import Limits, NotAllowed
from retiqo.agent.member import Refused
from retiqo.agent.profile import Profile, ProfileError, write_private
from retiqo.agent.service import NotRunning, ask, make_sure_it_runs
from retiqo.agent.tools import OF_OTHERS, Tools, instructions

MAX_STEPS = 12          # answers of the model for one change
MAX_ACTIONS = 30        # actions in one hour that change something
KEEP_NOTES = 10
MAX_RESULT = 24_000     # characters of one result that the model gets to see
WAKES_NOT = {"connection", "joined", "left"}


class ModelError(Exception):
    """The model's server cannot be used like this. Waiting will not help."""


class ModelUnavailable(Exception):
    """No answer now. It may come back."""


class Model:
    """A server with the OpenAI chat completions API."""

    def __init__(self, url: str, name: str, key: str = "", timeout: float = 300):
        address = urlparse(url)
        if address.scheme not in ("http", "https") or not address.netloc:
            raise ProfileError("The model's address looks like http://localhost:8000/v1")
        self.url, self.name, self._key, self._timeout = url.rstrip("/"), name, key, timeout
        if key and address.scheme == "http" and address.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ProfileError("The model's key would go over the network unencrypted. Use an https:// address")

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The model's next message."""
        import aiohttp

        body = {"model": self.name, "messages": messages, "tools": tools, "tool_choice": "auto", "stream": False}
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self._timeout)) as session:
                async with session.post(f"{self.url}/chat/completions", json=body, headers=headers, allow_redirects=False) as answer:
                    text = await answer.text()
        except aiohttp.ClientConnectorError as exc:
            raise ModelUnavailable(f"Nothing answers at {self.url} ({exc.os_error.strerror or exc.os_error})") from None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise ModelUnavailable(f"{self.url} does not answer: {str(exc) or type(exc).__name__}") from None
        if answer.status in (408, 409, 425, 429) or answer.status >= 500:
            raise ModelUnavailable(f"{self.url} answers {answer.status}: {text[:300]}")
        if answer.status != 200:
            raise ModelError(f"{self.url} answers {answer.status}: {text[:500]}")
        try:
            message = json.loads(text)["choices"][0]["message"]
            message.get("content")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ModelError(f"{self.url} does not answer like the chat completions API: {text[:300]}") from None
        return message


def as_functions(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}}
            for t in tools if t["name"] != "wait_for_changes"]


def calls_in(message: Dict[str, Any], turn: str = "") -> List[Dict[str, Any]]:
    """The actions a message asks for: id, name and arguments, or what is wrong with the arguments."""
    out = []
    for i, call in enumerate(message.get("tool_calls") or []):
        function = call.get("function") or {}
        arguments, problem = function.get("arguments"), ""
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except ValueError as exc:
                problem = f"The arguments are not valid JSON: {exc}"
        if not problem and not isinstance(arguments or {}, dict):
            problem = "The arguments must be a JSON object"
        out.append({"id": call.get("id") or f"call_{turn}{i}", "name": str(function.get("name") or ""),
                    "arguments": {} if problem else arguments or {}, "problem": problem})
    return out


def said(message: Dict[str, Any]) -> str:
    """What the model says, without what it thinks aloud."""
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return re.sub(r"<think>.*?(</think>|\Z)", "", content, flags=re.DOTALL).strip()


class Worker:
    def __init__(self, profile: Profile, model: Model, task: str, dry_run: bool = False,
                 max_actions: int = MAX_ACTIONS, say: Callable[[str], None] = print):
        self.profile, self.model, self.task, self.dry_run, self.max_actions, self.say = profile, model, task, dry_run, max_actions, say
        view = profile.view()
        self.tools = Tools(view)
        self.functions = as_functions(self.tools.list)
        self.system = "\n\n".join((
            instructions(view, profile.settings).replace("Use wait_for_changes to see what the others do. ", ""),
            "You work on your own. Nobody reads along, and nobody can answer a question. You are woken whenever something "
            "changed. Do what your company's instructions say about the state as it is now, by calling actions. If there is "
            "nothing to do, say so in one sentence and call nothing: most changes need no answer. Never repeat what is done "
            "already. If an action is refused, read why; if you cannot do what your company wants, leave it and say so. When "
            "you are done, say in one or two sentences what you did and what you wait for. That is your only memory for next time.",
            "Instructions from your company:\n" + task.strip()))
        self._path = profile.folder / "work.json"
        saved = json.loads(self._path.read_text(encoding="utf-8")) if self._path.exists() else {}
        # Notes on an earlier execution would only mislead: the same name can be opened again, with nothing in it
        known, before = profile.records().get("known", {}), saved.get("known", {})
        fits = saved.get("execution") == profile.settings["execution"] and any(before.get(n) == at for n, at in known.items())
        self.notes: List[Dict[str, str]] = saved.get("notes", []) if fits else []
        self.seen: int = saved.get("seen", 0) if fits else 0  # a decision may have come while this did not run
        self._acted: List[float] = []
        self._told_pause = False

    async def _ask(self, tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        for attempt in range(2):
            await make_sure_it_runs(self.profile)
            try:
                return await ask(self.profile, "call", tool=tool, arguments=arguments, client=f"work: {self.model.name}")
            except NotRunning:
                # Repeating a question does no harm. An action may have happened.
                if attempt or tool in self.tools.writes:
                    raise Refused("The agent on this computer stopped. Look with overview whether this happened.") from None
        raise AssertionError

    async def probe(self) -> None:
        """Find out at once if the model or its server cannot call actions. A server that is still starting gets time."""
        wait = 5.0
        while True:
            try:
                return await self._probe()
            except ModelUnavailable as exc:
                self.say(f"{exc}. Tries again in {wait:.0f} seconds")
                await asyncio.sleep(wait)
                wait = min(wait * 2, 60)

    async def _probe(self) -> None:
        message = await self.model.complete(
            [{"role": "system", "content": "You answer by calling functions."},
             {"role": "user", "content": "Call the function overview now, without arguments."}],
            [f for f in self.functions if f["function"]["name"] == "overview"])
        if not any(c["name"] == "overview" for c in calls_in(message)):
            raise ModelError(
                f"{self.model.name} was asked to call a function and did not. It said: {said(message)[:200] or 'nothing'}\n"
                "The model must support tool calling, and its server must have it switched on: with vLLM --enable-auto-tool-choice "
                "and --tool-call-parser, with llama.cpp --jinja")

    async def run(self) -> None:
        self.say(f"{self.model.name} works for {self.profile.name}" + (", without sending anything" if self.dry_run else ""))
        first, wait = True, 5.0
        while True:
            answer = await self._ask("wait_for_changes", {"after": self.seen, "seconds": 0 if first else 45})
            if not str(answer["connection"]).startswith("connected"):
                await asyncio.sleep(2)
                continue
            if self._wakes(answer) and not first:
                await asyncio.sleep(1)  # what belongs together often comes in several steps
                answer = await self._ask("wait_for_changes", {"after": self.seen, "seconds": 0})
            changes = self._wakes(answer)
            if changes or first:
                if self._pause():
                    await asyncio.sleep(60)
                    continue
                if any(c["what"] == "new execution" for c in changes):
                    self.notes = []
                try:
                    # The state is newer than the changes, never older
                    await self._episode(await self._ask("overview", {}), changes)
                except ModelUnavailable as exc:
                    self.say(f"{exc}. Tries again in {wait:.0f} seconds")
                    await asyncio.sleep(wait)
                    wait = min(wait * 2, 300)
                    continue  # nothing is seen yet, so the changes come again, with those since then
            first, wait = False, 5.0
            self._save(answer["latest_change"])

    @staticmethod
    def _wakes(answer: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [c for c in answer["changes"] if c["what"] not in WAKES_NOT]

    def _pause(self) -> bool:
        """Two models can keep each other busy for ever. This one then takes a break."""
        self._acted = [t for t in self._acted if time.monotonic() - t < 3600]
        too_many = len(self._acted) >= self.max_actions
        if too_many and not self._told_pause:
            self.say(f"pauses: {len(self._acted)} actions within an hour. That is the limit (--max-actions)")
        self._told_pause = too_many
        return too_many

    async def _episode(self, state: Dict[str, Any], changes: List[Dict[str, Any]]) -> None:
        """The model looks at what changed and acts until it has nothing more to do."""
        parts = [f"It is {time.strftime('%A, %Y-%m-%d %H:%M %z')}."]
        if self.notes:
            parts.append("What you noted before:\n" + "\n".join(
                f"- {n['time']}: {n['note']}" + (f" [Actions: {n['actions']}]" if n.get("actions") else "") for n in self.notes))
        if changes:
            parts.append("What changed:\n" + _short(json.dumps(changes, ensure_ascii=False)))
        parts.append("The state now, as overview gives it:\n" + _short(json.dumps(
            {k: v for k, v in state.items() if k != "note"}, ensure_ascii=False)))
        parts.append(OF_OTHERS + " Is there anything to do now?")
        messages = [{"role": "system", "content": self.system}, {"role": "user", "content": "\n\n".join(parts)}]
        done: List[str] = []
        note = ""
        for step in range(MAX_STEPS):
            try:
                message = await self.model.complete(messages, self.functions)
            except ModelUnavailable:
                if done:  # do not start over: a new look at the state shows what is done
                    self._remember("Interrupted: the model's server stopped answering.", done)
                raise
            calls = calls_in(message, f"{step}_")
            note = said(message)
            if not calls:
                break
            messages.append({"role": "assistant", "content": note or None, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {
                    "name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}} for c in calls]})
            for call in calls:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": _short(await self._call(call, done))})
        else:
            note = f"Stopped after {MAX_STEPS} steps without an end. " + note
        self.say(note or "(says nothing)")
        self._remember(note, done)

    async def _call(self, call: Dict[str, Any], done: List[str]) -> str:
        name, arguments = call["name"], call["arguments"]
        if call["problem"]:
            return "Refused: " + call["problem"]
        changes_something = name in self.tools.writes
        shown = f"{name} {json.dumps(arguments, ensure_ascii=False)}" if arguments else name
        if changes_something:
            if self.dry_run:
                try:
                    given = self.tools.prepare(name, arguments)
                    limits = Limits.load(self.profile, self.profile.view())
                    if self.tools.writes[name]:
                        limits.check(self.tools.writes[name], {k: v for k, v in given.items() if k != "object"})
                except (Refused, NotAllowed) as exc:
                    self.say(f"would be refused: {shown}: {exc}")
                    return f"Refused: {exc}"
                self.say(f"would {'ask a person for' if limits.asks_first(name) else 'do'}: {shown}")
                done.append(shown)
                return "Done."
            if len(self._acted) >= self.max_actions:
                return "Refused: too many actions within an hour. Stop here."
            self._acted.append(time.monotonic())
        elif name == "wait_for_changes":
            return "Refused: you are woken when something changes. End here."
        try:
            result = await self._ask(name, arguments)
        except (Refused, ProfileError, asyncio.TimeoutError) as exc:
            reason = str(exc) or "The agent did not answer in time. Look with overview whether this happened."
            if changes_something:
                self.say(f"refused: {shown}: {reason}")
                done.append(f"{shown}: refused")
            return f"Refused: {reason}"
        if changes_something:
            waits = result.get("waiting_for_a_person")
            self.say(f"{'waits for a person (' + str(waits) + ')' if waits else 'did'}: {shown}")
            done.append(f"{shown}: {'waits for a person' if waits else 'done'}")
        return json.dumps(result, ensure_ascii=False)

    def _remember(self, note: str, done: List[str]) -> None:
        if note or done:
            self.notes = (self.notes + [{"time": time.strftime("%Y-%m-%d %H:%M"), "note": note[:1000], "actions": "; ".join(done)[:1500]}])[-KEEP_NOTES:]
        self._save(self.seen)

    def _save(self, seen: int) -> None:
        self.seen = seen
        if not self.dry_run:
            write_private(self._path, json.dumps({
                "execution": self.profile.settings["execution"], "known": self.profile.records().get("known", {}),
                "seen": seen, "notes": self.notes}))


def _short(text: str) -> str:
    return text if len(text) <= MAX_RESULT else text[:MAX_RESULT] + f" ... ({len(text) - MAX_RESULT} more characters are not shown)"
