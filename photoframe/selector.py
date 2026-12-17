"""选图策略：洗牌轮播（Shuffle Bag）与纯随机。纯逻辑，不依赖数据库。"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Iterable, Sequence

SHUFFLE = "shuffle"
RANDOM = "random"


@dataclass(frozen=True)
class SelectionResult:
    photo_id: int | None
    bag: list[int]
    last_shown_id: int | None


def clean_bag(bag: Iterable[int], enabled_ids: Iterable[int]) -> list[int]:
    """去掉不在启用集合中的 id（照片被停用）并保持队列顺序。"""
    enabled = set(enabled_ids)
    seen: set[int] = set()
    cleaned: list[int] = []
    for photo_id in bag:
        if photo_id in enabled and photo_id not in seen:
            seen.add(photo_id)
            cleaned.append(int(photo_id))
    return cleaned


def insert_into_bag(
    bag: Sequence[int], new_ids: Iterable[int], rng: random.Random | None = None
) -> list[int]:
    """把新入库的照片随机插入当前轮队列（已在队列中的跳过）。"""
    rng = rng or random.Random()
    result = list(bag)
    existing = set(result)
    for photo_id in new_ids:
        if photo_id in existing:
            continue
        existing.add(photo_id)
        result.insert(rng.randint(0, len(result)), int(photo_id))
    return result


def pick_next(
    enabled_ids: Iterable[int],
    bag: Sequence[int],
    last_shown_id: int | None = None,
    mode: str = SHUFFLE,
    rng: random.Random | None = None,
) -> SelectionResult:
    """选出下一张照片，返回新的队列与上次展示 id；空库返回 photo_id=None。"""
    rng = rng or random.Random()
    enabled = sorted({int(i) for i in enabled_ids})
    if not enabled:
        return SelectionResult(photo_id=None, bag=[], last_shown_id=last_shown_id)

    if mode == RANDOM:
        candidates = [i for i in enabled if i != last_shown_id] or enabled
        chosen = rng.choice(candidates)
        return SelectionResult(
            photo_id=chosen,
            bag=clean_bag(bag, enabled),
            last_shown_id=chosen,
        )

    if mode != SHUFFLE:
        raise ValueError(f"未知的选图模式: {mode!r}")

    current = clean_bag(bag, enabled)
    if not current:
        current = list(enabled)
        rng.shuffle(current)
        # 新一轮首张不能与上一张相同
        if len(current) > 1 and current[0] == last_shown_id:
            j = rng.randint(1, len(current) - 1)
            current[0], current[j] = current[j], current[0]

    chosen = current.pop(0)
    return SelectionResult(photo_id=chosen, bag=current, last_shown_id=chosen)
