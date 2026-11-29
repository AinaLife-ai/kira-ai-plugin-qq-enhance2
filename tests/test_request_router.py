"""请求通知落点单测（纯逻辑）。"""

import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
KIRAAI = Path("/var/minis/workspace/qq_enhance2_design/kiraai_latest")
if (KIRAAI / "core").is_dir():
    sys.path.insert(0, str(KIRAAI))
sys.path.insert(0, str(ROOT))

from qq_core.request_router import (  # noqa: E402
    pick_bot_session,
    pick_request_sid,
    pick_user_session,
)


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


NOW = 1_800_000_000


def test_user_session_prefers_group():
    store = {
        ("napcat", "111"): {
            "napcat:gm:500": {"ts": NOW - 10, "spoke": True},
            "napcat:dm:111": {"ts": NOW - 5, "spoke": True},
        },
    }
    sid = pick_user_session(store, "napcat", "111", now=NOW)
    check("同用户：群优先于私聊", sid == "napcat:gm:500", sid)


def test_user_session_falls_back_to_dm():
    store = {
        ("napcat", "111"): {
            "napcat:dm:111": {"ts": NOW - 5, "spoke": True},
            "napcat:gm:500": {"ts": NOW - 10, "spoke": False},
        },
    }
    sid = pick_user_session(store, "napcat", "111", now=NOW)
    check("没发过言的群不算，退到私聊", sid == "napcat:dm:111", sid)


def test_stale_ignored():
    store = {("napcat", "111"): {"napcat:gm:500": {"ts": NOW - 8 * 86400, "spoke": True}}}
    check("7 天外忽略", pick_user_session(store, "napcat", "111", now=NOW) == "")


def test_fixed_session_wins():
    sid = pick_request_sid(
        adapter_name="napcat", kind="friend", group_id="",
        fixed_sessions=["napcat:gm:999"],
        priority_users=["111"],
        recent_store={("napcat", "111"): {"napcat:gm:500": {"ts": NOW, "spoke": True}}},
        bot_active={"napcat:gm:1": NOW},
        now=NOW,
    )
    check("指定会话最高优先", sid == "napcat:gm:999", sid)


def test_group_join_goes_to_group():
    sid = pick_request_sid(
        adapter_name="napcat", kind="group_join", group_id="500",
        group_allowed=True,
        fixed_sessions=[],
        priority_users=["111"],
        recent_store={("napcat", "111"): {"napcat:gm:700": {"ts": NOW, "spoke": True}}},
        bot_active={"napcat:gm:1": NOW},
        now=NOW,
    )
    check("加群申请发到本群", sid == "napcat:gm:500", sid)


def test_group_join_disallowed_falls_back():
    sid = pick_request_sid(
        adapter_name="napcat", kind="group_join", group_id="500",
        group_allowed=False,
        fixed_sessions=[],
        priority_users=["111"],
        recent_store={("napcat", "111"): {"napcat:gm:700": {"ts": NOW, "spoke": True}}},
        bot_active={"napcat:gm:1": NOW},
        now=NOW,
    )
    check("群不允许 → 优先互动用户", sid == "napcat:gm:700", sid)


def test_priority_order():
    store = {
        ("napcat", "111"): {"napcat:gm:1": {"ts": NOW - 100, "spoke": True}},
        ("napcat", "222"): {"napcat:gm:2": {"ts": NOW - 10, "spoke": True}},
    }
    sid = pick_request_sid(
        adapter_name="napcat", kind="friend", group_id="",
        fixed_sessions=[], priority_users=["111", "222"],
        recent_store=store, bot_active={"napcat:gm:3": NOW}, now=NOW,
    )
    check("按列表顺序，不看时间", sid == "napcat:gm:1", sid)


def test_bot_fallback():
    sid = pick_request_sid(
        adapter_name="napcat", kind="friend", group_id="",
        fixed_sessions=[], priority_users=[],
        recent_store={}, bot_active={"napcat:gm:3": NOW, "other:gm:9": NOW}, now=NOW,
    )
    check("默认只按 bot 最近活跃", sid == "napcat:gm:3", sid)
    check("bot 会话只取本适配器", pick_bot_session({"other:gm:9": NOW}, "napcat", now=NOW) == "")


def main():
    test_user_session_prefers_group()
    test_user_session_falls_back_to_dm()
    test_stale_ignored()
    test_fixed_session_wins()
    test_group_join_goes_to_group()
    test_group_join_disallowed_falls_back()
    test_priority_order()
    test_bot_fallback()
    print("\n=== request_router 全部通过 ===")


if __name__ == "__main__":
    main()
