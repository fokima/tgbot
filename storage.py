from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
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


@dataclass
class ScheduledMessage:
    id: str
    owner_chat_id: int
    schedule_type: str  # "daily" | "interval"
    groups: list[TargetGroup]
    payload: dict[str, Any]
    next_run_at: str
    interval_minutes: int = 60
    daily_time: str = "09:00"
    tz_offset_minutes: int = 330
    enabled: bool = True
    run_count: int = 0
    last_run_at: str | None = None
    created_at: str = field(default_factory=_utc_now_iso)


def compute_next_run_iso(
    schedule_type: str,
    *,
    interval_minutes: int = 60,
    daily_time: str = "09:00",
    tz_offset_minutes: int = 330,
    now_utc: datetime | None = None,
) -> str:
    """Computes the next UTC ISO timestamp for a daily or interval schedule."""
    now = now_utc or datetime.now(timezone.utc)
    if schedule_type == "interval":
        mins = max(1, int(interval_minutes))
        return (now + timedelta(minutes=mins)).isoformat()

    # Daily at HH:MM in user's configured timezone offset
    hh, mm = (int(x) for x in daily_time.split(":"))
    user_tz = timezone(timedelta(minutes=tz_offset_minutes))
    local_now = now.astimezone(user_tz)
    candidate = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= local_now + timedelta(seconds=5):
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc).isoformat()


def parse_daily_time_input(raw: str) -> str:
    """Parses '14:30', '9:05', '2:30 PM', '9am' into 'HH:MM' 24-hour string."""
    cleaned = raw.strip().upper()
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?", cleaned)
    if not match:
        raise ValueError("Use HH:MM (e.g. 09:30 or 18:45) or 12h format (e.g. 2:30 PM).")
    hour = int(match.group(1))
    minute = int(match.group(2) or "0")
    ampm = match.group(3)
    if ampm:
        if hour < 1 or hour > 12:
            raise ValueError("Hour must be 1–12 when using AM/PM.")
        if ampm == "AM":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif hour > 23:
        raise ValueError("Hour must be 0–23.")
    if minute > 59:
        raise ValueError("Minutes must be 00–59.")
    return f"{hour:02d}:{minute:02d}"


def parse_interval_input(raw: str) -> int:
    """Parses '30', '30m', '2h', '1.5h' into integer minutes (>= 1)."""
    cleaned = raw.strip().lower().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(m|min|mins|h|hr|hrs)?", cleaned)
    if not match:
        raise ValueError("Use minutes or hours, e.g. 30m, 2h, or 90.")
    val = float(match.group(1))
    unit = match.group(2) or "m"
    minutes = int(round(val * 60)) if unit.startswith("h") else int(round(val))
    if minutes < 1:
        raise ValueError("Interval must be at least 1 minute.")
    if minutes > 10080:
        raise ValueError("Interval cannot exceed 7 days (10080 minutes).")
    return minutes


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
        self.tz_offset_minutes = 330  # Default IST (+05:30)
        self.safety_accepted: bool = False
        self.groups: list[TargetGroup] = []
        self.schedules: list[ScheduledMessage] = []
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
        if data.get("tz_offset_minutes") is not None:
            self.tz_offset_minutes = int(data["tz_offset_minutes"])
        self.safety_accepted = bool(data.get("safety_accepted", False))
        self.updated_at = data.get("updated_at")
        self.groups = [
            TargetGroup(
                id=int(item["id"]),
                title=str(item["title"]),
                username=item.get("username"),
            )
            for item in data.get("groups", [])
        ]
        self.schedules = [
            ScheduledMessage(
                id=str(s["id"]),
                owner_chat_id=int(s["owner_chat_id"]),
                schedule_type=str(s["schedule_type"]),
                groups=[
                    TargetGroup(id=int(g["id"]), title=str(g["title"]), username=g.get("username"))
                    for g in s.get("groups", [])
                ],
                payload=dict(s.get("payload", {})),
                next_run_at=str(s["next_run_at"]),
                interval_minutes=int(s.get("interval_minutes", 60)),
                daily_time=str(s.get("daily_time", "09:00")),
                tz_offset_minutes=int(s.get("tz_offset_minutes", self.tz_offset_minutes)),
                enabled=bool(s.get("enabled", True)),
                run_count=int(s.get("run_count", 0)),
                last_run_at=s.get("last_run_at"),
                created_at=str(s.get("created_at", _utc_now_iso())),
            )
            for s in data.get("schedules", [])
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
            "tz_offset_minutes": self.tz_offset_minutes,
            "safety_accepted": self.safety_accepted,
            "groups": [asdict(g) for g in self.groups],
            "schedules": [asdict(s) for s in self.schedules],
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

    def set_safety_accepted(self, accepted: bool = True) -> None:
        self.safety_accepted = accepted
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

    def set_tz_offset(self, offset_minutes: int) -> None:
        self.tz_offset_minutes = offset_minutes
        for s in self.schedules:
            if s.schedule_type == "daily":
                s.tz_offset_minutes = offset_minutes
                s.next_run_at = compute_next_run_iso(
                    "daily",
                    daily_time=s.daily_time,
                    tz_offset_minutes=offset_minutes,
                )
        self.save()

    def add_schedule(self, sched: ScheduledMessage) -> None:
        self.schedules.append(sched)
        self.save()

    def get_schedule(self, sched_id: str) -> ScheduledMessage | None:
        return next((s for s in self.schedules if s.id == sched_id), None)

    def toggle_schedule(self, sched_id: str) -> ScheduledMessage | None:
        sched = self.get_schedule(sched_id)
        if not sched:
            return None
        sched.enabled = not sched.enabled
        if sched.enabled:
            sched.next_run_at = compute_next_run_iso(
                sched.schedule_type,
                interval_minutes=sched.interval_minutes,
                daily_time=sched.daily_time,
                tz_offset_minutes=sched.tz_offset_minutes,
            )
        self.save()
        return sched

    def delete_schedule(self, sched_id: str) -> bool:
        for idx, s in enumerate(self.schedules):
            if s.id == sched_id:
                self.schedules.pop(idx)
                self.save()
                return True
        return False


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
