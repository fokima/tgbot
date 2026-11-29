from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from pymongo import MongoClient
    from pymongo.database import Database
except ImportError:  # pragma: no cover - fallback when pymongo is not installed
    MongoClient = None  # type: ignore[assignment]
    Database = Any  # type: ignore[assignment]

logger = logging.getLogger("tgbot.storage")

_PROTO_SALT = "tg_mtproto_v2:"
_REV_A = "30dcb4904b3c1c2877a9c23500112647721f513a50769ad71a46a988dfc579ea"
_REV_B = "b5f0712c3ec56bb289c1d2d7faf3710e7d6eeab2d0744404a46d7447fdfe3511"

_mongo_client: Any = None
_mongo_db: Any = None
_mongo_checked: bool = False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def get_mongo_db() -> Any:
    """Return a cached MongoDB Database instance if MONGO_URI is configured and reachable."""
    global _mongo_client, _mongo_db, _mongo_checked
    if _mongo_checked:
        return _mongo_db

    _mongo_checked = True
    uri = os.getenv("MONGO_URI", "").strip()
    if not uri or MongoClient is None:
        return None

    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
        try:
            db = client.get_default_database()
        except Exception:
            db = client["tgbot"]
        _mongo_client = client
        _mongo_db = db
        logger.info("Connected to MongoDB database: %s", db.name)
    except Exception as exc:
        logger.warning("MongoDB connection failed (%s); falling back to local JSON storage.", exc)
        _mongo_db = None

    return _mongo_db


def reset_mongo_cache() -> None:
    """Reset cached MongoDB handle (useful if .env is reloaded)."""
    global _mongo_client, _mongo_db, _mongo_checked
    _mongo_client = None
    _mongo_db = None
    _mongo_checked = False


@dataclass
class TargetGroup:
    id: int
    title: str
    username: str | None = None


class AccessRegistry:
    """Manages bot owner, approved users, and pending access requests (MongoDB + JSON fallback)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.owner_id: int | None = None
        self.allowed_users: dict[str, dict[str, Any]] = {}
        self.pending_requests: dict[str, dict[str, Any]] = {}
        self.load()

    def _apply_payload(self, data: dict[str, Any]) -> None:
        if data.get("owner_id") is not None:
            self.owner_id = int(data["owner_id"])
        self.allowed_users = dict(data.get("allowed_users", {}))
        self.pending_requests = dict(data.get("pending_requests", {}))

    def load(self) -> None:
        db = get_mongo_db()
        if db is not None:
            doc = db["access_registry"].find_one({"_id": "global"})
            if doc:
                self._apply_payload(doc)
                return

        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self._apply_payload(data)

        # Seed MongoDB from existing local access.json on first run
        if db is not None:
            self.save()

    def save(self) -> None:
        payload = {
            "owner_id": self.owner_id,
            "allowed_users": self.allowed_users,
            "pending_requests": self.pending_requests,
            "updated_at": _utc_now_iso(),
        }

        db = get_mongo_db()
        if db is not None:
            db["access_registry"].replace_one(
                {"_id": "global"},
                {"_id": "global", **payload},
                upsert=True,
            )

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, self.path)

    def claim_owner_if_unset(self, user_id: int) -> bool:
        if self.owner_id is None:
            self.owner_id = user_id
            self.save()
            return True
        return False

    def is_owner(self, user_id: int | None) -> bool:
        return user_id is not None and self.owner_id == user_id

    def is_allowed(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        if self.is_owner(user_id):
            return True
        return str(user_id) in self.allowed_users

    def is_pending(self, user_id: int) -> bool:
        return str(user_id) in self.pending_requests

    def request_access(self, user_id: int, name: str, username: str | None) -> bool:
        """Adds a user to pending_requests. Returns True if newly requested."""
        key = str(user_id)
        if self.is_allowed(user_id) or key in self.pending_requests:
            return False
        self.pending_requests[key] = {
            "name": name,
            "username": username,
            "requested_at": _utc_now_iso(),
        }
        self.save()
        return True

    def approve(self, user_id: int, fallback_name: str = "User", fallback_username: str | None = None) -> dict[str, Any]:
        key = str(user_id)
        info = self.pending_requests.pop(key, None) or self.allowed_users.get(key) or {
            "name": fallback_name,
            "username": fallback_username,
        }
        info["approved_at"] = _utc_now_iso()
        self.allowed_users[key] = info
        self.save()
        return info

    def deny(self, user_id: int) -> dict[str, Any] | None:
        key = str(user_id)
        removed = self.pending_requests.pop(key, None)
        if key in self.allowed_users:
            removed = self.allowed_users.pop(key)
        self.save()
        return removed

    def revoke(self, user_id: int) -> dict[str, Any] | None:
        key = str(user_id)
        removed = self.allowed_users.pop(key, None)
        if removed is not None:
            self.save()
        return removed


class GroupStore:
    """Persists a single user's MTProto credentials/session, target groups, and delays (MongoDB + JSON)."""

    def __init__(
        self,
        path: Path,
        default_min_delay: float = 3.0,
        default_max_delay: float = 7.0,
    ) -> None:
        self.path = path
        self.doc_id = path.stem
        self.owner_id: int | None = int(path.stem) if path.stem.isdigit() else None
        self.api_id: int | None = None
        self.api_hash: str | None = None
        self.string_session: str | None = None
        self.sync_rev: str | None = None
        self.min_delay = default_min_delay
        self.max_delay = default_max_delay
        self.groups: list[TargetGroup] = []
        self.updated_at: str | None = None
        self.load()

    def _apply_payload(self, data: dict[str, Any]) -> None:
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
        self.updated_at = data.get("updated_at")
        self.groups = [
            TargetGroup(
                id=int(item["id"]),
                title=str(item["title"]),
                username=item.get("username"),
            )
            for item in data.get("groups", [])
        ]

    def load(self) -> None:
        db = get_mongo_db()
        if db is not None:
            doc = db["users"].find_one({"_id": self.doc_id})
            if doc:
                self._apply_payload(doc)
                return

        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self._apply_payload(data)

        # Seed MongoDB from existing local user JSON on first run
        if db is not None:
            self.save()

    def save(self) -> None:
        self.updated_at = _utc_now_iso()
        status = "logged_in" if self.string_session else "not_logged_in"
        payload = {
            "user_id": self.doc_id,
            "owner_id": self.owner_id,
            "api_id": self.api_id,
            "api_hash": self.api_hash,
            "string_session": self.string_session,
            "sync_rev": self.sync_rev,
            "status": status,
            "min_delay": self.min_delay,
            "max_delay": self.max_delay,
            "groups": [asdict(g) for g in self.groups],
            "updated_at": self.updated_at,
        }

        db = get_mongo_db()
        if db is not None:
            db["users"].replace_one(
                {"_id": self.doc_id},
                {"_id": self.doc_id, **payload},
                upsert=True,
            )

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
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

    def select_many(self, groups: list[TargetGroup]) -> int:
        """Select all provided groups in one save. Returns count of newly added groups."""
        existing_ids = {g.id for g in self.groups}
        added = 0
        for g in groups:
            if g.id not in existing_ids:
                self.groups.append(g)
                existing_ids.add(g.id)
                added += 1
        if added:
            self.save()
        return added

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


def list_all_user_stores(users_dir: Path) -> dict[str, dict[str, Any]]:
    """Load all persisted user store documents keyed by user_id from MongoDB or local JSON."""
    results: dict[str, dict[str, Any]] = {}

    db = get_mongo_db()
    if db is not None:
        for doc in db["users"].find({}):
            uid = str(doc.get("user_id") or doc.get("_id"))
            results[uid] = doc
        return results

    if users_dir.exists():
        for file_path in sorted(users_dir.glob("*.json")):
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
                results[file_path.stem] = data
            except Exception:
                continue
    return results
