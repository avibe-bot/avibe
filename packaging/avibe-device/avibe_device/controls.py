"""Connection-local voice commands. Tool names and arguments never come from a model."""
import asyncio
import json
import re

from vibe.i18n import t

STATUS = "self.get_device_status"
VOLUME = "self.audio_speaker.set_volume"
BRIGHTNESS = "self.screen.set_brightness"
DIGITS = "零一二三四五六七八九"
NUMBERS = {str(n): n for n in range(101)}
NUMBERS.update(dict(zip(DIGITS, range(10))))
for tens in range(1, 10):
    for ones in range(10):
        word = (DIGITS[tens] if tens > 1 else "") + "十" + (DIGITS[ones] if ones else "")
        NUMBERS[word] = tens * 10 + ones
NUMBERS["一百"] = 100


def intent(text):
    if len(text) > 120:
        return None
    words = re.sub(r"\s+", "", text).rstrip("。！？.!?，,")
    if words in {"还有多少电", "还剩多少电", "电量多少", "电量有多少", "电量是多少", "还剩多少电量", "电量还剩多少", "还有多少电量", "现在还有多少电"}:
        return "battery", None
    if words in {"查看设备状态", "查询设备状态", "设备状态怎么样"}:
        return "status", None
    if words in {"静音", "静音吧", "把声音关了", "把声音关掉"}:
        return "volume", 0
    theme = re.fullmatch(r"(?:请)?(?:把)?(?:这台设备|这台机器|这台音箱|小歪)(?:切到|切换到|切换成|调成|打开|开启)(深色|浅色|暗色|亮色)模式", words)
    if theme:
        return "theme", "dark" if theme[1] in {"深色", "暗色"} else "light"
    if re.fullmatch(r"(?:请)?(?:把)?屏幕(?:调)?(亮|暗)(?:一?点儿?)", words):
        return "brightness", "+" if "亮" in words else "-"
    for field, noun, up, down in (("volume", "音量|声音", "大|高", "小|低"),
                                  ("brightness", "屏幕亮度|亮度", "亮|高", "暗|低")):
        prefix = rf"(?:请)?(?:把)?(?:{noun})"
        relative = (re.fullmatch(prefix + rf"(?:调)?({up}|{down})(?:一?点儿?)", words)
                    or re.fullmatch(prefix + rf"调({up}|{down})", words)
                    or re.fullmatch(rf"(?:请)?调({up}|{down})(?:{noun})", words))
        if relative:
            return field, "+" if relative[1] in up.split("|") else "-"
        if re.fullmatch(prefix + r"(?:调到|调成|设为)最大", words):
            return field, 100
        absolute = re.fullmatch(prefix + r"(?:调到|调成|设置为|设为|设到)(?:百分之)?([0-9一二三四五六七八九十百零]{1,3})%?", words)
        if absolute and absolute[1] in NUMBERS:
            return field, NUMBERS[absolute[1]]
        if absolute and absolute[1].isdigit():
            return field, int(absolute[1])
    return None


def confirmation(key, **values):
    # The grammar currently accepts only Chinese speech, independent of the Web locale.
    return t(f"device.control.{key}", lang="zh", **values)


class UnsupportedTool(ValueError):
    pass


class DeviceControls:
    def __init__(self, session_id, send):
        self.session_id = session_id
        self.send = send
        self.enabled = False
        self.sequence = 0
        self.deadline = 0.0
        self.pending = None

    def negotiate(self, features):
        version = features.get("avibe_voice_mcp")
        self.enabled = features.get("mcp") is True and type(version) is int and version == 1

    def receive(self, frame):
        payload = frame.get("payload")
        if (self.pending is not None and not self.pending.done() and frame.get("session_id") == self.session_id
                and frame.get("type") == "mcp" and isinstance(payload, dict) and payload.get("jsonrpc") == "2.0"
                and type(payload.get("id")) is int and payload["id"] == self.sequence):
            self.pending.set_result(payload)

    async def _call(self, name, **arguments):
        allowed = {STATUS: set(), VOLUME: {"volume"}, BRIGHTNESS: {"brightness"}}
        if not self.enabled or name not in allowed or arguments.keys() != allowed[name]:
            raise ValueError("unsupported_tool")
        if name != STATUS:
            value, = arguments.values()
            if percentage(value) < (10 if name == BRIGHTNESS else 0):
                raise ValueError("invalid_argument")
        self.sequence += 1
        self.pending = asyncio.get_running_loop().create_future()
        try:
            await self.send({"session_id": self.session_id, "type": "mcp", "payload": {
                "jsonrpc": "2.0", "id": self.sequence, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}}, deadline=self.deadline)
            response = await self.pending
        finally:
            self.pending.cancel()
            self.pending = None
        if "error" in response:
            error = response["error"]
            if isinstance(error, dict) and error.get("message") == "tool_not_available":
                raise UnsupportedTool(name)
            raise ValueError("rpc_error")
        result = response["result"]
        item, = result["content"]
        if result.get("isError") is not False or item["type"] != "text" or not isinstance(item["text"], str):
            raise ValueError("invalid_result")
        if len(item["text"]) > 8192:
            raise ValueError("oversized_result")
        return json.loads(item["text"])

    async def run(self, text):
        command = intent(text)
        if command is None or not self.enabled:
            return None
        self.deadline = asyncio.get_running_loop().time() + 1.2
        try:
            return await asyncio.wait_for(self._execute(*command), 1.2)
        except UnsupportedTool as error:
            return confirmation({STATUS: "unsupportedStatus", BRIGHTNESS: "unsupportedBrightness",
                                 VOLUME: "unsupportedVolume"}[str(error)])
        except asyncio.TimeoutError:
            return confirmation("timeout")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return confirmation("unknown")

    async def _execute(self, field, target):
        if type(target) is int and target > 100:
            return confirmation("maximum")
        if field == "theme":
            return confirmation("theme")
        if field == "brightness" and type(target) is int and target < 10:
            return confirmation("minimum")
        # The speaker tool requires a fresh status even for an absolute volume.
        if field != "brightness" or target in ("+", "-"):
            status = await self._call(STATUS)
            if not isinstance(status, dict):
                raise ValueError("invalid_status")
            if field in {"battery", "status"}:
                level = percentage(status["battery"]["level"])
                if field == "battery":
                    return confirmation("battery", level=level)
                return confirmation("status", level=level, volume=percentage(status["audio_speaker"]["volume"]),
                                    brightness=percentage(status["screen"]["brightness"]))
            current = percentage(status["audio_speaker" if field == "volume" else "screen"][field])
            if target in ("+", "-"):
                minimum = 0 if field == "volume" else 10
                target = min(100, max(minimum, current + (15 if target == "+" else -15)))
        if field == "volume":
            if await self._call(VOLUME, volume=target) is not True:
                return confirmation("volumeFailed")
            return confirmation("volume", target=target) if target else confirmation("mute")
        if await self._call(BRIGHTNESS, brightness=target) is not True:
            return confirmation("brightnessFailed")
        return confirmation("brightness", target=target)


def percentage(value):
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError("invalid_percentage")
    return value
