# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
The agent's place in an execution. It stays connected, comes back after a lost connection, keeps the shared state its
role may read, and looks after the records it wrote.
"""
import asyncio
import collections
import json
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from retiqo.agent.contract import RoleView
from retiqo.agent.profile import Profile
from retiqo.crypto.ec_key import ECKey
from retiqo.exceptions import (
    ActorAlreadyExecutionMember, ContractMismatch, ObjectAlreadyRegistered, RTIException,
    StateChannelExecutionAlreadyExists, StateChannelExecutionDoesNotExist,
)
from retiqo.rti.actor_surrogate import ActorSurrogate
from retiqo.rti.attribute_handle_set import AttributeHandleSetFactory
from retiqo.rti.rti import RTI
from retiqo.rti.supplied_attributes import SuppliedAttributesFactory
from retiqo.rti.supplied_parameters import SuppliedParametersFactory
from retiqo.transport.websocket_transport import WebSocketTransportProvider

CHECK_EVERY = 15        # seconds between looks whether the connection still works
CALL_TIMEOUT = 30       # a host that takes longer for one answer is taken for lost
HOST_GONE = 45          # seconds without an agent of the host company, until this one makes room too
RETRY_WAIT = 3          # for an execution that is not open yet
PROBLEM_WAIT = 30       # when a person has to do something first
NEW_CONTRACT = ("Once your company accepted the new version in the portal, download the setup file there again and run: "
                "retiqo-agent setup <file>")
MAX_EVENTS = 2000
MAX_VALUE = 20_000      # characters of one value


class Refused(Exception):
    """The action did not happen. The text says why."""


class _NoHost(Exception):
    """No agent of the company that hosts the execution is in it. It can only close it once everybody has left."""


class Record:
    """One object of the shared state, as far as this agent may see it."""

    def __init__(self, cls: str, handle: int):
        self.cls, self.handle = cls, handle
        self.values: Dict[str, str] = {}
        self.owned: Set[str] = set()
        self.author = ""        # device id
        self.registered_at = ""


def _clean(exc: BaseException) -> str:
    return str(exc).replace("RTI internal error: ", "").strip() or type(exc).__name__


class _Actor(ActorSurrogate):
    """Hands on what the host reports. Everything else of the interface does not concern this agent."""

    def __init__(self, member: "Member"):
        self.member = member
        self._base_state = None

    def set_base_state(self, base_state) -> None:
        self._base_state = base_state

    def get_base_state(self):
        return self._base_state

    async def discover_object_instance(self, the_object, the_object_class, object_name) -> None:
        self.member._discovered(the_object, the_object_class, object_name)

    async def reflect_attribute_values(self, the_object, the_attributes, user_supplied_tag) -> None:
        self.member._reflected(the_object, the_attributes)

    async def remove_object_instance(self, the_object, user_supplied_tag) -> None:
        self.member._removed(the_object)

    async def receive_interaction(self, interaction_class, the_interaction, user_supplied_tag) -> None:
        self.member._received(interaction_class, the_interaction)

    async def provide_attribute_value_update(self, the_object, the_attributes) -> None:
        self.member._later(self.member._provide(the_object))

    async def attribute_ownership_acquisition_notification(self, the_object, secured_attributes) -> None:
        self.member._answered(the_object, True)

    async def attribute_ownership_unavailable(self, the_object, the_attributes) -> None:
        if list(the_attributes):  # empty if everything asked for was free
            self.member._answered(the_object, False)


async def _nothing(self, *args, **kwargs) -> None:
    pass


for _name in list(_Actor.__abstractmethods__):
    setattr(_Actor, _name, _nothing)
_Actor.__abstractmethods__ = frozenset()


class Member:
    def __init__(self, profile: Profile, say: Callable[[str], None] = print):
        self.profile = profile
        self.view: RoleView = profile.view()
        self.say = say
        self.connected = False
        self.status = "starting"
        self.me: Dict[str, str] = {}
        self.others: Dict[str, Dict[str, str]] = {}  # device id -> who
        self.events = collections.deque(maxlen=MAX_EVENTS)
        # Numbers go on from the clock, so that a client that kept one from before a restart misses nothing
        self.last_event = int(time.time() * 1000)
        self._news = asyncio.Event()
        self._acting = asyncio.Lock()
        self._rti = self._transport = None
        self._stop = asyncio.Event()
        self._companies: Set[str] = set()
        self._host_seen = 0.0
        self._tasks: Set[asyncio.Future] = set()
        saved = profile.records()
        fits = saved.get("execution") == self.execution
        #: what this agent wrote: name -> {"class", "created", "values"}
        self.mine: Dict[str, Dict[str, Any]] = saved.get("mine", {}) if fits else {}
        #: objects and when they were registered, to tell the execution from a later one with the same name
        self.known: Dict[str, str] = saved.get("known", {}) if fits else {}
        self._reset()

    @property
    def execution(self) -> str:
        return self.profile.settings["execution"]

    def _reset(self) -> None:
        self.records: Dict[str, Record] = {}
        self._by_handle: Dict[int, str] = {}
        self._claims: Dict[int, asyncio.Future] = {}
        self.leases: Dict[str, Dict[str, Any]] = {}

    # --- events -------------------------------------------------------------------------------------------------

    def _event(self, what: str, **details: Any) -> None:
        self.last_event = max(self.last_event + 1, int(time.time() * 1000))
        self.events.append({**details, "number": self.last_event, "time": time.strftime("%H:%M:%S"), "what": what})
        self._news.set()

    def _set_status(self, status: str) -> None:
        if status != self.status:
            self.status = status
            self.say(status)
            self._event("connection", status=status)

    async def settled(self, seconds: float) -> None:
        """Wait until this agent, just started, has joined or knows why not."""
        deadline = time.monotonic() + seconds
        while self.status == "starting" and time.monotonic() < deadline:
            await asyncio.sleep(0.1)

    async def changes(self, after: int, seconds: float) -> List[Dict[str, Any]]:
        """What happened after an event's number. Waits up to ``seconds`` for the first."""
        deadline = time.monotonic() + seconds
        while True:
            self._news.clear()
            new = [e for e in self.events if e["number"] > after]
            left = deadline - time.monotonic()
            if new or left <= 0:
                return new
            try:
                await asyncio.wait_for(self._news.wait(), left)
                await asyncio.sleep(0.3)  # what belongs together comes together
            except asyncio.TimeoutError:
                pass

    # --- the connection -----------------------------------------------------------------------------------------

    async def run(self) -> None:
        """Stay in the execution until :meth:`stop`."""
        wait = 1.0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                await asyncio.wait_for(self._connect(), CALL_TIMEOUT)
                await self._stay()
            except asyncio.CancelledError:
                raise
            except _NoHost:
                self._set_status(f"left {self.execution}: {self.profile.settings.get('hosted_by') or 'the host company'} has no "
                                 "agent in it any more")
            except Exception as exc:
                self._set_status(f"not connected: {_clean(exc)}")
            finally:
                await self._disconnect()
            wait = 1.0 if time.monotonic() - started > 60 else min(wait * 2, 30)
            await self._pause(wait)

    def stop(self) -> None:
        self._stop.set()

    async def _pause(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _connect(self) -> None:
        settings, key = self.profile.settings, self.profile.key()
        private_key = bytes.fromhex(key["private_key"])
        self._transport = WebSocketTransportProvider(settings["host_url"], key["address"], private_key)
        await self._transport.connect()
        self._rti = await RTI.create_rti_surrogate_async(self._transport)
        if self._rti is None:
            raise ConnectionError(f"no answer from {settings['host_url']}")
        public_key = ECKey.from_private(private_key).get_public_key_bytes(compressed=False)
        self._public_key = public_key[1:] if public_key[:1] == b"\x04" else public_key

    async def _call(self, call: Awaitable, timeout: float = CALL_TIMEOUT):
        return await asyncio.wait_for(call, timeout)

    async def _stay(self) -> None:
        """Join as soon as that is possible, and return when the connection or the execution is gone."""
        while not self._stop.is_set():
            try:
                await self._join()
                break
            except _NoHost:
                self._set_status(f"waiting: {self.profile.settings.get('hosted_by') or 'the host company'} has no agent in "
                                 f"{self.execution} now")
                await self._pause(PROBLEM_WAIT)
            except StateChannelExecutionDoesNotExist:
                if not await self._create():
                    self._set_status(f"waiting: {self.execution} is not open yet")
                    await self._pause(RETRY_WAIT)
            except ActorAlreadyExecutionMember:
                self._set_status("waiting for the host to give up on this agent's earlier connection, up to three minutes")
                await self._pause(RETRY_WAIT)
            except ContractMismatch as exc:
                self._set_status(f"problem: {exc}. {NEW_CONTRACT}")
                await self._pause(PROBLEM_WAIT)
            except RTIException as exc:
                text = _clean(exc)
                self._set_status(f"problem: {text}" + (f" {NEW_CONTRACT}" if "version of the contract" in text else ""))
                await self._pause(PROBLEM_WAIT)
        while not self._stop.is_set():
            stop = asyncio.ensure_future(self._stop.wait())
            await asyncio.wait({stop, self._transport._recv_task}, timeout=CHECK_EVERY, return_when=asyncio.FIRST_COMPLETED)
            stop.cancel()
            if self._transport._recv_task.done():
                raise ConnectionError("the connection was lost")
            if not self._stop.is_set():
                await self._look_around()
                if time.monotonic() - self._host_seen > HOST_GONE:
                    raise _NoHost()

    async def _create(self) -> bool:
        contract_id = self.profile.settings.get("contract_id")
        if not contract_id:
            return False
        try:
            await self._call(self._rti.create_state_channel_execution(self.execution, contract_id))
            self.say(f"opened {self.execution}")
        except StateChannelExecutionAlreadyExists:
            pass
        return True

    async def _join(self) -> None:
        self._reset()
        await self._call(self._rti.join_state_channel_execution(
            self.profile.settings["agent_name"], self.execution, self._public_key, _Actor(self), contract=self.view.sha256,
            role=self.view.role), 60)
        self.me = json.loads(await self._call(self._rti.get_self()))
        if self.me["role"] != self.view.role:
            await self._call(self._rti.resign_state_channel_execution(4))
            raise RTIException(f"this agent has the role {self.me['role']} at the host, and was set up for {self.view.role}")
        await self._look_around()
        if not self._host_is_here():
            await self._call(self._rti.resign_state_channel_execution(4))
            raise _NoHost()
        await self._declare()
        await asyncio.sleep(1)  # what is there arrives
        await self._take_up_records()
        self.connected = True
        self._set_status(f"connected: in {self.execution} as {self.view.role}"
                         + (f" for {self.me['company']}" if self.me.get("company") else ""))

    async def _declare(self) -> None:
        running = json.loads(await self._call(self._rti.get_contract()))
        objects, messages = running["object_classes"], running["interaction_classes"]
        self._class, self._attribute, self._class_name = {}, {}, {}
        for name, c in self.view.classes.items():
            entry = objects[c.path.lower()]  # the host lists names in lower case
            self._class[name] = int(entry["handle"])
            self._class_name[int(entry["handle"])] = name
            self._attribute[name] = {a: int(entry["attributes"][a.lower()]) for a in c.attributes}
        for name in self.view.classes:
            writable, readable = self.view.writable(name), self.view.readable(name)
            if writable:
                await self._call(self._rti.publish_object_class(self._class[name], self._set(name, writable)))
            if readable:
                await self._call(self._rti.subscribe_object_class_attributes(self._class[name], self._set(name, readable)))
                await self._call(self._rti.request_class_attribute_value_update(self._class[name], self._set(name, readable)))
        self._message, self._message_name, self._parameter = {}, {}, {}
        for name, m in self.view.messages.items():
            entry = messages[m.path.lower()]
            self._message[name] = int(entry["handle"])
            self._message_name[int(entry["handle"])] = name
            self._parameter[name] = {p: int(entry["parameters"][p.lower()]) for p in m.parameters}
        for m in self.view.sendable():
            await self._call(self._rti.publish_interaction_class(self._message[m.name]))
        for m in self.view.receivable():
            await self._call(self._rti.subscribe_interaction_class(self._message[m.name]))

    def _set(self, cls: str, attributes):
        return AttributeHandleSetFactory.create([self._attribute[cls][a] for a in attributes])

    async def _look_around(self) -> None:
        """Who is here. This is also what notices a host that no longer answers."""
        members = json.loads(await self._call(self._rti.list_actors()))
        now = {m["device_id"]: {k: m[k] for k in ("name", "role", "company")} for m in members}
        if self.connected:
            for device, who in now.items():
                if device not in self.others:
                    self._event("joined", agent=who)
            for device, who in self.others.items():
                if device not in now:
                    self._event("left", agent=who)
        self.others = now
        self._companies = {m["company_id"] for m in members}
        if self._host_is_here():
            self._host_seen = time.monotonic()

    def _host_is_here(self) -> bool:
        host = self.profile.settings.get("hosted_by_id")
        return not host or bool(self.profile.settings.get("contract_id")) or host in self._companies

    async def _disconnect(self) -> None:
        self.connected = False
        for task in list(self._tasks):
            task.cancel()
        rti, transport, self._rti, self._transport = self._rti, self._transport, None, None
        if transport is None:
            return
        reader = transport._recv_task
        if rti is not None and reader is not None and not reader.done():
            for action in (4, 1):  # nothing owned; else let go of what it wrote, which stays
                try:
                    await asyncio.wait_for(rti.resign_state_channel_execution(action), 10)
                    break
                except Exception:
                    pass
        if rti is not None:
            try:
                RTI.destroy_rti_surrogate(rti)
            except Exception:
                pass
        try:
            await asyncio.wait_for(transport.disconnect(), 10)
        except Exception:
            pass

    # --- its own records ----------------------------------------------------------------------------------------

    def _save(self) -> None:
        self.profile.save_records({"execution": self.execution, "mine": self.mine, "known": self.known})

    async def _take_up_records(self) -> None:
        """Look after what this agent wrote earlier: the host forgets values that nobody looks after."""
        before = dict(self.known)
        for name in list(self.records):
            await self._learn_origin(name)
        same = any(before.get(name) == record.registered_at for name, record in self.records.items() if record.registered_at)
        if self.mine and not same:
            self._event("new execution", note=f"{self.execution} was opened anew. What this agent wrote before is not in it.",
                        earlier_objects=sorted(self.mine))
            self.mine = {}
        self.known = {name: r.registered_at for name, r in self.records.items()}
        for name, saved in list(self.mine.items()):
            try:
                if name in self.records or await self._find(name, saved["class"]):
                    await self._write(name, saved["values"])
                elif saved["created"]:
                    await self._register(saved["class"], name)
                    await self._write(name, saved["values"])
                else:
                    del self.mine[name]
            except Refused as exc:
                self._event("record lost", object=name, reason=str(exc))
                self.mine.pop(name, None)
        self._save()

    async def _find(self, name: str, cls: str) -> bool:
        """An object that is there although no value of it can be read."""
        try:
            handle = await self._call(self._rti.get_object_instance_handle(name))
        except RTIException:
            return False
        self._add(name, cls, handle)
        return True

    async def _learn_origin(self, name: str) -> None:
        record = self.records.get(name)
        if record is None or record.registered_at:
            return
        try:
            info = json.loads(await self._call(self._rti.get_object_info(record.handle)))
        except RTIException:
            return
        record.author, record.registered_at = info.get("registered_by", ""), info.get("registered_at", "")
        if self.connected:
            self.known[name] = record.registered_at
            self._save()

    # --- what the host reports ----------------------------------------------------------------------------------

    def _later(self, work: Awaitable) -> None:
        """For a callback, which must not wait for the host."""
        async def guarded():
            try:
                await work
            except (Refused, RTIException, asyncio.TimeoutError) as exc:
                self.say(f"could not do something the host asked for: {_clean(exc)}")

        task = asyncio.ensure_future(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _add(self, name: str, cls: str, handle: int) -> Record:
        record = self.records.get(name)
        if record is None or record.handle != handle:
            record = self.records[name] = Record(cls, handle)
            self._by_handle[handle] = name
        return record

    def _discovered(self, handle, class_handle, name) -> None:
        cls = self._class_name.get(class_handle)
        if cls is None or name in self.records:
            return
        self._add(name, cls, handle)
        if self.connected:
            self._event("new object", object=name, **{"class": cls})
            self._later(self._learn_origin(name))

    def _reflected(self, handle, values) -> None:
        name = self._by_handle.get(handle)
        if name is None:
            return
        record = self.records[name]
        names = {h: a for a, h in self._attribute[record.cls].items()}
        changed = {}
        for h, value in values:
            text = bytes(value).decode("utf-8", errors="replace")
            if h in names and record.values.get(names[h]) != text:
                record.values[names[h]] = changed[names[h]] = text
        if changed and self.connected:
            self._event("changed", object=name, **{"class": record.cls}, values=changed)

    def _removed(self, handle) -> None:
        name = self._by_handle.pop(handle, None)
        if name is not None:
            record = self.records.pop(name)
            self.mine.pop(name, None)
            self.known.pop(name, None)
            self._event("object removed", object=name, **{"class": record.cls})
            self._save()

    def _received(self, interaction_class, values) -> None:
        name = self._message_name.get(interaction_class)
        if name:
            names = {h: p for p, h in self._parameter[name].items()}
            self._event("message", message=name, values={
                names[h]: bytes(v).decode("utf-8", errors="replace") for h, v in values if h in names})

    async def _provide(self, handle) -> None:
        name = self._by_handle.get(handle)
        record = self.records.get(name) if name else None
        if record and name in self.mine:
            await self._send(record, {a: v for a, v in self.mine[name]["values"].items() if a in record.owned})

    def _answered(self, handle, got_it: bool) -> None:
        answer = self._claims.get(handle)
        if answer and not answer.done():
            answer.set_result(got_it)

    # --- acting -------------------------------------------------------------------------------------------------

    def _need_connection(self) -> None:
        if not self.connected:
            raise Refused(f"This agent is not in the execution now ({self.status}). Nothing was sent.")

    def record(self, name: str, cls: Optional[str] = None) -> Record:
        record = self.records.get(name)
        if record is None or (cls and record.cls != cls):
            there = sorted(n for n, r in self.records.items() if not cls or r.cls == cls)
            raise Refused(f"There is no {cls or 'object'} named \"{name}\" that this agent can see. "
                          + (f"There are: {', '.join(there[:30])}" if there else "There is none yet."))
        return record

    async def _send(self, record: Record, values: Dict[str, str]) -> None:
        if values:
            supplied = SuppliedAttributesFactory.create()
            for attribute, value in values.items():
                supplied.add(self._attribute[record.cls][attribute], value.encode("utf-8"))
            await self._call(self._rti.update_attribute_values(record.handle, supplied, b""))

    async def _write(self, name: str, values: Dict[str, str]) -> None:
        record = self.records[name]
        missing = [a for a in values if a not in record.owned]
        if missing:
            answer = self._claims[record.handle] = asyncio.get_running_loop().create_future()
            try:
                await self._call(self._rti.attribute_ownership_acquisition_if_available(record.handle, self._set(record.cls, missing)))
                if not await asyncio.wait_for(answer, 15):
                    raise Refused(f"Another agent looks after {' or '.join(missing)} of {name}. Only one can write a value.")
            except RTIException as exc:
                raise Refused(_clean(exc)) from exc
            except asyncio.TimeoutError:
                raise Refused("The host did not answer in time") from None
            finally:
                self._claims.pop(record.handle, None)
            record.owned.update(missing)
        try:
            await self._send(record, values)
        except RTIException as exc:
            raise Refused(_clean(exc)) from exc
        record.values.update(values)

    async def _register(self, cls: str, name: str) -> None:
        try:
            handle = await self._call(self._rti.register_object_instance(self._class[cls], name))
        except ObjectAlreadyRegistered:
            raise Refused(f"There is an object named \"{name}\" already. Names are unique in an execution.") from None
        except RTIException as exc:
            raise Refused(_clean(exc)) from exc
        record = self._add(name, cls, handle)
        record.owned.update(self.view.writable(cls))  # who registers an object owns all it may write

    async def create(self, cls: str, name: str, values: Dict[str, str]) -> None:
        async with self._acting:
            self._need_connection()
            await self._register(cls, name)
            self.mine[name] = {"class": cls, "created": True, "values": dict(values)}
            self._save()
            await self._write(name, values)
            await self._learn_origin(name)

    async def update(self, cls: str, name: str, values: Dict[str, str]) -> None:
        async with self._acting:
            self._need_connection()
            self.record(name, cls)
            await self._write(name, values)
            self.mine.setdefault(name, {"class": cls, "created": False, "values": {}})["values"].update(values)
            self._save()

    async def send(self, message: str, values: Dict[str, str]) -> None:
        async with self._acting:
            self._need_connection()
            supplied = SuppliedParametersFactory.create()
            for parameter, value in values.items():
                supplied.add(self._parameter[message][parameter], value.encode("utf-8"))
            try:
                await self._call(self._rti.send_interaction(self._message[message], supplied, b""))
            except RTIException as exc:
                raise Refused(_clean(exc)) from exc

    async def request_lease(self, intent: str, scope: str) -> Dict[str, Any]:
        async with self._acting:
            self._need_connection()
            try:
                lease = json.loads(await self._call(self._rti.request_lease(intent, "", scope)))
            except RTIException as exc:  # LeaseDenied with the reason, mostly
                raise Refused(_clean(exc)) from exc
            self.leases[lease["id"]] = lease
            return lease

    async def finish_lease(self, lease_id: str, use: bool) -> None:
        async with self._acting:
            self._need_connection()
            lease = self.leases.get(lease_id)
            if lease is None:
                raise Refused("This agent has no such lease. It may be from before a restart: leases are short.")
            try:
                await self._call(self._rti.use_lease(lease_id, lease.get("scope_hash", "")) if use
                                 else self._rti.revoke_lease(lease_id, "revoked by its holder"))
            except RTIException as exc:
                raise Refused(_clean(exc)) from exc
