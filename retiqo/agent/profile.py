# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""What one agent keeps on this computer: its settings, its key, the contract its company accepted, and its records."""
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from retiqo.agent.contract import RoleView


class ProfileError(Exception):
    """Something is missing or wrong. The text says what to do."""


def home() -> Path:
    return Path(os.environ.get("RETIQO_AGENT_HOME") or Path.home() / ".retiqo" / "agents")


def write_private(path: Path, text: str) -> None:
    """Replace the file as a whole, readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    new = path.with_name(f"{path.name}.{os.getpid()}.new")
    if new.exists():
        new.unlink()
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8", newline="") as file:
        file.write(text)
    os.replace(new, path)


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", name).lower()).strip("-")[:40] or "agent"


class Profile:
    def __init__(self, name: str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
            raise ProfileError("An agent's name on this computer has up to 40 lower-case letters, digits and dashes")
        self.name = name
        self.folder = home() / name
        self.settings: Dict[str, Any] = {}

    # The files
    @property
    def log(self) -> Path:
        return self.folder / "agent.log"

    @property
    def actions(self) -> Path:
        return self.folder / "actions.jsonl"

    @property
    def running(self) -> Path:
        return self.folder / "running.json"

    def exists(self) -> bool:
        return (self.folder / "settings.json").exists()

    def load(self) -> "Profile":
        if not self.exists():
            raise ProfileError(f"There is no agent {self.name} on this computer. Run: retiqo-agent setup")
        self.settings = json.loads((self.folder / "settings.json").read_text(encoding="utf-8"))
        return self

    def save(self, settings: Dict[str, Any], contract: str) -> None:
        RoleView(contract, settings["role"])  # raises if the two do not fit together
        write_private(self.folder / "contract.scd", contract)
        write_private(self.folder / "settings.json", json.dumps(settings, indent=2) + "\n")
        self.settings = settings

    def view(self) -> RoleView:
        with open(self.folder / "contract.scd", encoding="utf-8", newline="") as file:  # byte for byte: it has a fingerprint
            return RoleView(file.read(), self.settings["role"])

    def key(self) -> Optional[Dict[str, str]]:
        path = self.folder / "key.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def save_key(self, address: str, private_key: bytes, agent_id: str) -> None:
        write_private(self.folder / "key.json", json.dumps(
            {"agent_id": agent_id, "address": address, "private_key": private_key.hex()}, indent=2) + "\n")

    def records(self) -> Dict[str, Any]:
        """What this agent wrote, to look after it again when it comes back."""
        path = self.folder / "records.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def save_records(self, records: Dict[str, Any]) -> None:
        write_private(self.folder / "records.json", json.dumps(records))

    def save_lease(self, lease_id: str, token: str) -> Path:
        """For the system that checks it. Files of earlier leases go after a day."""
        folder = self.folder / "leases"
        for old in folder.glob("*.jwt") if folder.exists() else []:
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
        path = folder / (re.sub(r"[^A-Za-z0-9-]", "_", lease_id)[:64] + ".jwt")
        write_private(path, token + "\n")
        return path

    def note_action(self, **entry: Any) -> None:
        with open(os.open(self.actions, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as file:
            file.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}) + "\n")


def all_profiles() -> List[Profile]:
    return [Profile(p.parent.name).load() for p in sorted(home().glob("*/settings.json"))]


def find(name: Optional[str]) -> Profile:
    if name:
        return Profile(name).load()
    known = all_profiles()
    if len(known) == 1:
        return known[0]
    if not known:
        raise ProfileError("There is no agent on this computer yet. Run: retiqo-agent setup")
    raise ProfileError(f"Say which agent with --agent: {', '.join(p.name for p in known)}")
