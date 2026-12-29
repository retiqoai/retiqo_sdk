# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""Actions that wait for a person. They are kept in a file, so they are still there after a restart."""
import json
import time
from typing import Any, Callable, Dict, List, Optional

from retiqo.agent.profile import Profile, write_private

KEEP = 24 * 3600  #: seconds until a request that nobody answered is dropped


class Approvals:
    def __init__(self, profile: Profile):
        self._path = profile.folder / "approvals.json"
        data = json.loads(self._path.read_text(encoding="utf-8")) if self._path.exists() else {}
        self._last: int = data.get("last", 0)
        self._waiting: Dict[str, Dict[str, Any]] = data.get("waiting", {})

    def _save(self) -> None:
        write_private(self._path, json.dumps({"last": self._last, "waiting": self._waiting}))

    def drop(self, wanted: Callable[[Dict[str, Any]], bool]) -> List[Dict[str, Any]]:
        out = [r for r in self._waiting.values() if wanted(r)]
        for request in out:
            del self._waiting[str(request["number"])]
        if out:
            self._save()
        return out

    def waiting(self) -> List[Dict[str, Any]]:
        return sorted(self._waiting.values(), key=lambda r: r["number"])

    def ask(self, action: str, arguments: Dict[str, Any], by: str, execution: str, state: Dict[str, Any]) -> Dict[str, Any]:
        """The request, with "new" if it was not waiting already. ``state``: what the agent knew when it asked."""
        for request in self._waiting.values():
            if (request["action"], request["arguments"], request["execution"]) == (action, arguments, execution):
                return {**request, "new": False}
        self._last += 1
        request = {"number": self._last, "action": action, "arguments": arguments, "by": by, "asked": time.time(),
                   "execution": execution, "state": state}
        self._waiting[str(self._last)] = request
        self._save()
        return {**request, "new": True}

    def take(self, number: int) -> Optional[Dict[str, Any]]:
        """The request, which then no longer waits."""
        request = self._waiting.pop(str(number), None)
        if request:
            self._save()
        return request
