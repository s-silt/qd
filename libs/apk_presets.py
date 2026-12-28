"""Built-in Android check-ins. Resolve controls again on every run."""

import asyncio
import json
import struct
import time
from pathlib import Path

CATALOG = json.loads((Path(__file__).resolve().parents[1] / "templates/apk/signin.json").read_text(encoding="utf-8"))


def _matches(node, step, package):
    if "resource" in step:
        if node.get("resource-id") != f"{package}:id/{step['resource']}":
            return False
        return "text" not in step or node.get("text") == step["text"]
    if "description" in step:
        return node.get("content-desc") == step["description"]
    return node.get("text") == step["text"]


async def run_preset(device, package, preset, expected=None):
    """Run under the driver's lease lock. A tap is never retried."""

    actions = []
    steps = preset["steps"]
    for index in range(len(steps) + 1):
        final = index == len(steps)
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(0.5)
            png = await device._png(package)
            width, height = struct.unpack(">II", png[16:24])
            nodes = []
            await device._inspect(package, width, height, nodes=nodes)
            control = preset.get("control_receipt")
            receipts = [
                node.get("text")
                for node, _ in nodes
                if (node.get("text") in preset["receipts"] or (control and _matches(node, control, package)))
                and node.get("class")
                in ("android.widget.TextView", "android.widget.Button", "android.widget.CheckedTextView")
            ]
            if receipts:
                if not final:
                    raise ValueError("操作前已有签到回执，请核对今日状态，已停止点击")
                if expected is not None and expected not in receipts:
                    raise ValueError("签到回执与保存的文本不一致")
                return actions, expected or receipts[0]
            if final:
                continue
            step = steps[index]
            targets = [
                bounds for node, bounds in nodes if _matches(node, step, package) and node.get("enabled") == "true"
            ]
            if len(targets) > 1:
                raise ValueError(f"找到多个「{step['label']}」控件，已停止点击")
            if targets:
                left, top, right, bottom = targets[0]
                x, y = (left + right) // 2, (top + bottom) // 2
                await device._focus(package)
                await device._shell("input", "tap", str(x), str(y))
                await device._focus(package)
                actions.append(dict(type="tap", nx=x / width, ny=y / height, ts=time.time(), label=step["label"]))
                break
        else:
            if final:
                raise ValueError("未识别到新的签到回执，请核对 App 状态")
            raise ValueError(f"找不到「{steps[index]['label']}」控件，请检查 App 版本和当前页面")
