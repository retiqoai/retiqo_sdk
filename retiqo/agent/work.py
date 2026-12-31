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
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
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
NOTHING = "NOTHING TO DO"
ONLY_WORDS = "You called no action, so nothing has happened: what you write here reaches nobody."
NO_ACTION = "none"
MAX_TOKENS = 4000       # of one answer, with what the model thinks before it. Small models can repeat themselves without end
SLOW = 30               # seconds for an answer, from which on it is worth a line
LOOK_AGAIN = (20, 60, 180)  # seconds, after a model that did nothing, although there seems to be something


class ModelError(Exception):
    """The model's server cannot be used like this. Waiting will not help."""


class ModelUnavailable(Exception):
    """No answer now. It may come back."""


class Model:
    """A server with the OpenAI chat completions API."""

    def __init__(self, url: str, name: str, key: str = "", timeout: float = 300, max_tokens: int = MAX_TOKENS):
        address = urlparse(url)
        if address.scheme not in ("http", "https") or not address.netloc:
            raise ProfileError("The model's address looks like http://localhost:8000/v1")
        self.url, self.name, self._key, self._timeout = url.rstrip("/"), name, key, timeout
        self._limit = {"max_tokens": max_tokens} if max_tokens else {}
        self._forms = True  # whether the server can hold a model to a form
        self.last = ""  # how long the last answer was, if the server says so
        if key and address.scheme == "http" and address.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ProfileError("The model's key would go over the network unencrypted. Use an https:// address")

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
                       form: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The model's next message. form: a JSON schema that the answer has to follow, instead of tools."""
        import aiohttp

        body = {"model": self.name, "messages": messages, "stream": False, **self._limit}
        if form is None:
            body.update(tools=tools, tool_choice="auto")
        elif self._forms:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "decision", "schema": form}}
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self._timeout)) as session:
                async with session.post(f"{self.url}/chat/completions", json=body, headers=headers, allow_redirects=False) as answer:
                    text = await answer.text()
        except aiohttp.ClientConnectorError as exc:
            raise ModelUnavailable(f"Nothing answers at {self.url} ({exc.os_error.strerror or exc.os_error})") from None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise ModelUnavailable(f"{self.url} does not answer: {str(exc) or type(exc).__name__}") from None
        if answer.status >= 500 and "response_format" in body:
            # Some servers fail on a form they cannot use, others have a bad moment. Without the form it is clear which
            self._forms = False
            try:
                return await self.complete(messages, tools, form)
            except ModelUnavailable:
                self._forms = True
                raise
        if answer.status in (408, 409, 425, 429) or answer.status >= 500:
            raise ModelUnavailable(f"{self.url} answers {answer.status}: {text[:300]}")
        if answer.status == 400 and "max_tokens" in self._limit and "max_tokens" in text:
            # Newer models of OpenAI want the other name for it
            self._limit = {"max_completion_tokens": self._limit["max_tokens"]} if "max_completion_tokens" in text else {}
            return await self.complete(messages, tools, form)
        if answer.status == 400 and "response_format" in body:
            self._forms = False
            return await self.complete(messages, tools, form)
        if answer.status != 200:
            raise ModelError(f"{self.url} answers {answer.status}: {text[:500]}")
        try:
            whole = json.loads(text)
            message = whole["choices"][0]["message"]
            message.get("content")
            tokens = (whole.get("usage") or {}).get("completion_tokens")
            self.last = (f", {tokens} tokens" if tokens else "") + (
                ". It was cut off there (--max-tokens)" if whole["choices"][0].get("finish_reason") == "length" else "")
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


def as_form(tools: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One decision: why, which action, and what goes with it. The reason comes first, so that a model thinks before it chooses."""
    def choice(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return {"type": "object", "additionalProperties": False, "required": ["reason", "action", "arguments"], "properties": {
            "reason": {"type": "string"}, "action": {"type": "string", "enum": [name]}, "arguments": arguments}}
    return {"anyOf": [choice(t["name"], t["inputSchema"]) for t in tools if t["name"] != "wait_for_changes"]
            + [choice(NO_ACTION, {"type": "object", "properties": {}, "additionalProperties": False})]}


def ask_for_form(tools: List[Dict[str, Any]]) -> str:
    lines = []
    for t in tools:
        if t["name"] == "wait_for_changes":
            continue
        fields, needed = t["inputSchema"]["properties"], t["inputSchema"]["required"]
        lines.append(f"- {t['name']}: {t['description'][:160]}" + "".join(
            f"\n    {f}{' (needed)' if f in needed else ''}: {d['description'][:160]}" for f, d in fields.items()))
    return (
        "Answer with one JSON object and nothing else. What it says is carried out:\n"
        '{"reason": "what you read and which instruction applies, in one or two sentences", "action": "the name of an action", '
        '"arguments": {"name": "value"}}\n'
        f'If nothing is to be done, the action is "{NO_ACTION}" and the arguments are {{}}. The actions:\n' + "\n".join(lines))


def decision_in(message: Dict[str, Any], turn: str) -> Dict[str, Any]:
    """The decision in an answer that follows the form: the reason, and the action like calls_in gives it, or None."""
    text = said(message)
    try:
        found, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        reason, name, arguments = str(found.get("reason") or ""), str(found["action"]), found.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("The arguments must be a JSON object")
    except (ValueError, KeyError, AttributeError) as exc:
        return {"reason": text, "call": {"id": turn, "name": "", "arguments": {}, "problem": f"This is not a decision in the form asked for: {exc}"}}
    call = None if name.lower() == NO_ACTION else {"id": turn, "name": name, "arguments": arguments, "problem": ""}
    return {"reason": reason, "call": call}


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
        self._form, self._ask_for_form = as_form(self.tools.list), ask_for_form(self.tools.list)
        self._declined: Set[Any] = set()  # values that the model decided not to write
        self._by_form = False  # for models that write about an action instead of calling it
        self.system = "\n\n".join((
            instructions(view, profile.settings).replace("Use wait_for_changes to see what the others do. ", ""),
            "You work on your own. Nobody reads along, and nobody can answer a question. You are woken whenever something "
            "changed. Do what your company's instructions say about the state as it is now, by calling actions: only that has an "
            f"effect. If there is nothing to do, call nothing and answer only: {NOTHING}. Most changes need no answer. Never repeat what is done "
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
        self._written: Dict[str, Set[str]] = {}  # object -> values, since the model was woken
        self._unsettled = False  # the last answer was neither an action nor "nothing to do"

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
        told = ""  # why it is not in the execution
        again: List[float] = []  # when to look once more, although nothing has changed
        while True:
            seconds = 0 if first else max(0, min(45, int(again[0] - time.monotonic()) + 1)) if again else 45
            answer = await self._ask("wait_for_changes", {"after": self.seen, "seconds": seconds})
            connection = str(answer["connection"])
            if connection != told and connection != "starting" and (told or not connection.startswith("connected")):
                self.say(f"the agent is {connection}" if connection.startswith("connected") else f"not in the execution. {connection}")
                told = "" if connection.startswith("connected") else connection
            if not connection.startswith("connected"):
                await asyncio.sleep(2)
                continue
            if self._wakes(answer) and not first:
                await asyncio.sleep(1)  # what belongs together often comes in several steps
                answer = await self._ask("wait_for_changes", {"after": self.seen, "seconds": 0})
            changes = self._wakes(answer)
            due = bool(again) and time.monotonic() >= again[0]
            if changes or first or due:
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
                if not self._unsettled:
                    again = []
                elif due and not changes:
                    again = again[1:]
                else:
                    again = [time.monotonic() + s for s in LOOK_AGAIN]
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
            parts.append("What changed:\n" + _latest(changes))
        parts.append("The state now, as overview gives it:\n" + _fit(
            {k: v for k, v in state.items() if k != "note"}, {c.get("object") for c in changes}))
        missing, open_values = _missing(state), {(o["object"], v) for o, values in _open_values(state) for v in values}
        if missing:
            parts.append(missing)
        parts.append(OF_OTHERS + " Is there anything to do now?")
        if self._by_form:
            parts.append(self._ask_for_form)
        messages = [{"role": "system", "content": self.system}, {"role": "user", "content": "\n\n".join(parts)}]
        done: List[str] = []
        before: List[Any] = []
        note, misses, reminded = "", 0, False
        self._written = {}
        for step in range(MAX_STEPS):
            started = time.monotonic()
            try:
                message = await (self.model.complete(messages, [], self._form) if self._by_form
                                 else self.model.complete(messages, self.functions))
            except ModelUnavailable:
                if done:  # do not start over: a new look at the state shows what is done
                    self._remember("Interrupted: the model's server stopped answering.", done)
                raise
            took = time.monotonic() - started
            if took > SLOW:
                self.say(f"{self.model.name} took {took:.0f} seconds for one answer{getattr(self.model, 'last', '')}")

            if self._by_form:
                decision = decision_in(message, f"call_{step}")
                note, call = decision["reason"], decision["call"]
                misses += bool(call and call["problem"])
                if misses <= 1 and not reminded and (call is None or (call["name"], call["arguments"]) in before) and self._half_done(open_values):
                    reminded = True
                    messages += [{"role": "assistant", "content": note[:500] or "..."},
                                 {"role": "user", "content": self._rest(open_values) + "\n\n" + self._ask_for_form}]
                    continue
                if call is None or misses > 1 or (call["name"], call["arguments"]) in before:
                    break
                before.append((call["name"], call["arguments"]))
                if call["name"] in self.tools.writes:
                    self.say("because: " + " ".join(note.split()))
                messages += [
                    {"role": "assistant", "content": json.dumps(
                        {"reason": note[:500], "action": call["name"], "arguments": call["arguments"]}, ensure_ascii=False)},
                    {"role": "user", "content": f"The result:\n{_short(await self._call(call, done))}\n\nIs there anything else to do "
                                                f"now? Answer in the same form, with \"{NO_ACTION}\" if not."}]
                continue

            calls = calls_in(message, f"{step}_")
            note = said(message)
            if not calls and not reminded and self._half_done(open_values):
                # Small models take a value for the whole job, for example what they found for the decision
                reminded = True
                messages += [{"role": "assistant", "content": note[:500] or "..."}, {"role": "user", "content": self._rest(open_values)}]
                continue
            if not calls:
                # "Nothing to do" counts only if it is the whole answer and nothing is open. Models also write it below a summary
                if done or not missing and note.upper().strip(" .!*\n") == NOTHING:
                    break
                # Small models like to describe what should be done, or to claim that it is done. In a form they cannot
                self._by_form = True
                self.say(f"{self.model.name} wrote about an action and called none. From now on it has to answer with a decision in a fixed form")
                messages += [{"role": "assistant", "content": note[:500] or "..."},
                             {"role": "user", "content": "\n\n".join(filter(None, (ONLY_WORDS, missing, self._ask_for_form)))}]
                continue
            messages.append({"role": "assistant", "content": note or None, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {
                    "name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}} for c in calls]})
            for call in calls:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": _short(await self._call(call, done))})
        else:
            note = f"Stopped after {MAX_STEPS} steps without an end. " + note
        # Nothing done, although a value of this role is missing: worth another look, even if the model sees nothing to do
        # does. But only once for each value: a role need not write all that it may
        half_done = self._half_done(open_values)
        self._unsettled = (not done and self._by_form and (misses > 1 or not open_values <= self._declined)
                           # In a form, a "no" to the reminder is an answer. Without one it may be just talk
                           or bool(half_done) and not self._by_form)
        if self._by_form and not misses:
            self._declined |= open_values if reminded else open_values - half_done
        self.say(" ".join(note.split()) or "(says nothing)")
        # What a model only talked about would mislead it the next time
        self._remember("" if self._unsettled else note, done)

    def _half_done(self, open_values: Set[Tuple[str, str]]) -> Set[Tuple[str, str]]:
        """What is missing in the objects that the model has just written to."""
        return {(o, v) for o, v in open_values if o in self._written and v not in self._written[o]} - self._declined

    def _rest(self, open_values: Set[Tuple[str, str]]) -> str:
        return ("You wrote to these objects, but not these values:\n"
                + "\n".join(f"- {o}: {v}" for o, v in sorted(self._half_done(open_values)))
                + "\nIf your company's instructions want one of them now, write it with the matching update_ action. If not, end here.")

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
                self._note_written(arguments)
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
            self._note_written(arguments)
        return _fit(result) if name == "overview" else json.dumps(result, ensure_ascii=False)

    def _note_written(self, arguments: Dict[str, Any]) -> None:
        if isinstance(arguments.get("object"), str):
            self._written.setdefault(arguments["object"], set()).update(k for k in arguments if k != "object")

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


def _open_values(state: Dict[str, Any]) -> List[Tuple[Dict[str, Any], List[str]]]:
    found = [(o, [a for a in o["no_value_yet"] if a in o["you_can_write"]])
             for o in state.get("objects") or [] if o.get("no_value_yet") and o.get("you_can_write")]
    return [(o, values) for o, values in found if values]


def _missing(state: Dict[str, Any]) -> str:
    """Where nobody has written yet what this role can write. Small models overlook it in a long state."""
    # With what the object says, so that a model doesn't take that from its notes on an earlier one
    lines = [f"- {o['object']}: {', '.join(values)}\n  The object says: {json.dumps(o.get('values', {}), ensure_ascii=False)[:800]}"
             for o, values in reversed(_open_values(state))]
    return "" if not lines else (
        "Your role can write these values, and nobody has yet. If your company's instructions ask for one of them, write it now "
        "with the matching update_ action:\n" + "\n".join(lines[:5]) + (f"\nand {len(lines) - 5} older ones" if len(lines) > 5 else ""))


def _latest(changes: List[Dict[str, Any]]) -> str:
    """The changes. If they are too many, the latest."""
    kept: List[str] = []
    room = MAX_RESULT // 3
    for change in reversed(changes):
        text = json.dumps(change, ensure_ascii=False)
        room -= len(text)
        if room < 0 and kept:
            kept.append(json.dumps(f"{len(changes) - len(kept)} earlier changes are not shown"))
            break
        kept.append(_short(text))
    return "[" + ", ".join(reversed(kept)) + "]"


def _fit(state: Dict[str, Any], changed: Iterable[Any] = ()) -> str:
    """The state, small enough for the model. What has just changed, what still lacks a value of ours and what is newest is
    shown as it is; of the rest it gets the names, and can look them up."""
    text = json.dumps(state, ensure_ascii=False)
    objects = state.get("objects")
    if len(text) <= MAX_RESULT or not isinstance(objects, list):
        return _short(text)
    changed = set(changed)

    def urgent(o: Dict[str, Any]) -> bool:
        return o["object"] in changed or bool(set(o.get("no_value_yet", ())) & set(o.get("you_can_write", ())))

    newest = list(reversed(range(len(objects))))
    room = MAX_RESULT - len(json.dumps({**state, "objects": []}, ensure_ascii=False)) - MAX_RESULT // 6
    shown = set()
    for i in [i for i in newest if urgent(objects[i])] + [i for i in newest if not urgent(objects[i])]:
        size = len(json.dumps(objects[i], ensure_ascii=False))
        if size <= room:
            shown.add(i)
            room -= size
    rest: Dict[str, List[str]] = {}
    for i in newest:
        if i not in shown:
            rest.setdefault(objects[i]["class"], []).append(objects[i]["object"])
    names, left = {}, MAX_RESULT // 6
    for cls, all_names in rest.items():
        some: List[str] = []
        for n in all_names:
            left -= len(n) + 4
            if left < 0:
                some.append(f"and {len(all_names) - len(some)} older ones")
                break
            some.append(n)
        names[cls] = some
    return _short(json.dumps({
        **{k: v for k, v in state.items() if k != "objects"},
        "objects": [o for i, o in enumerate(objects) if i in shown],
        "older_objects_only_by_name": names,
        "how_to_see_them": "Call overview with the name as object.",
    }, ensure_ascii=False))


def _short(text: str) -> str:
    return text if len(text) <= MAX_RESULT else text[:MAX_RESULT] + f" ... ({len(text) - MAX_RESULT} more characters are not shown)"
