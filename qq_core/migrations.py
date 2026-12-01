"""插件配置的一次性迁移（纯逻辑，可单测）。

背景：KiraAI 的 `_ensure_plugin_config` 会把 schema 默认值写进插件配置文件，
所以"改 schema 默认值"对老用户无效。需要一次性迁移：把旧配置里的值改掉，
并用 data 目录的 `migrations.json` 记录，之后用户手动改回也不会再被覆盖。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

_MARKER_KEY = "poke_action_text_default_true"


def migrate_poke_action_default(
    plugin_cfg: dict,
    data_dir: str | Path,
    save_key: Callable[[str, Any], None],
) -> bool:
    """把 `poke_action_text` 的旧默认值 false 一次性迁移为 true。

    Args:
        plugin_cfg: 插件配置 dict（会被就地修改）。
        data_dir: 插件数据目录（marker 写在这里）。
        save_key: 持久化回调 `(key, value)`；仅在值发生变化时调用。

    Returns:
        True 表示本次发生了迁移（值被改成 true）。
    """
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    marker = data_dir / "migrations.json"

    state: dict = {}
    if marker.exists():
        try:
            loaded = json.loads(marker.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
    if state.get(_MARKER_KEY):
        return False

    changed = False
    if not plugin_cfg.get("poke_action_text"):
        plugin_cfg["poke_action_text"] = True
        changed = True
        save_key("poke_action_text", True)

    state[_MARKER_KEY] = int(time.time())
    tmp = marker.with_suffix(marker.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, marker)
    return changed
