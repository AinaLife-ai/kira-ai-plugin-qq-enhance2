"""资料卡点赞增量轮询状态机（纯内存、三家协议端兼容、原生推送自动停用）。

设计目标：
1. 解决 SnowLuma（1.14.x / 2.x）无法收到 QQ 资料卡点赞实时推送的问题：
   通过增量轮询 `get_profile_like({"start": 0, "count": 20})` 准确感知
   「谁赞了」「赞了几次」，下游复用完全一致的会话路由与合并唤醒管线。
2. 三家协议端严格区分：
   - SnowLuma / NapCat：`get_profile_like` 返回 `data.voteInfo.userInfos`
     （谁赞了 bot）；**绝不**读取 `favoriteInfo`（bot 赞了谁）。
   - LLOneBot / LLBot：`get_profile_like` 只返回 `data.users`（即 `favoriteInfo`，
     是 bot 赞了谁！），检测到无 `voteInfo` 但有 `users` 时自动切换到
     `get_profile_like_me` 并锁定该适配器，绝不误报。
3. 零冗余：
   - 任何适配器一旦收到原生实时 `notify/profile_like` 推送（NapCat / LLOneBot
     或未来修复推送的 SnowLuma），立即标记 `has_native_push=True` 并彻底停用
     该适配器的轮询，不留低频兜底，不发多余请求。
   - 首次推送与在途/刚完成的轮询双向短窗去重，防止首笔点赞被算两次。
4. 防风控与稳健性：
   - 首轮轮询仅建立静默基线，历史旧赞绝不误唤醒。
   - 正常轮询带 ±10% 随机抖动，多号同 IP 自然错峰。
   - 连续失败按 2× → 4× 退避，默认上限 60 秒；恢复后立即重置回基础间隔。
   - 纯内存、每适配器最多保留 512 条最近点赞者记录，零落盘 IO。
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .fmt import safe_int

# 有效 QQ 校验（与 event_normalizer / main 保持一致）
_INVALID_QQ = frozenset({"", "0", "none", "null"})

# 内存与调度常量
MAX_TRACKED_PER_ADAPTER = 512
MIN_POLL_SECONDS = 5
BACKOFF_CAP_SECONDS = 60
JITTER_RATIO = 0.10
NEW_USER_CLOCK_SKEW_SECONDS = 30
POLL_TO_PUSH_DEDUP_SECONDS = 10.0

# 响应解析状态
PARSE_OK = "ok"
PARSE_SWITCH_LIKE_ME = "switch_to_like_me"
PARSE_UNSUPPORTED = "unsupported"
PARSE_ERROR = "error"

_UNSUPPORTED_RETCODES = frozenset({404, 1404, 10002})
_UNSUPPORTED_HINTS = (
    "not found",
    "unknown action",
    "unsupported",
    "not implemented",
    "unimplemented",
    "no such action",
    "未实现",
    "不支持",
    "不存在",
)


def _valid_qq(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in _INVALID_QQ else text


def _norm_ts(value: Any) -> int:
    ts = max(0, safe_int(value, 0))
    if ts > 10**12:
        ts //= 1000
    return ts


@dataclass(frozen=True)
class LikeUser:
    """单条点赞者记录。"""

    uin: str
    nick: str = ""
    count: int = 0
    latest_time: int = 0


@dataclass(frozen=True)
class LikeDelta:
    """增量检测出的新增点赞。"""

    uin: str
    nick: str
    times: int
    latest_time: int


@dataclass(frozen=True)
class ParseResult:
    """协议端点赞响应解析结果。"""

    status: str
    users: list[LikeUser] = field(default_factory=list)
    reason: str = ""


def _is_unsupported_error(resp: dict) -> bool:
    retcode = safe_int(resp.get("retcode"), 0)
    if retcode in _UNSUPPORTED_RETCODES:
        return True
    msg = " ".join(
        str(resp.get(k) or "")
        for k in ("message", "wording", "msg", "error")
    ).lower()
    return any(hint in msg for hint in _UNSUPPORTED_HINTS)


def _parse_user_list(raw_list: list) -> list[LikeUser]:
    """解析 userInfos / users 数组，过滤无效条目并按 uin 去重。"""
    by_uin: dict[str, LikeUser] = {}
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        uin = _valid_qq(item.get("uin") if item.get("uin") not in (None, "") else item.get("user_id"))
        if not uin:
            continue
        nick = str(item.get("nick") or item.get("nickname") or "").strip()
        if nick.lower() == "none":
            nick = ""
        count = max(0, safe_int(item.get("count"), 0))
        latest_raw = (
            item.get("latestTime")
            if "latestTime" in item
            else item.get("latest_time")
        )
        latest_time = _norm_ts(latest_raw)
        candidate = LikeUser(uin=uin, nick=nick, count=count, latest_time=latest_time)
        prev = by_uin.get(uin)
        if prev is None or (candidate.latest_time, candidate.count) >= (prev.latest_time, prev.count):
            by_uin[uin] = candidate
    return list(by_uin.values())


def extract_profile_like_users(
    resp: Any,
    *,
    action_name: str = "get_profile_like",
) -> ParseResult:
    """解析 OneBot 点赞列表接口响应，严格区分三家协议端格式。

    - `get_profile_like`：
      * SnowLuma / NapCat → `data.voteInfo.userInfos`（谁赞了 bot）→ `PARSE_OK`
      * LLOneBot → `data.users` 且无 `voteInfo`（bot 赞了谁！）→ `PARSE_SWITCH_LIKE_ME`
    - `get_profile_like_me`：
      * LLOneBot → `data.users`（谁赞了 bot）→ `PARSE_OK`
      * 兼容少数变体返回 `data.voteInfo.userInfos` → `PARSE_OK`
    """
    if not isinstance(resp, dict):
        return ParseResult(PARSE_ERROR, reason="non-dict response")

    status = str(resp.get("status") or "").strip().lower()
    retcode = resp.get("retcode")
    if status == "failed" or (retcode is not None and safe_int(retcode, 0) != 0):
        if _is_unsupported_error(resp):
            return ParseResult(
                PARSE_UNSUPPORTED,
                reason=str(resp.get("message") or resp.get("wording") or f"retcode={retcode}"),
            )
        return ParseResult(
            PARSE_ERROR,
            reason=str(resp.get("message") or resp.get("wording") or f"status={status} retcode={retcode}"),
        )

    data = resp.get("data") if "data" in resp else resp
    if not isinstance(data, dict):
        return ParseResult(PARSE_ERROR, reason="missing data dict")

    vote_info = data.get("voteInfo")
    if not isinstance(vote_info, dict):
        vote_info = data.get("vote_info")

    if isinstance(vote_info, dict):
        raw_users = vote_info.get("userInfos")
        if not isinstance(raw_users, list):
            raw_users = vote_info.get("user_infos")
        if isinstance(raw_users, list):
            return ParseResult(PARSE_OK, users=_parse_user_list(raw_users))
        return ParseResult(PARSE_OK, users=[])

    # 没有 voteInfo：区分 LLOneBot 的 get_profile_like vs get_profile_like_me
    raw_users = data.get("users")
    if isinstance(raw_users, list):
        if action_name == "get_profile_like":
            # LLOneBot 的 get_profile_like 返回的是 favoriteInfo（bot 赞了谁），绝不误报！
            return ParseResult(
                PARSE_SWITCH_LIKE_ME,
                reason="get_profile_like returned users without voteInfo (LLOneBot)",
            )
        return ParseResult(PARSE_OK, users=_parse_user_list(raw_users))

    return ParseResult(PARSE_ERROR, reason="unrecognized profile_like payload")


def compute_next_delay(
    base_seconds: float,
    fail_count: int = 0,
    *,
    jitter_ratio: float = JITTER_RATIO,
    rng: Callable[[], float] = random.random,
) -> float:
    """计算下一次轮询等待秒数：2×→4× 退避（默认上限 60s）+ ±10% 随机抖动。"""
    base = max(float(MIN_POLL_SECONDS), float(base_seconds))
    if fail_count > 0:
        cap = max(float(BACKOFF_CAP_SECONDS), base * 2.0)
        delay = min(cap, base * (2 ** min(int(fail_count), 4)))
    else:
        delay = base
    if jitter_ratio > 0:
        factor = (1.0 - jitter_ratio) + (2.0 * jitter_ratio * rng())
        delay *= factor
    return max(1.0, delay)


@dataclass
class _AdapterState:
    action: str = "get_profile_like"
    has_native_push: bool = False
    unsupported: bool = False
    initialized: bool = False
    baseline_started_at: float = 0.0
    seen: dict[str, tuple[int, int]] = field(default_factory=dict)  # uin -> (count, latest_time)
    fail_count: int = 0
    last_fail_was_disconnect: bool = False
    next_due: float = 0.0
    bot_id: int | None = None
    # 轮询刚上报过的短窗额度：uin -> [(times, wall_ts), ...]
    poll_credits: dict[str, list[tuple[int, float]]] = field(default_factory=dict)


class ProfileLikePoller:
    """多适配器资料卡点赞增量轮询状态机。"""

    def __init__(
        self,
        *,
        max_tracked_per_adapter: int = MAX_TRACKED_PER_ADAPTER,
        jitter_ratio: float = JITTER_RATIO,
        rng: Callable[[], float] = random.random,
    ):
        self._max_tracked = max(32, int(max_tracked_per_adapter))
        self._jitter_ratio = float(jitter_ratio)
        self._rng = rng
        self._states: dict[str, _AdapterState] = {}

    def _state(self, adapter_name: str) -> _AdapterState:
        st = self._states.get(adapter_name)
        if st is None:
            st = _AdapterState()
            self._states[adapter_name] = st
        return st

    def clear(self) -> None:
        self._states.clear()

    def prune_adapters(self, active_names) -> list[str]:
        """清理已在框架中停用/移除的适配器状态，防止对已停用适配器持续轮询或残留内存。"""
        live = set(active_names)
        removed = [name for name in list(self._states.keys()) if name not in live]
        for name in removed:
            self._states.pop(name, None)
        return removed

    def note_adapter_activity(self, adapter_name: str) -> bool:
        """收到某适配器的任意 QQ 消息/事件时做 O(1) 热恢复判定。

        仅在两种情况下请求立即唤醒轮询协程：
        1. 晚绑定新适配器首次出现（尚未建基线）；
        2. 该适配器上次失败是 WS 断线（`last_fail_was_disconnect=True`），
           现在收到消息证明链路已恢复，清除断线标记并立刻重测（避免空等退避窗口）。
        普通接口错误不会触发本路径，绝不会破坏指数退避或造成忙循环。
        """
        if not adapter_name:
            return False
        st = self._states.get(adapter_name)
        if st is None:
            return True
        if st.has_native_push or st.unsupported:
            return False
        if st.last_fail_was_disconnect:
            st.last_fail_was_disconnect = False
            st.next_due = 0.0
            return True
        return False

    def sync_bot_instance(self, adapter_name: str, bot: Any) -> bool:
        """检测适配器 bot 实例是否被重建（如 WebUI 重建/切换协议端）。

        同一 bot 实例重连时 `id(bot)` 不变；仅在对象替换时重置协议探测与推送标记，
        并重新静默建立基线，避免换协议端后卡死在旧状态或误报历史赞。

        Returns:
            True 表示检测到重建并已重置状态；False 表示无变化。
        """
        if bot is None:
            return False
        bid = id(bot)
        st = self._state(adapter_name)
        if st.bot_id is None:
            st.bot_id = bid
            return False
        if st.bot_id != bid:
            self._states[adapter_name] = _AdapterState(bot_id=bid)
            return True
        return False

    def action_for(self, adapter_name: str) -> str:
        return self._state(adapter_name).action

    def is_polling_active(self, adapter_name: str) -> bool:
        st = self._states.get(adapter_name)
        if st is None:
            return True
        return not st.has_native_push and not st.unsupported

    def should_poll(self, adapter_name: str, *, now_mono: float | None = None) -> bool:
        st = self._state(adapter_name)
        if st.has_native_push or st.unsupported:
            return False
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        return now_m >= st.next_due

    def switch_to_like_me(self, adapter_name: str) -> bool:
        """从 get_profile_like 切换到 get_profile_like_me（LLOneBot 专用）。"""
        st = self._state(adapter_name)
        if st.action == "get_profile_like_me":
            return False
        st.action = "get_profile_like_me"
        return True

    def mark_unsupported(self, adapter_name: str) -> None:
        st = self._state(adapter_name)
        st.unsupported = True
        st.fail_count = 0

    def record_success(
        self,
        adapter_name: str,
        base_interval: float,
        *,
        now_mono: float | None = None,
    ) -> float:
        """轮询成功：重置失败计数并安排下一次带抖动的时间。"""
        st = self._state(adapter_name)
        st.fail_count = 0
        st.last_fail_was_disconnect = False
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        delay = compute_next_delay(
            base_interval, 0, jitter_ratio=self._jitter_ratio, rng=self._rng
        )
        st.next_due = now_m + delay
        return delay

    def record_failure(
        self,
        adapter_name: str,
        base_interval: float,
        *,
        is_disconnect: bool = False,
        now_mono: float | None = None,
    ) -> float:
        """轮询失败：递增退避计数并计算下一次等待秒数。"""
        st = self._state(adapter_name)
        st.fail_count += 1
        st.last_fail_was_disconnect = bool(is_disconnect)
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        delay = compute_next_delay(
            base_interval,
            st.fail_count,
            jitter_ratio=self._jitter_ratio,
            rng=self._rng,
        )
        st.next_due = now_m + delay
        return delay

    def next_sleep_seconds(
        self,
        active_adapters: list[str],
        base_interval: float,
        *,
        now_mono: float | None = None,
    ) -> float:
        """计算主循环下一次休眠时间（取所有需要轮询的适配器中最早到期者）。"""
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        earliest: float | None = None
        for name in active_adapters:
            st = self._state(name)
            if st.has_native_push or st.unsupported:
                continue
            remain = max(0.0, st.next_due - now_m)
            if earliest is None or remain < earliest:
                earliest = remain
        if earliest is None:
            # 当前没有需要轮询的适配器（全部走原生推送或暂未挂载）：低频巡检新适配器即可
            return max(30.0, float(base_interval))
        return max(1.0, earliest)

    def record_push(
        self,
        adapter_name: str,
        uin: str,
        times: int = 1,
        *,
        now: float | None = None,
    ) -> int:
        """收到原生实时 `notify/profile_like` 推送时调用。

        1. 立即标记该适配器具备原生实时推送，彻底停用该适配器的轮询（零冗余）；
        2. 若轮询在过去几秒内刚抢先上报过同一用户的赞，扣减已上报次数避免重复唤醒。

        Returns:
            扣重后实际应唤醒的次数（0 表示本次推送已被轮询完全覆盖，应跳过）。
        """
        st = self._state(adapter_name)
        st.has_native_push = True
        st.fail_count = 0

        uid = _valid_qq(uin)
        n = max(1, safe_int(times, 1))
        if not uid:
            return n

        now_ts = time.time() if now is None else float(now)
        credits = st.poll_credits.get(uid)
        if not credits:
            return n

        # 清理过期额度并按 FIFO 扣减
        fresh: list[tuple[int, float]] = []
        remaining = n
        for c_times, c_ts in credits:
            if now_ts - c_ts > POLL_TO_PUSH_DEDUP_SECONDS:
                continue
            if remaining > 0:
                if c_times <= remaining:
                    remaining -= c_times
                else:
                    fresh.append((c_times - remaining, c_ts))
                    remaining = 0
            else:
                fresh.append((c_times, c_ts))

        if fresh:
            st.poll_credits[uid] = fresh
        else:
            st.poll_credits.pop(uid, None)
        return remaining

    def process_poll(
        self,
        adapter_name: str,
        users: list[LikeUser],
        *,
        self_id: str = "",
        now: float | None = None,
    ) -> list[LikeDelta]:
        """比对本次轮询列表与内存基线，返回新增点赞增量列表。

        - 若该适配器已确认有原生推送（含在途轮询期间刚收到首次推送）→ 返回空列表。
        - 首次成功轮询仅静默建基线 → 返回空列表。
        """
        st = self._state(adapter_name)
        if st.has_native_push or st.unsupported:
            return []

        now_ts = time.time() if now is None else float(now)
        self_qq = _valid_qq(self_id)

        # 过滤自己并按 uin 去重
        filtered: dict[str, LikeUser] = {}
        for u in users:
            uid = _valid_qq(u.uin)
            if not uid or (self_qq and uid == self_qq):
                continue
            prev_u = filtered.get(uid)
            if prev_u is None or (u.latest_time, u.count) >= (prev_u.latest_time, prev_u.count):
                filtered[uid] = LikeUser(
                    uin=uid,
                    nick=u.nick,
                    count=max(0, safe_int(u.count, 0)),
                    latest_time=max(0, safe_int(u.latest_time, 0)),
                )

        # 首轮：仅建基线，绝不误唤醒历史赞
        if not st.initialized:
            st.initialized = True
            st.baseline_started_at = now_ts
            for uid, u in filtered.items():
                st.seen[uid] = (u.count, u.latest_time)
            self._prune_seen(st)
            return []

        deltas: list[LikeDelta] = []
        for uid, u in filtered.items():
            prev = st.seen.get(uid)
            if prev is not None:
                prev_count, prev_lt = prev
                if u.latest_time < prev_lt:
                    # 乱序/过期快照，不回退基线
                    continue
                if u.count > prev_count:
                    delta = u.count - prev_count
                    st.seen[uid] = (u.count, max(u.latest_time, prev_lt))
                    deltas.append(LikeDelta(uid, u.nick, delta, u.latest_time))
                elif u.latest_time > prev_lt:
                    # 跨天计数重置（如昨天 10 次 → 今天 1 次或同数但 latestTime 前进）
                    delta = max(1, u.count)
                    st.seen[uid] = (u.count, u.latest_time)
                    deltas.append(LikeDelta(uid, u.nick, delta, u.latest_time))
                # else: 相同或 count 未增长且 latestTime 未前进 → 忽略，不回退 prev_count
            else:
                # 首次出现在 Top 20：仅当 latestTime 晚于基线建立时间（允许少量时钟偏差）才算新赞
                st.seen[uid] = (u.count, u.latest_time)
                if u.latest_time >= st.baseline_started_at - NEW_USER_CLOCK_SKEW_SECONDS:
                    delta = max(1, u.count)
                    deltas.append(LikeDelta(uid, u.nick, delta, u.latest_time))

        self._prune_seen(st)
        if st.poll_credits:
            self._prune_poll_credits(st, now_ts)

        # 记录短窗轮询额度（用于轮询抢先一步、原生推送紧随其后的首笔去重）
        if deltas:
            deltas.sort(key=lambda d: (d.latest_time, d.uin))
            for d in deltas:
                st.poll_credits.setdefault(d.uin, []).append((d.times, now_ts))

        return deltas

    def _prune_seen(self, st: _AdapterState) -> None:
        if len(st.seen) <= self._max_tracked:
            return
        # 淘汰 latest_time 最旧的条目
        ordered = sorted(st.seen.items(), key=lambda kv: (kv[1][1], kv[1][0]))
        drop_n = len(st.seen) - self._max_tracked
        for uid, _ in ordered[:drop_n]:
            st.seen.pop(uid, None)

    @staticmethod
    def _prune_poll_credits(st: _AdapterState, now_ts: float) -> None:
        for uid in list(st.poll_credits.keys()):
            kept = [
                (cnt, ts)
                for cnt, ts in st.poll_credits[uid]
                if now_ts - ts <= POLL_TO_PUSH_DEDUP_SECONDS
            ]
            if kept:
                st.poll_credits[uid] = kept
            else:
                st.poll_credits.pop(uid, None)
