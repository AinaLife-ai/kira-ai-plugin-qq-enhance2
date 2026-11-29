"""请求通知的落点选择（纯逻辑，可单测）。

规则（用户 2026-11-29 拍板）：

    1. `request_notify_sessions` 非空 → 只发指定会话（最高优先）；
    2. 加群申请 → 申请所在的那个群（bot 是管理员，上下文最自然）；
    3. 优先互动用户 `request_priority_users`（按列表顺序）：
         该用户 7 天内发过言的群 → 最新；
         没有群 → 该用户 7 天内的私聊 → 最新；
    4. 兜底：bot 最近活跃的会话。

`request_owner_sessions` **不参与**通知落点（那是 ask_owner 的目标）。
"""

from __future__ import annotations

from typing import Optional

SESSION_MAX_AGE = 7 * 86400


def _alive(sessions: dict, now: float, max_age: float) -> dict:
    out = {}
    for sid, info in (sessions or {}).items():
        if not sid or sid.endswith(":None") or not isinstance(info, dict):
            continue
        ts = info.get("ts") or 0
        if ts and now - ts <= max_age:
            out[sid] = info
    return out


def _newest(pool: dict) -> str:
    if not pool:
        return ""
    return max(pool, key=lambda sid: pool[sid].get("ts") or 0)


def pick_user_session(
    store: dict,
    adapter_name: str,
    uid: str,
    *,
    now: Optional[float] = None,
    max_age: float = SESSION_MAX_AGE,
) -> str:
    """给某个用户挑通知会话：群优先，其次私聊；都优先"发过言"的。"""
    import time

    uid = str(uid or "")
    if not uid:
        return ""
    now = time.time() if now is None else now
    alive = _alive(store.get((adapter_name, uid)) or {}, now, max_age)

    groups = {s: i for s, i in alive.items() if ":gm:" in s and i.get("spoke")}
    if groups:
        return _newest(groups)
    dms = {s: i for s, i in alive.items() if ":dm:" in s and i.get("spoke")}
    if dms:
        return _newest(dms)
    # 没有"发过言"的记录 → 退到任何活跃会话，仍然群优先
    groups = {s: i for s, i in alive.items() if ":gm:" in s}
    if groups:
        return _newest(groups)
    dms = {s: i for s, i in alive.items() if ":dm:" in s}
    return _newest(dms)


def pick_bot_session(
    bot_active: dict,
    adapter_name: str,
    *,
    now: Optional[float] = None,
    max_age: float = SESSION_MAX_AGE,
) -> str:
    """bot 最近活跃的会话（只取本适配器的）。"""
    import time

    now = time.time() if now is None else now
    best_sid, best_ts = "", 0.0
    for sid, ts in (bot_active or {}).items():
        if not sid or sid.endswith(":None"):
            continue
        if not sid.startswith(adapter_name + ":"):
            continue
        try:
            ts_f = float(ts)
        except (TypeError, ValueError):
            continue
        if ts_f and now - ts_f <= max_age and ts_f > best_ts:
            best_sid, best_ts = sid, ts_f
    return best_sid


def pick_request_sid(
    *,
    adapter_name: str,
    kind: str,
    group_id: str = "",
    fixed_sessions: list[str] | None = None,
    group_allowed: bool = True,
    priority_users: list[str] | None = None,
    recent_store: dict | None = None,
    bot_active: dict | None = None,
    now: Optional[float] = None,
) -> str:
    """按优先级返回通知会话 sid；没有可用会话时返回空串。"""
    # 1. 指定会话（"只能发到这里"）：只认本适配器的条目
    for sid in fixed_sessions or []:
        sid = str(sid or "").strip()
        if sid.startswith(adapter_name + ":") and not sid.endswith(":None"):
            return sid

    # 2. 加群申请：发到申请所在的群（bot 在该群是管理员）
    if kind == "group_join" and group_id and group_allowed:
        return f"{adapter_name}:gm:{group_id}"

    # 3. 优先互动用户（列表顺序即优先级）
    for uid in priority_users or []:
        sid = pick_user_session(
            recent_store or {}, adapter_name, str(uid), now=now
        )
        if sid:
            return sid

    # 4. bot 最近活跃会话
    return pick_bot_session(bot_active or {}, adapter_name, now=now)
