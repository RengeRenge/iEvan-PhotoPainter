"""静音时段与下次刷新时刻计算（FR-5）。"""

from __future__ import annotations

from datetime import datetime, time, timedelta


def parse_hhmm(value: str) -> time:
    """解析 HH:MM 格式时间。"""
    try:
        hour_text, minute_text = value.strip().split(":")
        hour, minute = int(hour_text), int(minute_text)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
        return time(hour=hour, minute=minute)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"时间格式应为 HH:MM（00:00–23:59），收到 {value!r}") from exc


def is_quiet(now: datetime, quiet_start: str, quiet_end: str) -> bool:
    """判断 now 是否在静音时段内（[start, end)；支持跨午夜；start == end 视为无静音）。"""
    start = parse_hhmm(quiet_start)
    end = parse_hhmm(quiet_end)
    if start == end:
        return False
    current = now.time().replace(second=0, microsecond=0)
    if start < end:
        return start <= current < end
    return current >= start or current < end


def next_refresh_at(
    now: datetime,
    interval_hours: int = 4,
    quiet_start: str = "23:00",
    quiet_end: str = "07:00",
) -> datetime:
    """按刷新间隔网格（每日 0 点起每 interval_hours 小时）计算下一个非静音触发时刻。"""
    if interval_hours < 1 or interval_hours > 24:
        raise ValueError(f"刷新间隔必须在 1–24 小时之间，当前为 {interval_hours!r}")
    # 校验静音时间格式
    parse_hhmm(quiet_start)
    parse_hhmm(quiet_end)

    trigger_hours = list(range(0, 24, interval_hours))
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(370):
        for hour in trigger_hours:
            candidate = day + timedelta(hours=hour)
            if candidate > now and not is_quiet(candidate, quiet_start, quiet_end):
                return candidate
        day += timedelta(days=1)
    raise RuntimeError("无法计算下次刷新时间，请检查刷新间隔与静音时段设置")


def previous_refresh_at(
    now: datetime,
    interval_hours: int = 4,
    quiet_start: str = "23:00",
    quiet_end: str = "07:00",
) -> datetime:
    """按刷新间隔网格计算 now 之前（含）最近一个非静音触发时刻，用于判断是否到期。"""
    if interval_hours < 1 or interval_hours > 24:
        raise ValueError(f"刷新间隔必须在 1–24 小时之间，当前为 {interval_hours!r}")
    parse_hhmm(quiet_start)
    parse_hhmm(quiet_end)

    trigger_hours = list(range(0, 24, interval_hours))
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(370):
        for hour in reversed(trigger_hours):
            candidate = day + timedelta(hours=hour)
            if candidate <= now and not is_quiet(candidate, quiet_start, quiet_end):
                return candidate
        day -= timedelta(days=1)
    raise RuntimeError("无法计算上次刷新时间，请检查刷新间隔与静音时段设置")
