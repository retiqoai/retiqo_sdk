# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
What a company allows its own agent, on top of what the contract allows its role.

The running agent applies these to every action, whichever model or program asks for it. They are kept on this computer:
neither the host nor the other companies know them. A model is told that a value is not allowed, but not where the limit is.
"""
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from retiqo.agent.contract import RoleView
from retiqo.agent.profile import Profile, ProfileError, write_private

BOUNDS = ("at_least", "at_most")
ALL = "all"  # every action that changes something, also those that a later contract adds
FOLLOW_UP = ("use_lease", "revoke_lease")  # only report on a lease that was already issued
EVENTS = {"approval": "somebody has to approve an action", "lease": "a lease was issued"}


class NotAllowed(Exception):
    """The company does not allow this. The text is for the model, so it does not say where the limit is."""


def comparable(text: str) -> Optional[Tuple[str, Any]]:
    """A plain number or a date (YYYY-MM-DD), to compare with another of the same kind. None for everything else."""
    text = text.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return "date", date.fromisoformat(text)
        except ValueError:
            return None
    if re.fullmatch(r"[+-]?\d{1,30}(\.\d{1,30})?", text):
        try:
            return "number", Decimal(text)
        except InvalidOperation:
            return None
    return None


def _checked(data: Any) -> Dict[str, Any]:
    """A file that somebody edited must not lose a limit in silence. Raises ValueError."""
    def need(right: bool, what: str) -> None:
        if not right:
            raise ValueError(f"limits.json: {what}")
    need(isinstance(data, dict) and set(data) <= {"values", "ask_first", "on"}, "takes values, ask_first and on")
    values, ask_first, on = data.get("values", {}), data.get("ask_first", []), data.get("on", {})
    need(isinstance(values, dict), "values must be an object")
    for name, limit in values.items():
        need(isinstance(limit, dict) and bool(limit) and set(limit) <= {*BOUNDS, "one_of"},
             f"{name} takes at_least, at_most and one_of")
        need(all(isinstance(limit[k], str) and comparable(limit[k]) for k in BOUNDS if k in limit),
             f"the bounds of {name} must be numbers or dates, in quotes")
        need(isinstance(limit.get("one_of", []), list), f"one_of of {name} must be a list")
    need(isinstance(ask_first, list) and all(isinstance(a, str) for a in ask_first), "ask_first must be a list of actions")
    need(isinstance(on, dict) and set(on) <= set(EVENTS) and all(isinstance(c, str) for c in on.values()),
         f"on takes {' and '.join(EVENTS)}")
    return data


class Limits:
    def __init__(self, view: RoleView, data: Optional[Dict[str, Any]] = None):
        data = data or {}
        self.view = view
        #: "Class.attribute" or "Message.parameter" -> {"at_least", "at_most", "one_of"}
        self.values: Dict[str, Dict[str, Any]] = data.get("values", {})
        #: names of actions that a person has to approve
        self.ask_first: List[str] = data.get("ask_first", [])
        #: commands to run, by event
        self.on: Dict[str, str] = data.get("on", {})

    @classmethod
    def load(cls, profile: Profile, view: RoleView) -> "Limits":
        path = profile.folder / "limits.json"
        return cls(view, _checked(json.loads(path.read_text(encoding="utf-8")))) if path.exists() else cls(view)

    def save(self, profile: Profile) -> None:
        write_private(profile.folder / "limits.json", json.dumps(
            {"values": self.values, "ask_first": self.ask_first, "on": self.on}, indent=2) + "\n")

    def asks_first(self, action: str) -> bool:
        return action in self.ask_first or (ALL in self.ask_first and action not in FOLLOW_UP)

    # Changing them

    def _field(self, name: str) -> str:
        """The name as the contract writes it."""
        owner, _, field = name.rpartition(".")
        for known, fields in [(c.name, c.attributes) for c in self.view.classes.values()] + [
                (m.name, m.parameters) for m in self.view.messages.values()]:
            if known.lower() == owner.lower():
                for f in fields:
                    if f.lower() == field.lower():
                        return f"{known}.{f}"
        raise ProfileError(f"The contract has no {name}. Write it as Class.value, for example "
                           + next((f"{c.name}.{a}" for c in self.view.classes.values() for a in c.attributes), "Offer.price"))

    def set_value(self, name: str, at_least=None, at_most=None, one_of=None) -> str:
        name = self._field(name)
        limit = {}
        for key, bound in (("at_least", at_least), ("at_most", at_most)):
            if bound is not None:
                if comparable(bound) is None:
                    raise ProfileError(f"{bound} is neither a plain number, such as 640 or 12.50, nor a date, such as 2027-03-31")
                limit[key] = bound.strip()
        if one_of:
            limit["one_of"] = list(one_of)
        if not limit:
            raise ProfileError("Say what the limit is: --at-least, --at-most or --one-of")
        if len({comparable(limit[k])[0] for k in BOUNDS if k in limit}) > 1:
            raise ProfileError("--at-least and --at-most must both be numbers or both be dates")
        self.values[name] = limit
        return name

    def remove_value(self, name: str) -> None:
        for known in list(self.values):
            if known.lower() == name.lower():
                del self.values[known]
                return
        raise ProfileError(f"There is no limit for {name}")

    # Applying them

    def outdated(self) -> List[str]:
        """Limits for values that the contract no longer has."""
        out = []
        for name in self.values:
            try:
                self._field(name)
            except ProfileError:
                out.append(name)
        return out

    def _for(self, owner: str, field: str) -> List[Dict[str, Any]]:
        """All limits for a value. One for a class holds for its subclasses too."""
        found = []
        for name, limit in self.values.items():
            limited, _, limited_field = name.rpartition(".")
            if limited_field.lower() != field.lower():
                continue
            if limited == owner:
                found.append(limit)
            elif owner in self.view.classes and limited in self.view.classes:
                if self.view.classes[owner].path.startswith(self.view.classes[limited].path + "."):
                    found.append(limit)
        return found

    def check(self, owner: str, given: Dict[str, str]) -> None:
        """Raise NotAllowed if one of the values is outside what the company allows."""
        for field, value in given.items():
            for limit in self._for(owner, field):
                if "one_of" in limit and value not in limit["one_of"]:
                    raise NotAllowed(f"{field} may only be {' or '.join(json.dumps(v) for v in limit['one_of'])}")
                for key, wrong in (("at_least", "below"), ("at_most", "above")):
                    if key not in limit:
                        continue
                    kind, bound = comparable(limit[key])
                    said = comparable(value)
                    if said is None or said[0] != kind:
                        raise NotAllowed(f"{field} must be a plain number, without a currency or unit" if kind == "number"
                                         else f"{field} must be a date written as YYYY-MM-DD")
                    if said[1] < bound if key == "at_least" else said[1] > bound:
                        raise NotAllowed(f"{field} is {wrong} what your company allows")

    def in_words(self) -> List[str]:
        out = []
        for name, limit in self.values.items():
            parts = [f"at least {limit['at_least']}" if "at_least" in limit else "",
                     f"at most {limit['at_most']}" if "at_most" in limit else "",
                     f"one of {', '.join(limit['one_of'])}" if "one_of" in limit else ""]
            out.append(f"{name}: {', '.join(p for p in parts if p)}")
        return out
