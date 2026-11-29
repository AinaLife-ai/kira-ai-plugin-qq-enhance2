"""请求中心配置项：默认值 + 行为（通知落点 / 开关 / 轮询间隔）。"""

import asyncio
import json
import sys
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
    RequestCenter,
)
from qq_core.request_router import pick_request_sid  # noqa: E402
from tools.qq_request import QQRequestTool  # noqa: E402

SCHEMA = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


class Host:
    def __init__(self, enabled):
        self.enabled = enabled
        self.auto_handle = True
        self.ask_owner_enabled = True
        self.auto_handle = True

    def kind_enabled(self, kind):
        return self.enabled.get(kind, False)

    def caller_is_owner(self, event):
        return False

    def remember_receipt(self, req, event):
        pass

    async def protocol_name(self, name):
        return "napcat"

    def pick_owner_sids(self, targets, name):
        return []


class Adapter:
    name = "napcat"

    class bot:
        @staticmethod
        async def send_action(action, params=None, timeout=10.0):
            return {"status": "ok", "data": {}}


class Ev:
    sid = "napcat:gm:1"
    messages = []


def test_defaults():
    expected = {
        "tools_request": False,
        "request_friend": False,
        "request_group_join": False,
        "request_group_invite": False,
        "delete_friend": False,
        "leave_group": False,
        "request_auto_handle": True,
        "request_ask_owner": True,
        "request_notify_sessions": [],
        "request_priority_users": [],
        "request_owner_sessions": [],
        "request_poll_seconds": 120,
    }
    for key, default in expected.items():
        check(f"schema 默认值 {key}", SCHEMA.get(key, {}).get("default") == default,
              SCHEMA.get(key))


def test_notify_sessions_behavior():
    """request_notify_sessions 非空 → 只发指定会话。"""
    sid = pick_request_sid(
        adapter_name="napcat", kind=KIND_FRIEND,
        fixed_sessions=["napcat:gm:777"],
        priority_users=["111"],
        recent_store={("napcat", "111"): {"napcat:gm:500": {"ts": 1, "spoke": True}}},
        bot_active={"napcat:gm:1": 1},
        now=1,
    )
    check("request_notify_sessions 生效", sid == "napcat:gm:777", sid)


def test_priority_users_behavior():
    """request_priority_users 为空 → 只按 bot 最近活跃。"""
    sid = pick_request_sid(
        adapter_name="napcat", kind=KIND_FRIEND,
        fixed_sessions=[], priority_users=[],
        recent_store={("napcat", "111"): {"napcat:gm:500": {"ts": 1, "spoke": True}}},
        bot_active={"napcat:gm:2": 2},
        now=1,
    )
    check("request_priority_users 为空时回落 bot", sid == "napcat:gm:2", sid)


def test_kind_switches_gate_tool():
    async def run():
        center = RequestCenter("/tmp/qqe2_cfg_test")
        center._pending.clear()
        center._seen.clear()
        host = Host({KIND_FRIEND: False, KIND_GROUP_JOIN: False, KIND_GROUP_INVITE: False})
        tool = QQRequestTool(ctx=None, adapter=Adapter(), self_id="9",
                             center=center, host=host)
        r = await tool.execute(Ev(), action="list", kind="all")
        check("request_friend/group_join/invite 全关 → list 空",
              "没有待处理" in r, r)
        r = await tool.execute(Ev(), action="approve", kind=KIND_GROUP_JOIN, user_id="1")
        check("request_group_join 关 → 拒绝处理", "未开启" in r, r)
        r = await tool.execute(Ev(), action="approve", kind=KIND_GROUP_INVITE, user_id="1")
        check("request_group_invite 关 → 拒绝处理", "未开启" in r, r)
    asyncio.run(run())


def test_ask_owner_switch():
    async def run():
        center = RequestCenter("/tmp/qqe2_cfg_test")
        host = Host({KIND_FRIEND: True})
        host.ask_owner_enabled = False
        tool = QQRequestTool(ctx=None, adapter=Adapter(), self_id="9",
                             center=center, host=host)
        r = await tool.execute(Ev(), action="ask_owner", question="q")
        check("request_ask_owner 关 → 明确报错", "未开启" in r, r)
    asyncio.run(run())


def test_poll_seconds_default():
    """request_poll_seconds 默认 120；0 表示关闭（代码里的启动条件）。"""
    check("request_poll_seconds 默认 120",
          SCHEMA["request_poll_seconds"]["default"] == 120)
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    check("0 关闭轮询（启动条件）",
          "self.request_poll_seconds > 0" in src, "main.py 缺少 >0 判断")


def main():
    test_defaults()
    test_notify_sessions_behavior()
    test_priority_users_behavior()
    test_kind_switches_gate_tool()
    test_ask_owner_switch()
    test_poll_seconds_default()
    print("\n=== request_config 全部通过 ===")


if __name__ == "__main__":
    main()
