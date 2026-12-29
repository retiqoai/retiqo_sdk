# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""What a contract lets one role do, read from the contract's text."""
import json
from typing import Any, Dict, List, Optional

from retiqo.rti.contract import contract_fingerprint

OPERATORS = {"equals": "is", "gt": "is more than", "gte": "is at least", "lt": "is less than", "lte": "is at most",
             "in": "is one of", "exists": "has a value:"}
ROOT_ONLY = {"rightToDelete"}  # belongs to the host


class ObjectClass:
    def __init__(self, path: str, name: str, attributes: List[Dict[str, Any]], create: Optional[List[str]]):
        self.path = path  #: as the host knows it, such as ObjectRoot.Order
        self.name = name
        self.create = create
        self.attributes = {a["name"]: a for a in attributes if a["name"] not in ROOT_ONLY}


class Message:
    def __init__(self, path: str, name: str, parameters: List[str], send, receive):
        self.path, self.name, self.parameters, self.send, self.receive = path, name, parameters, send, receive


class LeaseKind:
    """All rules for one intent that the role may use."""

    def __init__(self, intent: str):
        self.intent = intent
        self.rules: List[Dict[str, Any]] = []
        self.classes: List[str] = []  #: whose objects the conditions look at
        self.conditions: List[str] = []  #: one text per rule


class RoleView:
    """The contract as one role sees it."""

    def __init__(self, text: str, role: str):
        self.text = text
        self.role = role.strip().lower()
        self.sha256 = contract_fingerprint(text)
        scd = json.loads(text)
        self.name, self.version = scd.get("name") or "", scd.get("version") or ""
        self.roles = [r.lower() for r in scd.get("roles") or []]
        if self.roles and self.role not in self.roles:
            raise ValueError(f"the contract has no role {role}. It has {', '.join(self.roles)}")
        self.classes: Dict[str, ObjectClass] = {}
        self.messages: Dict[str, Message] = {}
        for root in scd.get("entities") or []:
            for child in root.get("entities") or []:
                self._read_class(child, root["name"], root.get("attributes") or [], root.get("create"))
        for root in scd.get("interactions") or []:
            for child in root.get("interactions") or []:
                self._read_message(child, root["name"], root.get("parameters") or [], root.get("send"), root.get("receive"))
        self.predicates = {p["name"]: p for p in scd.get("predicates") or []}
        self.leases: Dict[str, LeaseKind] = {}
        for rule in sorted(scd.get("lease_rules") or [], key=lambda r: -(r.get("priority") or 0)):
            if self._may(rule.get("roles")):
                self._read_rule(rule)

    # Reading

    def _may(self, roles: Optional[List[str]]) -> bool:
        return roles is None or self.role in [r.strip().lower() for r in roles]

    def _unique(self, name: str, path: str, taken) -> str:
        return path.split(".", 1)[-1] if name in taken else name

    # A class has the attributes of the class above it, and its roles unless it says something else

    def _read_class(self, entity, parent: str, inherited, create) -> None:
        path = f"{parent}.{entity['name']}"
        create = entity.get("create", create)
        own = entity.get("attributes") or []
        attributes = [a for a in inherited if a["name"].lower() not in {o["name"].lower() for o in own}] + own
        name = self._unique(entity["name"], path, self.classes)
        self.classes[name] = ObjectClass(path, name, attributes, create)
        for child in entity.get("entities") or []:
            self._read_class(child, path, attributes, create)

    def _read_message(self, message, parent: str, inherited, send, receive) -> None:
        path = f"{parent}.{message['name']}"
        send, receive = message.get("send", send), message.get("receive", receive)
        parameters = list(dict.fromkeys(
            p if isinstance(p, str) else p["name"] for p in [*inherited, *(message.get("parameters") or [])]))
        name = self._unique(message["name"], path, self.messages)
        self.messages[name] = Message(path, name, parameters, send, receive)
        for child in message.get("interactions") or []:
            self._read_message(child, path, parameters, send, receive)

    def _read_rule(self, rule) -> None:
        kind = self.leases.setdefault(rule["intent"], LeaseKind(rule["intent"]))
        kind.rules.append(rule)
        predicate = self.predicates.get(rule.get("predicate") or "")
        if predicate is None:
            kind.conditions.append("always")
            return
        definition = predicate.get("definition") or {}
        for name in _classes_in(definition):
            if name not in kind.classes:
                kind.classes.append(name)
        words = _in_words(definition)
        kind.conditions.append(f"{predicate['description']} ({words})" if predicate.get("description") else words)

    # What the role may do

    def readable(self, name: str) -> List[str]:
        return [a for a, d in self.classes[name].attributes.items() if self._may(d.get("read"))]

    def writable(self, name: str) -> List[str]:
        return [a for a, d in self.classes[name].attributes.items() if self._may(d.get("write"))]

    def may_create(self, name: str) -> bool:
        return self._may(self.classes[name].create)

    def writers(self, name: str, attribute: str) -> Optional[List[str]]:
        return self.classes[name].attributes[attribute].get("write")

    def compared_with(self, name: str, attribute: str) -> List[str]:
        """The values that the contract's rules look for, by any role's rule."""
        found: List[str] = []

        def look(expression) -> None:
            if isinstance(expression, dict):
                if (str(expression.get("entity", "")).split(".")[-1].lower() == name.split(".")[-1].lower()
                        and str(expression.get("attribute", "")).lower() == attribute.lower() and "equals" in expression):
                    found.append(str(expression["equals"]))
                for value in expression.values():
                    look(value)
            elif isinstance(expression, list):
                for value in expression:
                    look(value)

        for predicate in self.predicates.values():
            look(predicate.get("definition"))
        return list(dict.fromkeys(found))

    def sendable(self) -> List[Message]:
        return [m for m in self.messages.values() if self._may(m.send)]

    def receivable(self) -> List[Message]:
        return [m for m in self.messages.values() if self._may(m.receive)]


def _classes_in(expression) -> List[str]:
    out: List[str] = []
    if isinstance(expression, dict):
        if "entity" in expression:
            out.append(expression["entity"].split(".")[-1])
        for key, value in expression.items():
            if key in ("all", "any"):
                out += [c for part in value for c in _classes_in(part)]
            elif key == "not":
                out += _classes_in(value)
            elif key in ("different_agents", "different_companies"):
                out += [v.rsplit(".", 1)[0].split(".")[-1] for v in value if v != "holder"]
    return list(dict.fromkeys(out))


def _in_words(expression) -> str:
    """A condition as a person would read it. What this does not know is shown as it stands."""
    if isinstance(expression, dict):
        if "all" in expression and len(expression) == 1:
            return "; ".join(_in_words(p) for p in expression["all"])
        if "any" in expression and len(expression) == 1:
            return "one of these: [" + " | ".join(_in_words(p) for p in expression["any"]) + "]"
        if "not" in expression and len(expression) == 1:
            return f"not ({_in_words(expression['not'])})"
        if {"entity", "attribute"} <= set(expression) and len(expression) == 3:
            (operator, value), = [(k, v) for k, v in expression.items() if k in OPERATORS] or [("", "")]
            if operator:
                return f"{expression['entity']}.{expression['attribute']} {OPERATORS[operator]} {json.dumps(value)}"
        for key, who in (("different_agents", "agents"), ("different_companies", "companies")):
            if set(expression) == {key}:
                names = ["you" if v == "holder" else v for v in expression[key]]
                return f"{', '.join(names)} come from different {who}"
    return json.dumps(expression)
