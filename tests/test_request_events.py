"""request 事件通道单测：补丁 / 原生 / 幂等 / 不吞原生逻辑。"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
KIRAAI = Path("/var/minis/workspace/qq_enhance2_design/kiraai_latest")
if (KIRAAI / "core").is_dir():
    sys.path.insert(0, str(KIRAAI))
sys.path.insert(0, str(ROOT))

import qq_core.request_events as rev  # noqa: E402


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


def test_patch():
    asyncio.run(_run_patch())


async def _run_patch():
    rev.uninstall()

    class FakeClient:
        def __init__(self):
            self.seen = []

        async def handle_message(self, data):
            self.seen.append(data)
            return "orig"

    got = []

    async def handler(data, client):
        got.append((data, client))

    rev.add_handler(handler)
    client = FakeClient()
    status = rev.ensure_hook(client)
    check("无原生接口 → 打补丁", status == "patched", status)
    check("补丁幂等", rev.ensure_hook(client) == "patched")

    await client.handle_message({"post_type": "request", "request_type": "friend"})
    check("request 被我们的 handler 收到", len(got) == 1, str(got))
    check("原方法仍被调用（不吞未来原生逻辑）", len(client.seen) == 1, str(client.seen))

    await client.handle_message({"post_type": "notice", "notice_type": "poke"})
    check("非 request 不触发 handler", len(got) == 1, str(len(got)))
    check("非 request 正常透传", len(client.seen) == 2)

    rev.uninstall()
    check("卸载后还原原方法", not getattr(FakeClient.handle_message, "_qqe2_request_hook", False))
    await client.handle_message({"post_type": "request"})
    check("卸载后不再分发", len(got) == 1)


def test_native():
    asyncio.run(_run_native())


async def _run_native():
    rev.uninstall()

    class NativeClient:
        def __init__(self):
            self.callbacks = []

        async def handle_message(self, data):
            if isinstance(data, dict) and data.get("post_type") == "request":
                for cb in self.callbacks:
                    await cb(data)
                return "native"

        def request_event(self):
            def deco(fn):
                self.callbacks.append(fn)
                return fn
            return deco

    got = []

    async def handler(data, client):
        got.append(data)

    rev.add_handler(handler)
    client = NativeClient()
    check("原生接口 → native", rev.ensure_hook(client) == "native")
    await client.handle_message({"post_type": "request", "request_type": "group"})
    check("原生路径收到事件", len(got) == 1)
    check("原生不重复注册", rev.ensure_hook(client) == "native" and len(client.callbacks) == 1)
    rev.uninstall()


def test_native_uninstall_removes_callback():
    """原生模式下 uninstall 必须精确摘掉 callback（否则热重载越挂越多）。"""
    rev.uninstall()

    class NativeClient:
        def __init__(self):
            self.event_callbacks = {"request": []}

        def request_event(self):
            def deco(fn):
                self.event_callbacks["request"].append(fn)
                return fn
            return deco

        async def handle_message(self, data):
            pass

    async def handler(data, client):
        pass

    rev.add_handler(handler)
    client = NativeClient()
    check("原生注册", rev.ensure_hook(client) == "native")
    check("回调 +1", len(client.event_callbacks["request"]) == 1)
    rev.uninstall()
    check("uninstall 摘掉回调", len(client.event_callbacks["request"]) == 0)

    rev.add_handler(handler)
    check("再次注册仍是 native", rev.ensure_hook(client) == "native")
    check("不会重复挂", len(client.event_callbacks["request"]) == 1,
          len(client.event_callbacks["request"]))
    rev.uninstall()


def test_hot_reload_state_shared():
    """模块被重新导入（热更新）时，handler 状态不能丢/不能重复。"""
    import importlib

    rev.uninstall()

    class Plugin:
        async def handler(self, data, client):
            pass

    old = Plugin()
    rev.add_handler(old.handler)
    check("注册 1 个", rev.handler_count() == 1)

    rev2 = importlib.reload(rev)
    check("重载后状态仍在", rev2.handler_count() == 1, rev2.handler_count())

    # 新实例顶掉旧实例（模拟旧实例没走 terminate 的热更新）
    new = Plugin()
    rev2.add_handler(new.handler)
    check("同类型新实例替换旧实例", rev2.handler_count() == 1, rev2.handler_count())
    check("留下的是新实例", rev2._HANDLERS[0].__self__ is new)

    rev2.uninstall()
    check("卸载后清空", rev2.handler_count() == 0)


def main():
    test_patch()
    test_native()
    test_hot_reload_state_shared()
    test_native_uninstall_removes_callback()
    print("\n=== request_events 全部通过 ===")


if __name__ == "__main__":
    main()
