# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""The contract an execution runs: its fingerprint, and the handles of its names."""
import hashlib
import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Union

Expected = Union[str, "os.PathLike[str]", Iterable[Union[str, "os.PathLike[str]"]]]


def contract_fingerprint(contract: Union[str, bytes, "os.PathLike[str]"]) -> str:
    """The fingerprint of a contract, as the portal shows it: the SHA-256 of its exact text.

    :param contract: a path (``pathlib.Path``) of a file downloaded from the portal, or the text itself. A space or a
        line end more makes another fingerprint, so take the file as it is.
    """
    if isinstance(contract, os.PathLike):
        with open(contract, "rb") as file:
            contract = file.read()
    return hashlib.sha256(contract.encode("utf-8") if isinstance(contract, str) else contract).hexdigest()


def expected_fingerprints(contract: Expected) -> List[str]:
    """The fingerprints meant by the ``contract`` of ``join_state_channel_execution``."""
    out = []
    for one in [contract] if isinstance(contract, (str, os.PathLike)) else list(contract):
        if isinstance(one, os.PathLike):
            one = contract_fingerprint(one)
        elif not re.fullmatch(r"[0-9a-fA-F]{64}", one.strip()):
            raise ValueError("contract must be a fingerprint from the portal (64 characters, 0-9 and a-f), or the "
                             "pathlib.Path of a contract downloaded from there")
        out.append(one.strip().lower())
    if not out:
        raise ValueError("contract names no contract to expect")
    return out


class ContractNames:
    """Finds handles and names as the host does, which compares names without regard to case."""

    def __init__(self, contract: Dict[str, Any]):
        self._classes = {kind: self._read(contract[key], members) for kind, key, members in (
            ("object", "object_classes", "attributes"), ("interaction", "interaction_classes", "parameters"))}

    @staticmethod
    def _read(classes: Dict[str, Any], members: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {"handles": {}, "names": {}, "members": {}}
        for name, entry in classes.items():
            handle = int(entry["handle"])
            out["handles"][name.lower()] = handle
            out["names"][handle] = name
            out["members"][handle] = {"handles": {n.lower(): int(h) for n, h in entry[members].items()},
                                      "names": {int(h): n for n, h in entry[members].items()}}
        return out

    # None means: ask the host, which knows more classes than those of the contract, and says best what is wrong

    def class_handle(self, kind: str, name: str) -> Optional[int]:
        return self._classes[kind]["handles"].get(str(name).lower())

    def class_name(self, kind: str, handle: int) -> Optional[str]:
        return self._classes[kind]["names"].get(handle)

    def member_handle(self, kind: str, name: str, which_class: int) -> Optional[int]:
        return self._classes[kind]["members"].get(which_class, {}).get("handles", {}).get(str(name).lower())

    def member_name(self, kind: str, handle: int, which_class: int) -> Optional[str]:
        return self._classes[kind]["members"].get(which_class, {}).get("names", {}).get(handle)


def parse_contract(answer: str) -> Optional[Dict[str, Any]]:
    """The host's answer, with the fingerprint of the text it holds. None from hosts that do not tell."""
    if not answer:
        return None
    contract = json.loads(answer)
    contract["sha256"] = contract_fingerprint(contract["scd"])  # not taken from the host
    return contract
