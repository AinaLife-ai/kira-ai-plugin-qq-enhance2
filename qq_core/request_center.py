"""请求中心：把三家 OneBot 的好友申请 / 加群申请 / 群邀请归一化、缓存、去重。

设计要点
--------
1. **纯逻辑**：本模块不做网络请求、不发消息，方便单测；
   协议差异（NapCat / LLOneBot / SnowLuma 1.14 / 2.x 的字段坑）集中在这里。
2. **字段语义**（已用三家源码交叉验证）：
   - `user1` / `target` = 被邀请/申请的主体；`user2` / `invitor` = 邀请人；
     `actionUser` = 处理人。
   - NapCat / LLOneBot 的 `get_group_system_msg`：
     * `join_requests`：NapCat **没有 `requester_uin`**，申请人 QQ 在
       （名字起错的）`invitor_uin` 里；LLOneBot 两者都有。
     * `invited_requests`：`invitor_uin` 在两家都取 user1（= bot 自己，**错的**），
       真正的邀请人在 `actor`（= user2）或事件 `user_id` 里。
   - SnowLuma：统一数组，`requester_uin` 对邀请就是邀请人；flag 是
     `slreq:1:seq:gid:eventType:filtered`，eventType 2/22 = 邀请。
3. **只信 `checked`**：绝不用 `actor` 判断"是否已处理"（群管插件的 P0 bug）。
4. **去重**：`(adapter, kind, flag)` 为键；pending 内永不重复通知，
   已处理的 flag 保留 7 天，防止轮询反复提醒。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.plugin import logger

KIND_FRIEND = "friend"
KIND_GROUP_JOIN = "group_join"
KIND_GROUP_INVITE = "group_invite"

KIND_LABELS = {
    KIND_FRIEND: "好友申请",
    KIND_GROUP_JOIN: "加群申请",
    KIND_GROUP_INVITE: "群邀请",
}

# pending / seen 的默认寿命：7 天
DEFAULT_TTL_SECONDS = 7 * 24 * 3600
# 同一 flag 的"防重复通知"窗口（事件 + 轮询同时到达时靠它兜底）
DEFAULT_DEDUPE_SECONDS = 300
MAX_PENDING = 200
MAX_SEEN = 4000


def _s(value: Any) -> str:
    """转字符串并去空白（None → ""）。"""
    return "" if value is None else str(value).strip()


def _id(value: Any) -> str:
    """QQ/群号：把 0 / "0" / None 统一成空串（SnowLuma 用 0 表示未知）。"""
    text = _s(value)
    return "" if text in ("0", "None", "null") else text


def _truthy(value: Any) -> bool:
    """兼容 bool / 0 / 1 / "true" / "false" 的布尔判断。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return _s(value).lower() in ("1", "true", "yes", "y", "on")


def _int_or_none(value: Any) -> int | None:
    try:
        return int(_s(value))
    except (TypeError, ValueError):
        return None


def parse_snowluma_flag(flag: str) -> int | None:
    """解析 SnowLuma 规范 flag，返回 eventType（1=加群，2/22=邀请）。"""
    parts = _s(flag).split(":")
    if len(parts) != 6 or parts[0] != "slreq" or parts[1] != "1":
        return None
    return _int_or_none(parts[4])


@dataclass
class QQRequest:
    """一条待处理请求（归一化后）。"""

    adapter: str
    kind: str
    flag: str = ""
    user_id: str = ""
    user_name: str = ""
    group_id: str = ""
    group_name: str = ""
    comment: str = ""
    ts: int = 0
    source: str = "event"          # event | poll
    checked: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        """去重键：有 flag 用 flag，否则用主体三元组兜底。"""
        if self.flag:
            return f"{self.adapter}|{self.kind}|{self.flag}"
        return (
            f"{self.adapter}|{self.kind}|{self.user_id}|"
            f"{self.group_id}|{self.ts // 60}"
        )

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "QQRequest":
        known = {f for f in cls.__dataclass_fields__ if f != "key"}
        payload = {k: v for k, v in (data or {}).items() if k in known}
        payload.setdefault("adapter", "")
        payload.setdefault("kind", KIND_FRIEND)
        return cls(**payload)


# ==================== 事件归一化 ====================


def normalize_event(
    data: dict, adapter: str, self_id: str = "", *, now: int | None = None
) -> list[QQRequest]:
    """把 `post_type=request` 事件归一化为 QQRequest 列表（最多 1 条）。"""
    if not isinstance(data, dict) or data.get("post_type") != "request":
        return []
    ts = int(now if now is not None else data.get("time") or time.time())
    request_type = _s(data.get("request_type"))
    flag = _s(data.get("flag"))
    comment = _s(data.get("comment"))

    if request_type == "friend":
        uid = _s(data.get("user_id"))
        if not uid or uid == "0":
            return []
        return [QQRequest(
            adapter=adapter, kind=KIND_FRIEND, flag=flag,
            user_id=uid, comment=comment, ts=ts, source="event",
            extra={"sub_type": _s(data.get("sub_type"))},
        )]

    if request_type == "group":
        gid = _id(data.get("group_id"))
        if not gid:
            return []
        sub_type = _s(data.get("sub_type")) or "add"
        kind = KIND_GROUP_INVITE if sub_type == "invite" else KIND_GROUP_JOIN
        uid = _id(data.get("user_id"))
        # 邀请事件的 user_id 是邀请人（NapCat/LLOneBot 取 user2，SnowLuma 取
        # fromUin）。若协议端给成了自己，视为未知，避免把 bot 显示成邀请人。
        if kind == KIND_GROUP_INVITE and self_id and uid == str(self_id):
            uid = ""
        return [QQRequest(
            adapter=adapter, kind=kind, flag=flag, user_id=uid,
            group_id=gid, comment=comment, ts=ts, source="event",
            extra={
                "sub_type": sub_type,
                "invited_id": _s(data.get("invited_id")),
            },
        )]

    return []


def _from_snowluma_item(item: dict, adapter: str, self_id: str, ts: int) -> QQRequest | None:
    """SnowLuma 统一数组里的一条（1.14 与 2.x 字段一致）。"""
    requester = _id(item.get("requester_uin"))
    invitor = _id(item.get("invitor_uin"))
    gid = _id(item.get("group_id"))
    flag = _s(item.get("flag")) or _s(item.get("request_id"))
    if not gid:
        return None

    event_type = parse_snowluma_flag(flag)
    is_invite = event_type in (2, 22)
    if event_type is None:
        # 无法解码 flag 时用语义判断：邀请的"申请人"就是邀请人本人
        is_invite = bool(invitor) and requester == invitor

    uid = requester
    name = _s(item.get("requester_nick"))
    if is_invite:
        if not uid:
            uid = invitor
        if self_id and uid == str(self_id):
            uid = ""
            name = ""
    return QQRequest(
        adapter=adapter,
        kind=KIND_GROUP_INVITE if is_invite else KIND_GROUP_JOIN,
        flag=flag,
        user_id=uid,
        user_name=name,
        group_id=gid,
        group_name=_s(item.get("group_name")),
        comment=_s(item.get("message")),
        ts=ts,
        source="poll",
        checked=_truthy(item.get("checked")),
    )


def _from_napcat_like(
    item: dict, adapter: str, self_id: str, ts: int, *, kind: str
) -> QQRequest | None:
    """NapCat / LLOneBot 的 `{join_requests, invited_requests}` 一条。"""
    gid = _id(item.get("group_id"))
    flag = _s(item.get("flag")) or _s(item.get("request_id"))
    if not gid or gid == "0":
        return None

    if kind == KIND_GROUP_JOIN:
        # NapCat 没有 requester_uin，申请人 QQ 在 invitor_uin（user1，名字起错）；
        # LLOneBot 两者都有，优先 requester_uin。
        uid = _id(item.get("requester_uin")) or _id(item.get("invitor_uin"))
        name = _s(item.get("requester_nick")) or _s(item.get("invitor_nick"))
    else:
        # 邀请：invitor_uin 在 NapCat/LLOneBot 取的是 user1（= 自己，错的）；
        # 真正的邀请人是 actor（user2）。事件路径不经过这里。
        uid = _id(item.get("invitor_uin"))
        name = _s(item.get("invitor_nick"))
        if self_id and uid == str(self_id):
            uid = ""
            name = ""
        if not uid:
            actor = _id(item.get("actor"))
            if actor and not (self_id and actor == str(self_id)):
                uid = actor
                name = ""

    return QQRequest(
        adapter=adapter,
        kind=kind,
        flag=flag,
        user_id=uid,
        user_name=name,
        group_id=gid,
        group_name=_s(item.get("group_name")),
        comment=_s(item.get("message")),
        ts=ts,
        source="poll",
        checked=_truthy(item.get("checked")),
    )


def normalize_system_msg(
    payload: Any, adapter: str, self_id: str = "", *, now: int | None = None
) -> list[QQRequest]:
    """归一化 `get_group_system_msg` 的两种返回形状。

    - NapCat / LLOneBot：`{invited_requests: [...], join_requests: [...]}`
    - SnowLuma：`[{...}, ...]`（add + invite 混排）

    `send_action` 的完整响应（含 `{status, retcode, data}`）也接受。
    """
    ts = int(now if now is not None else time.time())
    data = payload
    if isinstance(data, dict) and "data" in data:
        data = data.get("data")

    out: list[QQRequest] = []
    if isinstance(data, dict):
        for item in data.get("join_requests") or []:
            if isinstance(item, dict):
                req = _from_napcat_like(item, adapter, self_id, ts, kind=KIND_GROUP_JOIN)
                if req:
                    out.append(req)
        invited = data.get("invited_requests") or data.get("InvitedRequest") or []
        for item in invited:
            if isinstance(item, dict):
                req = _from_napcat_like(item, adapter, self_id, ts, kind=KIND_GROUP_INVITE)
                if req:
                    out.append(req)
        return out

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                req = _from_snowluma_item(item, adapter, self_id, ts)
                if req:
                    out.append(req)
    return out


# ==================== 缓存 / 去重 / 持久化 ====================


class RequestCenter:
    """待处理请求的内存缓存 + 去重 + 轻量持久化。"""

    def __init__(
        self,
        data_dir: str | os.PathLike,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        dedupe_seconds: int = DEFAULT_DEDUPE_SECONDS,
        max_pending: int = MAX_PENDING,
    ) -> None:
        self._path = Path(data_dir) / "requests.json"
        self._ttl = max(3600, int(ttl_seconds))
        self._dedupe = max(30, int(dedupe_seconds))
        self._max_pending = max(20, int(max_pending))
        self._pending: dict[str, QQRequest] = {}
        self._seen: dict[str, float] = {}
        self._lock = asyncio.Lock()

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        """载入磁盘缓存；坏文件只告警，不影响启动。"""
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"[QQ增强2] 请求缓存读取失败（已忽略）: {e}")
            return
        now = time.time()
        for item in raw.get("pending") or []:
            try:
                req = QQRequest.from_dict(item)
            except Exception:
                continue
            if now - req.ts <= self._ttl:
                self._pending[req.key] = req
        for key, ts in (raw.get("seen") or {}).items():
            try:
                ts_f = float(ts)
            except (TypeError, ValueError):
                continue
            if now - ts_f <= self._ttl:
                self._seen[str(key)] = ts_f
        logger.info(
            f"[QQ增强2] 请求缓存已载入: {len(self._pending)} 条待处理 / "
            f"{len(self._seen)} 条去重记录"
        )

    async def stop(self) -> None:
        await self.save()

    async def save(self) -> None:
        """原子写盘（tmp + os.replace），失败只告警。"""
        async with self._lock:
            self._prune_locked()
            payload = {
                "pending": [r.to_dict() for r in self._pending.values()],
                "seen": self._seen,
            }
            tmp = self._path.with_name(
                f"{self._path.name}.tmp.{os.getpid()}"
            )
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.replace(tmp, self._path)
            except Exception as e:
                logger.warning(f"[QQ增强2] 请求缓存写入失败: {e}")
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass

    def _prune_locked(self) -> None:
        now = time.time()
        if len(self._seen) > MAX_SEEN:
            keep = sorted(self._seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
            self._seen = dict(keep)
        cutoff = now - self._ttl
        self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

    # ---------- 写入 ----------

    def ingest(self, requests: Iterable[QQRequest]) -> list[QQRequest]:
        """写入新请求，返回"首次见到"的条目（需要通知的）。

        已 pending 的 key 永不重复；处理过的 flag 在 TTL 内也不会再提醒。
        """
        now = time.time()
        fresh: list[QQRequest] = []
        for req in requests:
            if not req.adapter or not req.kind:
                continue
            key = req.key
            if key in self._pending:
                # 已有更新（例如轮询补全了昵称/群名），就地合并但不重复通知
                old = self._pending[key]
                if not old.user_name and req.user_name:
                    old.user_name = req.user_name
                if not old.group_name and req.group_name:
                    old.group_name = req.group_name
                if not old.comment and req.comment:
                    old.comment = req.comment
                continue
            seen_at = self._seen.get(key)
            if seen_at is not None and now - seen_at < self._ttl:
                continue
            self._pending[key] = req
            self._seen[key] = now
            fresh.append(req)

        if len(self._pending) > self._max_pending:
            # 丢弃最旧的，避免长期运行无限增长
            ordered = sorted(self._pending.values(), key=lambda r: r.ts)
            for req in ordered[: len(self._pending) - self._max_pending]:
                self._pending.pop(req.key, None)
        return fresh

    def remove(self, req: QQRequest | str) -> None:
        key = req if isinstance(req, str) else req.key
        self._pending.pop(key, None)

    def sync_poll(self, adapter: str, items: Iterable[QQRequest]) -> list[QQRequest]:
        """轮询结果入库：已处理（checked）的移出待处理，新条目返回。"""
        fresh: list[QQRequest] = []
        for item in items:
            if item.checked:
                self.remove(item.key)
                continue
            fresh.extend(self.ingest([item]))
        return fresh

    # ---------- 查询 ----------

    def pending(
        self, adapter: str | None = None, kinds: set[str] | None = None
    ) -> list[QQRequest]:
        items = list(self._pending.values())
        if adapter:
            items = [r for r in items if r.adapter == adapter]
        if kinds:
            items = [r for r in items if r.kind in kinds]
        return sorted(items, key=lambda r: r.ts, reverse=True)

    def summary(self, adapter: str) -> dict[str, int]:
        counts = {KIND_FRIEND: 0, KIND_GROUP_JOIN: 0, KIND_GROUP_INVITE: 0}
        for req in self._pending.values():
            if req.adapter == adapter and req.kind in counts:
                counts[req.kind] += 1
        return counts

    def find(
        self,
        adapter: str,
        kind: str,
        *,
        user_id: str = "",
        group_id: str = "",
        flag: str = "",
    ) -> QQRequest | None:
        """按 flag 精确找，或按 kind + user_id (+ group_id) 找最新一条。"""
        if flag:
            return self._pending.get(f"{adapter}|{kind}|{flag}")
        candidates = [
            r for r in self._pending.values()
            if r.adapter == adapter and r.kind == kind
            and (not user_id or r.user_id == str(user_id))
            and (not group_id or r.group_id == str(group_id))
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda r: r.ts)

    def get(self, key: str) -> QQRequest | None:
        return self._pending.get(key)
