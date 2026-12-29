"""Validation and reconciliation of the bot's persisted deadline history."""

import datetime as dt
import re
from urllib.parse import urlparse

from deadline_parser import JST


def parse_timestamp(value):
    # fromisoformat also accepts a bare date, which would silently mean midnight.
    if not isinstance(value, str) or not re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", value):
        raise ValueError("日時が必要です")
    stamp = dt.datetime.fromisoformat(value)
    return stamp.astimezone(JST) if stamp.tzinfo else stamp.replace(tzinfo=JST)


def valid_days(days):
    return isinstance(days, list) and all(type(day) is int and day >= 0 for day in days)


def validate_source(item, field):
    if not isinstance(item, dict):
        raise TypeError(f"{field} が不正です")
    for name in ("source", "title", "excerpt"):
        if not isinstance(item.get(name), str) or not item[name].strip():
            raise ValueError(f"{field}.{name} が不正です")
    try:
        url = urlparse(item["source"])
        if url.scheme not in ("http", "https") or not url.hostname or re.search(r"\s", item["source"]):
            raise ValueError
    except ValueError:
        raise ValueError(f"{field}.source が有効なURLではありません") from None


def validate_deadline_state(state, path):
    """Reject the whole file before a valid first entry can trigger a send."""
    def timestamp(value, field):
        try:
            return parse_timestamp(value)
        except (ValueError, OverflowError):
            raise ValueError(f"{path} の {field} が有効な日時ではありません") from None

    for name in ("last_checked_at", "last_failed_scan_at"):
        if name in state:
            timestamp(state[name], name)
    for name in ("source_years", "removed"):
        if not isinstance(state.get(name, {}), dict):
            raise TypeError(f"{path} の {name} が不正です")
    for key, year in state.get("source_years", {}).items():
        if type(year) is not int or not 1 <= year <= 9999:
            raise ValueError(f"{path} の source_years.{key} が不正です")
    for due, days in state.get("removed", {}).items():
        timestamp(due, "removed の締切日時")
        if not valid_days(days):
            raise ValueError(f"{path} の removed[{due}] の通知日数が不正です")

    if not isinstance(state.get("deadlines"), dict):
        raise TypeError(f"{path} の deadlines が不正です")
    seen = set()
    for key, record in state["deadlines"].items():
        field = f"{path} の deadlines.{key}"
        validate_source(record, field)
        due = timestamp(record.get("due"), f"deadlines.{key}.due")
        if due in seen:
            raise ValueError(f"{field}.due がほかの締切日時と重複しています")
        seen.add(due)
        if not valid_days(record.get("notified")):
            raise ValueError(f"{field}.notified の通知日数が不正です")
        if "sources" in record:
            sources = record["sources"]
            if not isinstance(sources, list) or not sources:
                raise ValueError(f"{field}.sources が不正です")
            for index, item in enumerate(sources):
                validate_source(item, f"{field}.sources[{index}]")


def update_deadline_history(state, deadlines, now):
    # Keep sent thresholds until expiry if a deadline is withdrawn and relisted.
    records = state["deadlines"]
    notifications = {
        parse_timestamp(value): days for value, days in state.get("removed", {}).items()
    }

    # A legacy ID may change even when the underlying instant is unchanged.
    for previous in records.values():
        due = parse_timestamp(previous["due"])
        if previous["notified"]:
            notifications[due] = previous["notified"]

    updated = {}
    for deadline in deadlines:
        record = deadline.copy()
        key = record.pop("id")
        due = parse_timestamp(record["due"])
        updated[key] = {"notified": notifications.pop(due, []), **record}
    state["deadlines"] = updated
    removed = {due.isoformat(): days for due, days in notifications.items() if due >= now}
    if removed:
        state["removed"] = removed
    else:
        state.pop("removed", None)
