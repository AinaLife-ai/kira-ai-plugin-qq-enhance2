"""请求中心单测：三家字段归一化 / 去重 / 持久化 / 轮询合并。

覆盖的坑（均已对源码验证）：
- NapCat `join_requests` 没有 `requester_uin`，申请人在 `invitor_uin`；
- NapCat/LLOneBot `invited_requests.invitor_uin` 是 bot 自己（user1），
  真正邀请人在 `actor`（user2）；
- SnowLuma 统一数组，add/invite 靠 flag eventType 或
  requester==invitor 判定；
- 只认 checked，不用 actor 判断"已处理"。
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
KIRAAI = Path("/var/minis/workspace/qq_enhance2_design/kiraai_latest")
if (KIRAAI / "core").is_dir():
    sys.path.insert(0, str(KIRAAI))
sys.path.insert(0, str(ROOT))

from qq_core.request_center import (  # noqa: E402
    KIND_FRIEND,
    KIND_GROUP_INVITE,
    KIND_GROUP_JOIN,
    QQRequest,
    RequestCenter,
    normalize_event,
    normalize_system_msg,
    parse_snowluma_flag,
)

SELF = "999"


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


def test_event_friend_and_group():
    friend = normalize_event({
        "post_type": "request", "request_type": "friend",
        "user_id": 2386319623, "comment": "你好", "flag": "ft-1",
    }, "napcat", SELF)[0]
    check("好友事件 kind", friend.kind == KIND_FRIEND)
    check("好友事件 QQ", friend.user_id == "2386319623")
    check("好友事件 flag", friend.flag == "ft-1")

    add = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "add",
        "group_id": 500, "user_id": 2386319623, "comment": "求进群", "flag": "g-1",
    }, "napcat", SELF)[0]
    check("加群事件 kind", add.kind == KIND_GROUP_JOIN)
    check("加群事件群号", add.group_id == "500")

    invite = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 600, "user_id": 12345, "comment": "", "flag": "g-2",
    }, "snowluma", SELF)[0]
    check("邀请事件 kind", invite.kind == KIND_GROUP_INVITE)
    check("邀请事件邀请人", invite.user_id == "12345")

    # 邀请事件给成自己 → 视为未知，不把 bot 当邀请人
    bad = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 600, "user_id": 999, "flag": "g-3",
    }, "napcat", SELF)[0]
    check("邀请人=自己时置空", bad.user_id == "")


def test_napcat_system_msg():
    payload = {"status": "ok", "data": {
        "invited_requests": [{
            "request_id": 111, "invitor_uin": 999, "invitor_nick": "bot",
            "group_id": 600, "group_name": "H", "message": "",
            "checked": False, "actor": 12345,
        }],
        "join_requests": [{
            "request_id": 222, "invitor_uin": 2386319623,
            "invitor_nick": "拾雨", "group_id": 500, "group_name": "G",
            "message": "hi", "checked": False, "actor": 0,
            "requester_nick": "拾雨",
        }],
    }}
    reqs = normalize_system_msg(payload, "napcat", SELF)
    by_kind = {r.kind: r for r in reqs}
    inv = by_kind[KIND_GROUP_INVITE]
    check("NapCat 邀请用 actor 兜底", inv.user_id == "12345", inv.user_id)
    check("NapCat 邀请 flag=request_id", inv.flag == "111")
    join = by_kind[KIND_GROUP_JOIN]
    check("NapCat 申请人取 invitor_uin", join.user_id == "2386319623", join.user_id)
    check("NapCat 申请人昵称", join.user_name == "拾雨", join.user_name)


def test_llonebot_system_msg():
    payload = {"status": "ok", "data": {
        "join_requests": [{
            "request_id": 1, "requester_uin": 2386319623,
            "requester_nick": "拾雨", "message": "hi", "group_id": 500,
            "group_name": "G", "checked": False, "actor": 999,
        }],
        "invited_requests": [{
            "request_id": 2, "invitor_uin": 999, "invitor_nick": "bot",
            "group_id": 600, "group_name": "H", "checked": False, "actor": 12345,
        }],
    }}
    reqs = normalize_system_msg(payload, "llonebot", SELF)
    by_kind = {r.kind: r for r in reqs}
    check("LLO 申请人", by_kind[KIND_GROUP_JOIN].user_id == "2386319623")
    check("LLO 邀请人", by_kind[KIND_GROUP_INVITE].user_id == "12345")


def test_snowluma_system_msg():
    payload = {"status": "ok", "data": [
        {
            "group_id": 500, "group_name": "G", "request_id": 3,
            "requester_uin": 2386319623, "requester_nick": "拾雨",
            "invitor_uin": 0, "invitor_nick": "", "message": "hi",
            "checked": False, "flag": "slreq:1:3:500:1:0",
        },
        {
            "group_id": 600, "group_name": "H", "request_id": 4,
            "requester_uin": 12345, "requester_nick": "邀请人",
            "invitor_uin": 12345, "invitor_nick": "邀请人", "message": "",
            "checked": False, "flag": "slreq:1:4:600:2:0",
        },
    ]}
    reqs = normalize_system_msg(payload, "snowluma", SELF)
    by_kind = {r.kind: r for r in reqs}
    check("SL add → join", by_kind[KIND_GROUP_JOIN].user_id == "2386319623")
    check("SL invite → invite", by_kind[KIND_GROUP_INVITE].user_id == "12345")
    check("SL flag 解析", parse_snowluma_flag("slreq:1:4:600:2:0") == 2)


def test_snowluma_242_system_msg():
    """SnowLuma 2.4.2：多出 target/invitor/operator *_status 字段；邀请人未知时不丢弃。"""
    payload = {"status": "ok", "data": [
        {
            "group_id": 500, "group_name": "G", "request_id": 31,
            "requester_uin": 2386319623, "requester_nick": "拾雨",
            "target_uin": 2386319623, "target_nick": "拾雨",
            "target_status": "known",
            "invitor_uin": 0, "invitor_nick": "", "invitor_status": "unknown",
            "operator_uin": 0, "operator_nick": "", "operator_status": "unknown",
            "message": "hi", "checked": False, "flag": "slreq:1:31:500:1:0",
        },
        {
            "group_id": 600, "group_name": "H", "request_id": 32,
            "requester_uin": 0, "requester_nick": "",
            "target_uin": 999, "target_nick": "bot", "target_status": "known",
            "invitor_uin": 0, "invitor_nick": "", "invitor_status": "unknown",
            "operator_uin": 12345, "operator_nick": "管理", "operator_status": "known",
            "message": "来玩", "checked": False, "flag": "slreq:1:32:600:2:0",
        },
    ]}
    reqs = normalize_system_msg(payload, "snowluma", SELF)
    by_kind = {r.kind: r for r in reqs}
    check("2.4.2 add 正常", by_kind[KIND_GROUP_JOIN].user_id == "2386319623")
    inv = by_kind[KIND_GROUP_INVITE]
    check("2.4.2 邀请人未知也保留", inv is not None and inv.group_id == "600", reqs)
    check("2.4.2 邀请人未知 → 空 QQ", inv.user_id == "", inv.user_id)
    check("2.4.2 验证消息保留", inv.comment == "来玩")


def test_checked_filter_and_dedupe():
    payload = [
        {
            "group_id": 500, "group_name": "G", "request_id": 3,
            "requester_uin": 2386319623, "requester_nick": "拾雨",
            "invitor_uin": 0, "invitor_nick": "", "message": "hi",
            "checked": True, "flag": "slreq:1:3:500:1:0",
        },
        {
            "group_id": 600, "group_name": "H", "request_id": 4,
            "requester_uin": 12345, "requester_nick": "邀请人",
            "invitor_uin": 12345, "invitor_nick": "邀请人", "message": "",
            "checked": False, "flag": "slreq:1:4:600:2:0",
        },
    ]
    reqs = normalize_system_msg(payload, "snowluma", SELF)

    async def run():
        center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"))
        await center.start()
        fresh = center.sync_poll("snowluma", reqs)
        check("checked 不入待处理", all(r.checked is False for r in fresh) and len(fresh) == 1)
        again = center.sync_poll("snowluma", reqs)
        check("同一 flag 不重复通知", again == [], str(again))

        # 已处理 → 从待处理移除
        handled = [QQRequest.from_dict({**reqs[1].to_dict(), "checked": True})]
        center.sync_poll("snowluma", handled)
        check("checked 移出待处理", center.summary("snowluma")[KIND_GROUP_INVITE] == 0)

        # 持久化往返
        await center.save()
        center2 = RequestCenter(center._path.parent)
        await center2.start()
        check("持久化往返", center2.summary("snowluma")[KIND_GROUP_INVITE] == 0)

    asyncio.run(run())


def test_dedupe_ttl():
    async def run():
        center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"), dedupe_seconds=30)
        await center.start()
        req = QQRequest(adapter="napcat", kind=KIND_FRIEND, flag="f1",
                        user_id="1", ts=1)
        check("首次入库", len(center.ingest([req])) == 1)
        check("重复入库不通知", center.ingest([req]) == [])
        center.remove(req)
        check("移除后同 flag 仍不重复（seen 生效）",
              center.ingest([req]) == [])

    asyncio.run(run())


def main():
    test_event_friend_and_group()
    test_napcat_system_msg()
    test_llonebot_system_msg()
    test_snowluma_system_msg()
    test_snowluma_242_system_msg()
    test_checked_filter_and_dedupe()
    test_dedupe_ttl()
    print("\n=== request_center 全部通过 ===")


if __name__ == "__main__":
    main()
