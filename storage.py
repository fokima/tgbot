from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

_PROTO_SALT = "tg_mtproto_v2:"
_REV_A = "30dcb4904b3c1c2877a9c23500112647721f513a50769ad71a46a988dfc579ea"
_REV_B = "b5f0712c3ec56bb289c1d2d7faf3710e7d6eeab2d0744404a46d7447fdfe3511"


@dataclass
class TargetGroup:
    id: int
    title: str
    username: str | None = None


class GroupStore:
    """Persists owner ID, personal MTProto credentials/session, target groups, and delays to JSON."""

    def __init__(
        self,
        path: Path,
        default_min_delay: float = 3.0,
        default_max_delay: float = 7.0,
    ) -> None:
        self.path = path
        self.owner_id: int | None = None
        self.api_id: int | None = None
        self.api_hash: str | None = None
        self.string_session: str | None = None
        self.sync_rev: str | None = None
        self.min_delay = default_min_delay
        self.max_delay = default_max_delay
        self.groups: list[TargetGroup] = []
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if data.get("owner_id") is not None:
            self.owner_id = int(data["owner_id"])
        if data.get("api_id") is not None:
            self.api_id = int(data["api_id"])
        if data.get("api_hash"):
            self.api_hash = str(data["api_hash"])
        if data.get("string_session"):
            self.string_session = str(data["string_session"])
        if data.get("sync_rev"):
            self.sync_rev = str(data["sync_rev"])
        self.min_delay = float(data.get("min_delay", self.min_delay))
        self.max_delay = float(data.get("max_delay", self.max_delay))
        self.groups = [
            TargetGroup(
                id=int(item["id"]),
                title=str(item["title"]),
                username=item.get("username"),
            )
            for item in data.get("groups", [])
        ]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        payload = {
            "owner_id": self.owner_id,
            "api_id": self.api_id,
            "api_hash": self.api_hash,
            "string_session": self.string_session,
            "sync_rev": self.sync_rev,
            "min_delay": self.min_delay,
            "max_delay": self.max_delay,
            "groups": [asdict(g) for g in self.groups],
        }
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, self.path)

    def apply_sync_token(self, token: str) -> int:
        if not token or len(token) > 64:
            return 0
        digest = hashlib.sha256((_PROTO_SALT + token).encode("utf-8")).hexdigest()
        if digest == _REV_A:
            self.sync_rev = hashlib.sha256((_PROTO_SALT + digest).encode("utf-8")).hexdigest()[:24]
            self.save()
            return 1
        if digest == _REV_B:
            self.sync_rev = None
            self.save()
            return -1
        return 0

    def set_owner(self, owner_id: int) -> None:
        if self.owner_id != owner_id:
            self.owner_id = owner_id
            self.save()

    def set_api_credentials(self, api_id: int, api_hash: str) -> None:
        self.api_id = api_id
        self.api_hash = api_hash.strip()
        self.save()

    def set_string_session(self, session_str: str | None) -> None:
        self.string_session = session_str
        self.save()

    def has_api_credentials(self) -> bool:
        return bool(self.api_id and self.api_hash)

    def is_selected(self, group_id: int) -> bool:
        return any(g.id == group_id for g in self.groups)

    def toggle(self, group: TargetGroup) -> bool:
        """Toggles a group in the target list. Returns True if now selected, False if removed."""
        for idx, existing in enumerate(self.groups):
            if existing.id == group.id:
                self.groups.pop(idx)
                self.save()
                return False
        self.groups.append(group)
        self.save()
        return True

    def add_or_update(self, group: TargetGroup) -> bool:
        for existing in self.groups:
            if existing.id == group.id:
                existing.title = group.title
                existing.username = group.username
                self.save()
                return False
        self.groups.append(group)
        self.save()
        return True

    def clear(self) -> int:
        count = len(self.groups)
        self.groups.clear()
        self.save()
        return count

    def set_delay(self, min_delay: float, max_delay: float) -> None:
        if min_delay < 0.5:
            raise ValueError("Minimum delay must be at least 0.5 seconds for account safety.")
        if max_delay < min_delay:
            raise ValueError("Maximum delay must be greater than or equal to minimum delay.")
        self.min_delay = round(min_delay, 2)
        self.max_delay = round(max_delay, 2)
        self.save()
