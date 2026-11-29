"""真实 WebSocket 端到端：协议端 WS → KiraAI 客户端 → 补丁 → 通知。

不依赖真实 QQ/NapCat：本地起一个只发 request 事件的 WS 服务，
用 KiraAI 真实的 NapCatWebSocketClient 连接，验证整条链路。
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
KIRAAI = Path("/var/minis/workspace/qq_enhance2_design/kiraai_latest")
if (KIRAAI / "core").is_dir():
    sys.path.insert(0, str(KIRAAI))
sys.path.insert(0, str(ROOT))

_READY = False
try:
    import websockets  # noqa: F401
    from core.adapter.src.qq.napcat_client.client import NapCatWebSocketClient
    from tests.real_adapter import make_real_adapter
    from tests.test_request_integration import (
        FRIEND_QQ,
        SELF_ID,
        SID,
        build_plugin,
    )

    _READY = (KIRAAI / "core").is_dir()
except Exception:  # stub 环境 / 缺依赖
    _READY = False

pytestmark = pytest.mark.skipif(not _READY, reason="需要真实 KiraAI 框架 + websockets")


def test_ws_request_event_end_to_end():
    async def run():
        received = []

        async def handler(ws):
            await ws.send(json.dumps({
                "post_type": "request",
                "request_type": "friend",
                "user_id": int(FRIEND_QQ),
                "comment": "WS 端到端",
                "flag": "ws-e2e-1",
                "time": int(time.time()),
                "self_id": int(SELF_ID),
            }))
            await asyncio.wait_for(ws.wait_closed(), timeout=10)
            received.append(True)

        server = await websockets.serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            adapter, _, _ = make_real_adapter(
                self_id=SELF_ID, adapter_name="napcat",
                nicknames={FRIEND_QQ: "拾雨"},
            )
            inst, published = await build_plugin(adapter, {"request_friend": True})
            inst._bot_active[SID] = time.time()

            client = NapCatWebSocketClient(ws_url=f"ws://127.0.0.1:{port}")
            assert (await client.connect()).get("status") == "ok"
            assert inst._ensure_request_hook("napcat", client) in ("patched", "native")

            task = asyncio.create_task(client.listen_messages())
            for _ in range(60):
                await asyncio.sleep(0.05)
                if published:
                    break

            assert published, "没有收到通知"
            text = "".join(e.repr for e in published[0].message.chain)
            assert "好友申请" in text and FRIEND_QQ in text
            assert "WS 端到端" in text
            assert len(inst.request_center.pending("napcat")) == 1

            await client.close()
            task.cancel()
            try:
                await task
            except Exception:
                pass
            await inst.terminate()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())


def test_ws_poll_and_approve_roundtrip():
    """轮询 get_group_system_msg + 工具审批，全部走真实 WS 请求/响应。"""
    from tools.qq_request import QQRequestTool
    from tests.test_request_integration import GID

    async def run():
        actions = []
        calls = []

        async def handler(ws):
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    action = msg.get("action")
                    echo = msg.get("echo")
                    actions.append((action, msg.get("params") or {}))
                    if action == "get_group_system_msg":
                        payload = [{
                            "group_id": GID, "group_name": "绿岛",
                            "request_id": 4242,
                            "requester_uin": int(FRIEND_QQ),
                            "requester_nick": "拾雨",
                            "target_uin": int(FRIEND_QQ), "target_nick": "拾雨",
                            "target_status": "known",
                            "invitor_uin": 0, "invitor_nick": "",
                            "invitor_status": "unknown",
                            "operator_uin": 0, "operator_nick": "",
                            "operator_status": "unknown",
                            "message": "求进群", "checked": False,
                            "flag": f"slreq:1:4242:{GID}:1:0",
                        }]
                        await ws.send(json.dumps({
                            "status": "ok", "retcode": 0, "data": payload,
                            "echo": echo,
                        }))
                    else:
                        await ws.send(json.dumps({
                            "status": "ok", "retcode": 0, "data": None,
                            "echo": echo,
                        }))
            except Exception:
                pass

        server = await websockets.serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            adapter, _, _ = make_real_adapter(
                self_id=SELF_ID, adapter_name="napcat",
                nicknames={FRIEND_QQ: "拾雨"},
            )
            inst, published = await build_plugin(
                adapter, {"request_group_join": True})
            inst._bot_active[SID] = time.time()

            client = NapCatWebSocketClient(ws_url=f"ws://127.0.0.1:{port}")
            assert (await client.connect()).get("status") == "ok"
            # 手动连接不会走 run()，登录事件由宿主/协议端触发；这里直接置位
            client.login_success_event.set()
            adapter.bot = client
            inst._adapters["napcat"] = (adapter, SELF_ID)
            listen = asyncio.create_task(client.listen_messages())

            await inst._scan_group_requests(silent=False)
            for _ in range(40):
                await asyncio.sleep(0.05)
                if published:
                    break
            assert published, "轮询没有产生通知"
            text = "".join(e.repr for e in published[0].message.chain)
            assert "加群申请" in text and "求进群" in text

            class Ev:
                sid = SID
                messages = []

            tool = QQRequestTool(
                ctx=inst.ctx, adapter=adapter, self_id=SELF_ID,
                center=inst.request_center, host=inst,
            )
            reply = await tool.execute(
                Ev(), action="approve", kind="group_join",
                user_id=FRIEND_QQ, group_id=str(GID),
            )
            assert reply.startswith("✅"), reply
            sent = [a for a in actions if a[0] == "set_group_add_request"]
            assert sent, actions
            params = sent[-1][1]
            assert params.get("flag") == f"slreq:1:4242:{GID}:1:0"
            assert params.get("approve") is True
            assert params.get("sub_type") == "add"

            await client.close()
            listen.cancel()
            try:
                await listen
            except Exception:
                pass
            await inst.terminate()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())
