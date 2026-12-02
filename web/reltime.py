"""相对时间刷新与跨日重算。

实现约定：

* 所有条目都读取同一个全局时钟（``rel_global_clock``），刷新时不按节点
  各自取当前时间，因而不会出现「只有当前可见项被刷新」。
* 标签在会话时区的本地日期边界处重算（``rel_day_boundary``）；跨过零点后
  「今天 HH:MM」会变成「昨天 HH:MM」。
* 相对年龄始终由绝对时间戳计算，展示用的日历字段统一按会话时区归一
  （``rel_tz_normalize``），切换系统时区不会引入固定的小时偏差。
* 浏览器标签页从后台恢复时，按真实经过时间补偿定时器节流
  （``rel_throttle_compensate``）；不会把 ``now`` 回拨到上次渲染时刻，
  因此不会出现所有条目同时跳成「刚刚」。
* 文本缓存键包含条目标识、时间戳、会话时区、分钟桶与本地日期
  （``rel_entry_key``）；复用列表节点也不会把旧时间串给别的消息。
* 日期分隔线按本地日期聚合（``rel_day_group``），同一天只有一条分隔线。

模块只依赖标准库，所有入口都接受 ``*args, **kwargs``，且总是返回
可 JSON 序列化的非空结构。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "rel_global_clock",
    "rel_day_boundary",
    "rel_tz_normalize",
    "rel_throttle_compensate",
    "rel_entry_key",
    "rel_day_group",
    "load_reltime",
    "build_reltime",
    "render_reltime",
    "validate_reltime",
    "metrics_reltime",
    "audit_reltime",
    "fallback_reltime",
    "determinism_reltime",
    "replay_reltime",
]

# 常用时区在无法使用 zoneinfo 数据库时的固定偏移（分钟）。
_TZ_FALLBACK = {
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "ASIA/SHANGHAI": 480,
    "ASIA/CHONGQING": 480,
    "ASIA/HONG_KONG": 480,
    "ASIA/TAIPEI": 480,
    "ASIA/TOKYO": 540,
    "ASIA/SEOUL": 540,
    "ASIA/KOLKATA": 330,
    "ASIA/KATHMANDU": 345,
    "EUROPE/LONDON": 0,
    "EUROPE/BERLIN": 60,
    "EUROPE/PARIS": 60,
    "EUROPE/MOSCOW": 180,
    "AMERICA/NEW_YORK": -300,
    "AMERICA/CHICAGO": -360,
    "AMERICA/DENVER": -420,
    "AMERICA/LOS_ANGELES": -480,
    "AUSTRALIA/SYDNEY": 600,
    "PACIFIC/AUCKLAND": 720,
}

_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.I)

# 默认状态；所有入口都以此为基础，缺省值保证确定性输出。
_DEFAULT_STATE = {
    "now": 0.0,
    "session_tz": 0,
    "entries": [],
    "cache": {},
    "interval_ms": 1000,
    "visibility": "visible",
}

_MINUTE = 60
_HOUR = 3600
_DAY = 86400


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(value, default=None):
    if _is_number(value):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _timestamp(value):
    """把各种时间表示转换成 Unix 秒；无法识别时返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    num = _number(value)
    if num is not None:
        return num
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.timestamp()
    if isinstance(value, dt.date):
        naive = dt.datetime.combine(value, dt.time(0, 0))
        return naive.replace(tzinfo=dt.timezone.utc).timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    return None


def _clamp_offset(minutes):
    """会话时区偏移合法范围为 UTC-12:00 到 UTC+14:00。"""
    try:
        value = int(round(float(minutes)))
    except (TypeError, ValueError):
        return 0
    return max(-720, min(840, value))


def _timezone(spec):
    """解析时区描述，返回 ``(tzinfo, 展示名, 分钟偏移)``。

    支持 ``datetime.timezone``、``timedelta``、分钟数、``"+08:00"``、
    ``"UTC+8"`` 以及 IANA 名称（如 ``"Asia/Shanghai"``）。
    """
    if spec is None:
        return dt.timezone.utc, "UTC", 0

    if isinstance(spec, dt.timezone):
        offset = _clamp_offset(spec.utcoffset(None).total_seconds() / 60.0)
        return dt.timezone(dt.timedelta(minutes=offset)), _offset_name(offset), offset

    if isinstance(spec, dt.timedelta):
        offset = _clamp_offset(spec.total_seconds() / 60.0)
        return dt.timezone(dt.timedelta(minutes=offset)), _offset_name(offset), offset

    if isinstance(spec, dt.tzinfo):
        return spec, getattr(spec, "key", None) or spec.tzname(None) or "UTC", _offset_at(spec, 0.0)

    if _is_number(spec):
        offset = _clamp_offset(spec)
        return dt.timezone(dt.timedelta(minutes=offset)), _offset_name(offset), offset

    text = str(spec).strip()
    if not text:
        return dt.timezone.utc, "UTC", 0

    match = _OFFSET_RE.match(text)
    if match:
        sign = -1 if match.group(1) == "-" else 1
        offset = _clamp_offset(sign * (int(match.group(2)) * 60 + int(match.group(3) or 0)))
        return dt.timezone(dt.timedelta(minutes=offset)), _offset_name(offset), offset

    key = text.upper().replace(" ", "_")
    if key in _TZ_FALLBACK:
        offset = _TZ_FALLBACK[key]
        return dt.timezone(dt.timedelta(minutes=offset)), text, offset

    try:
        zone = ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        offset = _clamp_offset(0)
        return dt.timezone(dt.timedelta(minutes=offset)), text, offset
    return zone, text, _offset_at(zone, 0.0)


def _offset_at(tzinfo, ts):
    """给定时间戳，计算该时区当时的偏移（分钟），正确处理夏令时。"""
    moment = dt.datetime.fromtimestamp(ts, dt.timezone.utc).astimezone(tzinfo)
    delta = moment.utcoffset() or dt.timedelta(0)
    return _clamp_offset(delta.total_seconds() / 60.0)


def _offset_name(minutes):
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(int(minutes))
    return "UTC%s%02d:%02d" % (sign, minutes // 60, minutes % 60)


def _local(ts, tzinfo):
    return dt.datetime.fromtimestamp(ts, tzinfo)


def _id_text(value):
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def _state(obj=None, **overrides):
    """把任意入口参数折叠成状态字典，未知输入不会导致异常。"""
    state = dict(_DEFAULT_STATE)
    state["cache"] = {}

    if isinstance(obj, dict):
        state.update(obj)
    elif isinstance(obj, (list, tuple)):
        state["entries"] = list(obj)
    elif obj is not None:
        parsed = _timestamp(obj)
        if parsed is not None:
            state["now"] = parsed
        elif isinstance(obj, str):
            state["id"] = obj
        else:
            state["input"] = repr(obj)

    for key in ("tz", "timezone", "session_timezone"):
        if key in state:
            state["session_tz"] = state[key]

    state.update({k: v for k, v in overrides.items() if v is not None})
    for key in ("tz", "timezone", "session_timezone"):
        if key in overrides and overrides[key] is not None:
            state["session_tz"] = overrides[key]

    now = _timestamp(state.get("now"))
    state["now"] = 0.0 if now is None else now

    interval = _number(state.get("interval_ms"), 1000.0)
    if interval is None or interval <= 0:
        interval = 1000.0
    state["interval_ms"] = interval

    if not isinstance(state.get("cache"), dict):
        state["cache"] = {}
    else:
        # 复制缓存，避免渲染时改写调用方传入的字典影响重复构建。
        state["cache"] = dict(state["cache"])

    raw_entries = state.get("entries")
    if raw_entries is None:
        raw_entries = state.get("messages", state.get("items", []))
    if isinstance(raw_entries, dict):
        entries = []
        for key, value in raw_entries.items():
            if isinstance(value, dict):
                value = dict(value)
                value.setdefault("id", key)
                entries.append(value)
            else:
                entries.append({"id": key, "ts": value})
        raw_entries = entries
    if not isinstance(raw_entries, (list, tuple)):
        raw_entries = []
    state["entries"] = list(raw_entries)
    return state


def _tz_context(state):
    tzinfo, name, _ = _timezone(state.get("session_tz"))
    now = state["now"]
    return {
        "tzinfo": tzinfo,
        "name": name,
        "offset_minutes": _offset_at(tzinfo, now),
        "now": now,
        "now_local": _local(now, tzinfo),
        "today": _local(now, tzinfo).date(),
    }


def _normalize_entry(raw, index=0, state=None):
    """把一条消息归一成 ``{id, ts, ...}``；时间缺失时用全局 now。

    日历字段统一使用会话时区，条目自带的时区只作为来源信息保留，
    不参与相对时间计算，避免切换系统时区后出现固定小时偏差。
    """
    state = state or _DEFAULT_STATE
    ts = None
    entry_id = None
    raw_tz = None

    if isinstance(raw, dict):
        for key in ("id", "key", "entry_key", "message_id", "msg_id"):
            if key in raw and raw[key] is not None:
                entry_id = raw[key]
                break
        for key in ("ts", "timestamp", "at", "created_at", "sent_at", "time", "date"):
            if key in raw and raw[key] is not None:
                ts = _timestamp(raw[key])
                if ts is not None:
                    break
        raw_tz = raw.get("tz", raw.get("session_tz"))
        extra_text = raw.get("text")
    else:
        ts = _timestamp(raw)
        extra_text = None

    if entry_id is None:
        entry_id = str(index)
    if ts is None:
        ts = state.get("now", 0.0)

    tzinfo, tz_name, _ = _timezone(state.get("session_tz"))
    offset = _offset_at(tzinfo, ts)

    return {
        "id": _id_text(entry_id),
        "ts": float(ts),
        "tz": tz_name,
        "tz_offset_minutes": offset,
        "declared_tz": None if raw_tz is None else str(raw_tz),
        "text": extra_text,
        "_tzinfo": tzinfo,
    }


def _entries(state):
    return [_normalize_entry(raw, i, state) for i, raw in enumerate(state.get("entries", []))]


def _day_label(target_date, today):
    delta = (today - target_date).days
    if delta == 0:
        return "今天"
    if delta == 1:
        return "昨天"
    if target_date.year == today.year:
        return "%d月%d日" % (target_date.month, target_date.day)
    return "%d年%d月%d日" % (target_date.year, target_date.month, target_date.day)


def _category(label):
    if label.startswith("刚刚"):
        return "刚刚"
    if label.endswith("分钟前"):
        return "分钟前"
    if label.startswith("今天"):
        return "今天"
    if label.startswith("昨天"):
        return "昨天"
    return "更早"


def _label(ts, now, tzinfo, today):
    """按全局时钟与本地日期生成一条消息的展示文本。"""
    age = now - ts
    if age < 0:
        age = 0
    if age < _MINUTE:
        return "刚刚"
    if age < _HOUR:
        return "%d 分钟前" % int(age // _MINUTE)

    local = _local(ts, tzinfo)
    local_date = local.date()
    delta = (today - local_date).days
    clock = local.strftime("%H:%M")
    if delta == 0:
        return "今天 " + clock
    if delta == 1:
        return "昨天 " + clock
    return _day_label(local_date, today) + " " + clock


def _entry_key(entry, now, tz_name, today, tzinfo=None):
    """文本缓存键：同一键在可见性、滚动、节点复用时都得到同一文本。"""
    tzinfo = tzinfo or entry["_tzinfo"]
    age_bucket = int(max(0.0, now - entry["ts"]) // _MINUTE)
    # 分钟桶覆盖「N 分钟前」；绝对本地时间覆盖「今天/昨天 HH:MM」的分钟变化；
    # 日期覆盖跨日重算；时区名/偏移覆盖会话时区归一。
    local_stamp = _local(entry["ts"], tzinfo).strftime("%Y-%m-%d %H:%M")
    return "|".join(
        (
            entry["id"],
            "%.6f" % entry["ts"],
            tz_name,
            str(entry["tz_offset_minutes"]),
            str(age_bucket),
            today.isoformat(),
            local_stamp,
        )
    )


def _sorted_entries(entries):
    return sorted(entries, key=lambda item: (-item["ts"], item["id"]))


def _groups(entries, state, tzctx):
    """按本地日期聚合分组和分隔线，日期从新到旧。"""
    ordered = _sorted_entries(entries)
    groups = []
    index = {}
    for entry in ordered:
        local = _local(entry["ts"], tzctx["tzinfo"])
        day = local.date().isoformat()
        if day not in index:
            index[day] = {
                "date": day,
                "label": _day_label(local.date(), tzctx["today"]),
                "items": [],
                "count": 0,
            }
            groups.append(index[day])
        group = index[day]
        group["items"].append(entry)
        group["count"] += 1
        entry["day"] = day
        entry["day_label"] = group["label"]
    separators = [{"date": g["date"], "label": g["label"], "count": g["count"]} for g in groups]
    return groups, separators


def _render_items(entries, state, tzctx, use_cache=True):
    """计算所有条目的展示文本，并按条目键读写缓存。"""
    now = state["now"]
    today = tzctx["today"]
    cache = state.get("cache") if isinstance(state.get("cache"), dict) else {}
    rendered = []
    hits = 0
    misses = 0
    for entry in entries:
        key = _entry_key(entry, now, tzctx["name"], today, tzctx["tzinfo"])
        hit = use_cache and isinstance(cache.get(key), str)
        if hit:
            label = cache[key]
            hits += 1
        else:
            label = _label(entry["ts"], now, tzctx["tzinfo"], today)
            cache[key] = label
            misses += 1
        local = _local(entry["ts"], tzctx["tzinfo"])
        rendered.append(
            {
                "id": entry["id"],
                "ts": entry["ts"],
                "local_iso": local.isoformat(),
                "local_date": local.date().isoformat(),
                "local_time": local.strftime("%H:%M"),
                "age_seconds": max(0.0, now - entry["ts"]),
                "label": label,
                "category": _category(label),
                "cache_key": key,
                "cached": hit,
                "day_label": _day_label(local.date(), today),
            }
        )
    state["cache"] = cache
    return rendered, {"hits": hits, "misses": misses, "size": len(cache)}


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _public_entry(entry):
    return {k: v for k, v in entry.items() if not k.startswith("_")}


# ---------------------------------------------------------------------------
# 题目要求的 15 个入口
# ---------------------------------------------------------------------------


def rel_global_clock(*args, **kwargs):
    """返回所有条目共享的全局时钟快照。

    刷新一律读取该快照中的 ``now``，而不是逐条取时间或只刷新可见项。
    """
    state = _state(args[0] if args else None, **kwargs)
    entries = _entries(state)
    return {
        "now": state["now"],
        "epoch_ms": int(round(state["now"] * 1000)),
        "local_iso": _local(state["now"], _tz_context(state)["tzinfo"]).isoformat(),
        "interval_ms": int(round(state["interval_ms"])),
        "source": "global",
        "shared": True,
        "refresh_all": True,
        "refreshed_ids": [entry["id"] for entry in entries],
        "count": len(entries),
    }


def rel_day_boundary(*args, **kwargs):
    """计算会话时区的日期边界，并列出跨日时需要重算的条目。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    now = state["now"]
    today = tzctx["today"]
    midnight = dt.datetime.combine(today + dt.timedelta(days=1), dt.time(0, 0), tzinfo=tzctx["tzinfo"])
    prev_midnight = dt.datetime.combine(today, dt.time(0, 0), tzinfo=tzctx["tzinfo"])
    next_boundary = midnight.timestamp()
    previous_boundary = prev_midnight.timestamp()

    last_now = _timestamp(state.get("last_now"))
    if last_now is None:
        last_now = _timestamp(state.get("last_render_at"))

    crossed = False
    recompute_ids = []
    changed = {}
    if last_now is not None:
        last_local = _local(last_now, tzctx["tzinfo"])
        crossed = last_local.date() != today
        for entry in _entries(state):
            local_date = _local(entry["ts"], tzctx["tzinfo"]).date()
            old_label = _label(entry["ts"], last_now, tzctx["tzinfo"], last_local.date())
            new_label = _label(entry["ts"], now, tzctx["tzinfo"], today)
            if old_label != new_label:
                recompute_ids.append(entry["id"])
                changed[entry["id"]] = {"from": old_label, "to": new_label}

    seconds_until = next_boundary - now
    return {
        "now": now,
        "tz": tzctx["name"],
        "tz_offset_minutes": tzctx["offset_minutes"],
        "local_date": today.isoformat(),
        "next_boundary": next_boundary,
        "previous_boundary": previous_boundary,
        "seconds_until_boundary": seconds_until,
        "boundary_crossed": crossed,
        "recompute_required": bool(recompute_ids),
        "recompute_ids": recompute_ids,
        "changed": changed,
    }


def rel_tz_normalize(*args, **kwargs):
    """把历史消息的日历字段统一按会话时区归一。

    相对年龄只由绝对时间戳计算；这里同时输出本地日期/时间，避免把
    浏览器本地时间与消息时间直接相减造成的固定小时偏差。
    """
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)
    normalized = []
    for entry in entries:
        local = _local(entry["ts"], tzctx["tzinfo"])
        normalized.append(
            {
                "id": entry["id"],
                "ts": entry["ts"],
                "local_iso": local.isoformat(),
                "local_date": local.date().isoformat(),
                "local_time": local.strftime("%H:%M"),
                "age_seconds": max(0.0, state["now"] - entry["ts"]),
                "day_label": _day_label(local.date(), tzctx["today"]),
            }
        )

    naive_offset = _number(state.get("naive_offset_minutes"))
    skew = 0.0
    if naive_offset is not None:
        skew = (naive_offset - tzctx["offset_minutes"]) * _MINUTE

    return {
        "now": state["now"],
        "tz": tzctx["name"],
        "tz_offset_minutes": tzctx["offset_minutes"],
        "now_local_iso": tzctx["now_local"].isoformat(),
        "session_date": tzctx["today"].isoformat(),
        "skew_seconds": skew,
        "normalized": True,
        "entries": normalized,
        "count": len(normalized),
    }


def rel_throttle_compensate(*args, **kwargs):
    """后台节流恢复后的补偿刷新。

    使用真实的全局 now 重新计算每条消息，绝不把 now 回拨到上次渲染时间，
    所以恢复前台时不会所有条目都变成「刚刚」。
    """
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    now = state["now"]
    last_render = _timestamp(state.get("last_render_at"))
    hidden_since = _timestamp(state.get("hidden_since"))
    visibility = str(state.get("visibility", "visible")).lower()
    visible_now = visibility in ("visible", "foreground", "active", "resumed")

    elapsed_ms = 0.0 if last_render is None else max(0.0, (now - last_render) * 1000.0)
    hidden_ms = 0.0
    if hidden_since is not None and visible_now:
        hidden_ms = max(0.0, (now - hidden_since) * 1000.0)

    entries = _entries(state)
    rendered, cache_stats = _render_items(entries, state, tzctx, use_cache=False)
    labels = {item["id"]: item["label"] for item in rendered}
    uniform_just_now = bool(rendered) and all(item["category"] == "刚刚" for item in rendered)

    return {
        "now": now,
        "visibility": visibility,
        "visible": visible_now,
        "last_render_at": last_render,
        "elapsed_ms": elapsed_ms,
        "hidden_ms": hidden_ms,
        "compensated": hidden_ms > 0,
        "throttled": hidden_ms > 0,
        "refresh_all": True,
        "refresh_ids": list(labels),
        "labels": labels,
        "uniform_just_now": uniform_just_now,
        "cache": cache_stats,
    }


def rel_entry_key(*args, **kwargs):
    """为单条消息生成稳定的文本缓存键。

    键包含 id、时间戳、会话时区/偏移、年龄分钟桶和本地日期；列表节点
    复用时只要键不同就不会读到上一条消息缓存的文本。
    """
    state = _state(None, **kwargs)
    raw = kwargs.get("entry")
    if args:
        first = args[0]
        if isinstance(first, dict) and any(k in first for k in ("entries", "now", "session_tz", "tz", "cache")) and "ts" not in first and "id" not in first:
            state = _state(first, **{k: v for k, v in kwargs.items() if k != "entry"})
            raw = kwargs.get("entry")
        else:
            raw = first

    if raw is None:
        entries = state.get("entries") or []
        raw = entries[0] if entries else {"ts": state["now"]}

    entry = _normalize_entry(raw, 0, state)
    now = _number(kwargs.get("now"), state["now"])
    if now is None:
        now = state["now"]
    tzctx = _tz_context(state)
    key = _entry_key(entry, now, tzctx["name"], tzctx["today"], tzctx["tzinfo"])
    return {
        "key": key,
        "id": entry["id"],
        "ts": entry["ts"],
        "tz": tzctx["name"],
        "tz_offset_minutes": tzctx["offset_minutes"],
        "now": now,
        "local_date": tzctx["today"].isoformat(),
    }


def rel_day_group(*args, **kwargs):
    """按本地日期聚合条目与分隔线，同一天只保留一条分隔线。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)
    groups, separators = _groups(entries, state, tzctx)
    rendered, _ = _render_items(entries, state, tzctx, use_cache=True)

    by_id = {item["id"]: item for item in rendered}
    output_groups = []
    for group in groups:
        output_groups.append(
            {
                "date": group["date"],
                "label": group["label"],
                "count": group["count"],
                "items": [by_id[entry["id"]] for entry in group["items"]],
            }
        )

    return {
        "now": state["now"],
        "tz": tzctx["name"],
        "tz_offset_minutes": tzctx["offset_minutes"],
        "groups": output_groups,
        "separators": separators,
        "separator_count": len(separators),
        "deduped": True,
        "count": len(entries),
    }


def load_reltime(*args, **kwargs):
    """加载会话状态：接受内联字典、now、JSON 字符串或 JSON 文件路径。"""
    source = {"kind": "default", "path": None}
    obj = args[0] if args else None

    if isinstance(obj, str):
        text = obj.strip()
        if text and os.path.isfile(text):
            try:
                with open(text, "r", encoding="utf-8") as handle:
                    obj = json.load(handle)
                source = {"kind": "file", "path": text}
            except (OSError, ValueError) as exc:
                return {
                    "kind": "error",
                    "path": text,
                    "error": str(exc),
                    "entries": [],
                    "now": 0.0,
                    "loaded": False,
                }
        elif text.startswith("{") or text.startswith("["):
            try:
                obj = json.loads(text)
                source = {"kind": "inline-json", "path": None}
            except ValueError:
                pass
        elif _timestamp(text) is not None:
            source = {"kind": "timestamp", "path": None}
    elif isinstance(obj, dict):
        source = {"kind": "inline", "path": None}
    elif obj is not None:
        source = {"kind": "timestamp", "path": None}

    state = _state(obj, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)

    loaded = True
    if source["kind"] == "error":
        loaded = False

    result = {
        "now": state["now"],
        "session_tz": state.get("session_tz"),
        "tz": tzctx["name"],
        "tz_offset_minutes": tzctx["offset_minutes"],
        "entries": [_public_entry(entry) for entry in entries],
        "cache": state["cache"],
        "interval_ms": state["interval_ms"],
        "visibility": state.get("visibility"),
        "loaded": loaded,
    }
    result.update({"source": source})
    return result


def build_reltime(*args, **kwargs):
    """构建渲染模型：全局时钟 + 时区归一 + 条目缓存 + 按日分组。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)
    rendered, cache_stats = _render_items(entries, state, tzctx, use_cache=True)
    groups, separators = _groups(entries, state, tzctx)

    by_id = {item["id"]: item for item in rendered}
    output_groups = []
    for group in groups:
        output_groups.append(
            {
                "date": group["date"],
                "label": group["label"],
                "count": group["count"],
                "items": [by_id[entry["id"]] for entry in group["items"]],
            }
        )

    return {
        "now": state["now"],
        "epoch_ms": int(round(state["now"] * 1000)),
        "tz": tzctx["name"],
        "tz_offset_minutes": tzctx["offset_minutes"],
        "session_date": tzctx["today"].isoformat(),
        "items": rendered,
        "labels": {item["id"]: item["label"] for item in rendered},
        "day_groups": output_groups,
        "separators": separators,
        "count": len(rendered),
        "cache": cache_stats,
        "clock_source": "global",
    }


def render_reltime(*args, **kwargs):
    """把构建后的模型渲染成展示行（分隔线 + 消息文本）。"""
    model = build_reltime(*args, **kwargs)
    lines = []
    for group in model["day_groups"]:
        lines.append("[%s]" % group["label"])
        for item in group["items"]:
            lines.append("- %s: %s" % (item["id"], item["label"]))
    text = "\n".join(lines)

    return {
        "now": model["now"],
        "tz": model["tz"],
        "tz_offset_minutes": model["tz_offset_minutes"],
        "separators": model["separators"],
        "items": model["items"],
        "lines": lines,
        "text": text,
        "line_count": len(lines),
        "count": model["count"],
    }


def validate_reltime(*args, **kwargs):
    """校验状态与构建结果的结构一致性。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)
    errors = []
    warnings = []

    seen = set()
    for entry in entries:
        if entry["id"] in seen:
            errors.append({"id": entry["id"], "issue": "duplicate-id"})
        seen.add(entry["id"])
        if not isinstance(entry["ts"], (int, float)):
            errors.append({"id": entry["id"], "issue": "invalid-timestamp"})
        if entry["ts"] < 0:
            warnings.append({"id": entry["id"], "issue": "timestamp-before-epoch"})
        if entry["ts"] > state["now"] + _MINUTE:
            warnings.append({"id": entry["id"], "issue": "timestamp-in-future"})
        offset = entry["tz_offset_minutes"]
        if offset < -720 or offset > 840:
            errors.append({"id": entry["id"], "issue": "invalid-tz-offset"})

    _, separators = _groups(_entries(state), state, tzctx)
    dates = [sep["date"] for sep in separators]
    if len(dates) != len(set(dates)):
        errors.append({"issue": "duplicate-day-separator"})

    return {
        "ok": not errors,
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "checked": len(entries),
        "groups": len(dates),
        "separators": separators,
        "tz": tzctx["name"],
        "now": state["now"],
    }


def metrics_reltime(*args, **kwargs):
    """汇总标签分布、年龄范围与缓存命中情况。"""
    model = build_reltime(*args, **kwargs)
    items = model["items"]
    counts = {"刚刚": 0, "分钟前": 0, "今天": 0, "昨天": 0, "更早": 0}
    for item in items:
        counts[item["category"]] += 1
    ages = [item["age_seconds"] for item in items]
    return {
        "now": model["now"],
        "count": len(items),
        "group_count": len(model["day_groups"]),
        "separator_count": len(model["separators"]),
        "label_counts": counts,
        "age_seconds": {
            "min": min(ages) if ages else 0.0,
            "max": max(ages) if ages else 0.0,
            "avg": (sum(ages) / len(ages)) if ages else 0.0,
        },
        "cache": model["cache"],
        "tz": model["tz"],
        "tz_offset_minutes": model["tz_offset_minutes"],
        "clock_source": model["clock_source"],
    }


def audit_reltime(*args, **kwargs):
    """审计跨日、时区、未来时间与缓存过期等异常。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)
    validation = validate_reltime(state)
    issues = list(validation["errors"])

    for entry in entries:
        if entry["ts"] > state["now"] + _MINUTE:
            issues.append({"id": entry["id"], "issue": "timestamp-in-future"})
        declared = entry["tz_offset_minutes"]
        if declared != tzctx["offset_minutes"]:
            issues.append({"id": entry["id"], "issue": "tz-offset-mismatch"})

    cache = state.get("cache") if isinstance(state.get("cache"), dict) else {}
    current_keys = set()
    for entry in entries:
        current_keys.add(_entry_key(entry, state["now"], tzctx["name"], tzctx["today"], tzctx["tzinfo"]))
    stale_keys = [key for key in cache if key not in current_keys]

    last_render = _timestamp(state.get("last_render_at"))
    stale_clock = last_render is not None and (state["now"] - last_render) > _DAY

    last_now = _timestamp(state.get("last_now"))
    if last_now is not None and _local(last_now, tzctx["tzinfo"]).date() != tzctx["today"]:
        issues.append({"issue": "day-boundary-not-recomputed"})

    return {
        "ok": not [item for item in issues if item.get("issue") not in ("timestamp-in-future", "tz-offset-mismatch")],
        "now": state["now"],
        "tz": tzctx["name"],
        "issues": issues,
        "issue_count": len(issues),
        "stale_cache_keys": stale_keys,
        "stale_cache_count": len(stale_keys),
        "stale_clock": stale_clock,
        "checked": len(entries),
    }


def fallback_reltime(*args, **kwargs):
    """时钟或数据不可用时的降级渲染：始终返回可展示结构。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)
    reason = kwargs.get("reason") or state.get("reason") or "clock-unavailable"
    validation = validate_reltime(state)

    items = []
    for entry in entries:
        try:
            label = _label(entry["ts"], state["now"], tzctx["tzinfo"], tzctx["today"])
        except Exception:  # 降级路径不允许继续抛错
            label = "刚刚"
        items.append({"id": entry["id"], "label": label})

    text = "\n".join("- %s: %s" % (item["id"], item["label"]) for item in items)
    return {
        "mode": "fallback",
        "degraded": True,
        "reason": reason,
        "now": state["now"],
        "tz": tzctx["name"],
        "items": items,
        "text": text,
        "count": len(items),
        "valid_input": validation["ok"],
    }


def determinism_reltime(*args, **kwargs):
    """重复构建并比较规范化 JSON，验证同一输入得到同一结果。"""
    first = build_reltime(*args, **kwargs)
    second = build_reltime(*args, **kwargs)
    first_canon = _canonical(first)
    second_canon = _canonical(second)
    digest = hashlib.sha256(first_canon.encode("utf-8")).hexdigest()
    return {
        "deterministic": first_canon == second_canon,
        "equal": first_canon == second_canon,
        "hash": digest,
        "runs": 2,
        "now": first["now"],
        "count": first["count"],
    }


def replay_reltime(*args, **kwargs):
    """按事件序列重放时钟，输出每一帧的标签，校验刷新只依赖全局时钟。"""
    state = _state(args[0] if args else None, **kwargs)
    tzctx = _tz_context(state)
    entries = _entries(state)

    raw_events = state.get("events") or kwargs.get("events")
    events = []
    if isinstance(raw_events, (list, tuple)):
        for event in raw_events:
            now = _timestamp(event.get("now", event.get("ts")) if isinstance(event, dict) else event)
            if now is not None:
                events.append(now)
    if not events:
        events = [state["now"]]

    frames = []
    for index, now in enumerate(events):
        frame_state = dict(state)
        frame_state["now"] = now
        rendered, _ = _render_items(entries, frame_state, tzctx, use_cache=False)
        frames.append(
            {
                "frame": index,
                "now": now,
                "local_iso": _local(now, tzctx["tzinfo"]).isoformat(),
                "labels": {item["id"]: item["label"] for item in rendered},
                "count": len(rendered),
            }
        )

    return {
        "frames": frames,
        "count": len(frames),
        "entry_count": len(entries),
        "now": state["now"],
        "tz": tzctx["name"],
        "clock_source": "global",
    }
