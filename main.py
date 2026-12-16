"""大肥鱼桌宠桥: Coopanion 的模型请求 -> AstrBot 的私聊管线 -> 桌宠气泡 / 动作。

流程：
  Coopanion 的「大肥鱼」供应商 (OpenAI Chat Completions, SSE)
    -> 本插件 127.0.0.1:6198 的 /v1/chat/completions
    -> 从请求里的 external_event_frame 工具回执解析出主人打的字 / 说的话，
       以及摸头、戳、拎起、甩出去、换样子、节日等桌宠事件；
       内部提示（[设置变化]、[启动引导]…）从随后的 user 消息里取
    -> 合成一条 AstrBot 私聊事件，投进 AstrBot 自己的事件队列
    -> AstrBot 用完整管线（大肥鱼人格 + memory_companion + 工具）作答
    -> 本插件截住回复（不发 QQ）；把回复正文包成 pet_say 气泡，
       AstrBot 这一轮里调用过的桌宠工具（pet_act / pet_move_to / pet_quiet /
       pet_ask / pet_set）也依次作为工具调用还给 Coopanion 执行
    -> 桌宠冒泡 / 做动作。
    -> 先把 Coopanion 的 system 提示里的「## 桌宠」词表注入 AstrBot 的系统提示，
       让大肥鱼会用【开心】<眨眼> 这类表情动作标记；桌宠工具按轮动态加进工具集。

安全：只监听 127.0.0.1，请求必须带 Bearer 令牌（令牌默认保存在 AstrBot 的插件数据目录里，
可用 token_file 改路径）。默认日志不记录聊天原文与工具参数，需要排查时可打开 log_content。
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import re
import secrets
import time
import uuid

from aiohttp import ClientSession, ClientTimeout, web

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.message_components import Image, Plain, Record
from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

NAME = "astrbot_plugin_coopanion_bridge"
PLUGIN_VERSION = "0.10.1"
TOKEN_FILE_NAME = "coopanion-bridge-token.txt"


# ---------------------------------------------------------------------------
# 纯函数：解析 OpenAI chat messages 与桌宠事件帧
# ---------------------------------------------------------------------------

def content_text(content) -> str:
    """OpenAI message.content 可能是字符串或 [{type:'text',text:...}]。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(part.get("text") or ""))
                elif isinstance(part.get("text"), str):
                    parts.append(part["text"])
        return "\n".join(p for p in parts if p)
    return str(content)


def find_call_name(messages, call_id):
    """在 assistant.tool_calls 里找 tool_call_id 对应的函数名。"""
    if not call_id:
        return None
    for msg in reversed(messages or []):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id") == call_id:
                fn = tc.get("function") or {}
                return fn.get("name")
    return None


def action_names(actions) -> list:
    """日志用：容错取出动作名（actions 里混进非字典条目也不会炸）。"""
    names = []
    for item in actions or []:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item.get("name")))
    return names


def resolve_token_path(configured, data_dir: str) -> str:
    """令牌文件路径：配置了 token_file 就用它，否则用插件数据目录下的默认文件。"""
    text = str(configured or "").strip()
    if text:
        return os.path.expanduser(text)
    return os.path.join(str(data_dir), TOKEN_FILE_NAME)


# 一条事件块的开头：可选的 "[HH:MM] " / "[12-15 周二 17:47] " 时间戳 + "[typed]"
_TS = r"\[[^\]\n]{1,40}\]"
_EVENT_START_RE = re.compile(r"(?m)^(?=" + _TS + r"\s*\[)")
_EVENT_HEAD_RE = re.compile(r"^" + _TS + r"\s*\[([^\]\n]+)\]\s*", re.S)
_CHAT_TAGS = {"typed", "voice"}


def extract_events(frame: str) -> list:
    """把 external_event_frame 的正文切成 [(tag, body), ...]。

    事件正文一条可能跨多行（长的打字消息带换行、换样子带说明），
    所以先按行首的「时间戳 + [标签]」切成事件块，再去掉时间戳。
    """
    text = frame or ""
    text = re.sub(r"^\[\d+ new events?\]\n?", "", text)
    events = []
    for block in _EVENT_START_RE.split(text):
        m = _EVENT_HEAD_RE.match(block)
        if not m:
            continue
        tag = m.group(1).strip().lower()
        body = block[m.end():].strip()
        if body:
            events.append((tag, body))
    return events


def _chat_body(body: str) -> str:
    """去掉模型可见的 "主人:" / "主人：" 前缀（发送者的称呼）。"""
    return re.sub(r"^[^:：\n]{1,40}[:：]\s?", "", body, count=1).strip()


def command_prefixes_from_config(cfg) -> list:
    """从 AstrBot 配置里取有效的唤醒前缀（cmd_config.json 的 wake_prefix）。

    空串、纯空白、非字符串一律不算，免得把普通聊天当成指令。
    """
    try:
        raw = cfg.get("wake_prefix") if cfg is not None else None
    except Exception:
        return []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for prefix in raw or []:
        if isinstance(prefix, str) and prefix.strip():
            out.append(prefix)
    return out


def extract_pet_command(events, wake_prefixes):
    """桌宠里打的话是不是一条 AstrBot 指令（如 "/help"）。

    只在「这一帧恰好一条 typed/voice 事件、正文以一个唤醒前缀开头、前缀后面还有内容」
    时返回原文（保留前缀，交给 AstrBot 管线自己去剥）；否则返回 None，走普通聊天。
    """
    if not wake_prefixes or len(events) != 1:
        return None
    tag, body = events[0]
    if tag not in _CHAT_TAGS:
        return None
    text = _chat_body(body).strip()
    if not text:
        return None
    for prefix in wake_prefixes:
        if not isinstance(prefix, str) or not prefix:
            continue
        if text.startswith(prefix) and text[len(prefix):].strip():
            return text
    return None


def build_pet_prompt(events) -> str:
    """把一帧桌宠事件转成给 AstrBot 大肥鱼看的一条私聊文本。

    - 只有 typed / voice：原样当成主人说的话（与 QQ 私聊一致）。
    - 摸头、戳、拎起、甩出去、换样子、节日、说话键……：写成“桌宠里刚发生了什么”
      的说明，让大肥鱼按自己的人格自然回应。
    """
    chats = []
    others = []
    for tag, body in events:
        if tag in _CHAT_TAGS:
            text = _chat_body(body)
            if text:
                chats.append(text)
        else:
            # 图片标记去掉，避免模型以为能看到图片
            clean = re.sub(r"\n?\[[^\]\n]*图片[^\]\n]*\]", "", body).strip()
            if clean:
                others.append(clean)
    if not others:
        return "\n".join(chats)
    lines = []
    if chats:
        lines.append("主人说：")
        lines.extend(chats)
    lines.append("（桌宠里刚发生了这些事，不是主人打的字：")
    for item in others:
        lines.append("- " + item)
    lines.append("请以大肥鱼平时的口吻自然回应，这段话会显示在桌宠气泡里。）")
    return "\n".join(lines)


_NOTICE_LINE_RE = re.compile(r"^\s*\[[^\]\n]{1,20}\]")


def build_notice_prompt(text: str) -> str:
    """Coopanion 用 user 消息塞进来的内部提示（[设置变化]、[启动引导]…）。

    只有 [system] 摘要行的就返回空；有提示的包一层说明交给大肥鱼回应。
    """
    lines = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("[system]"):
            continue
        lines.append(raw.rstrip())
    if not lines:
        return ""
    if not any(_NOTICE_LINE_RE.match(line) for line in lines):
        return ""
    return (
        "（桌宠里出现了一条给大肥鱼看的提示，不是主人打的字：\n"
        + "\n".join(lines)
        + "\n请以大肥鱼平时的口吻自然回应，这段话会显示在桌宠气泡里。）"
    )


def chain_text(chain) -> str:
    """MessageChain -> 纯文本：取 Plain 文本；若 TTS 把文字换成了 Record（语音），
    则取 Record.text（AstrBot 转语音时会把原文留在 Record.text 里）。
    其它组件（图片、表情等）忽略。"""
    if chain is None:
        return ""
    comps = getattr(chain, "chain", None) or []
    record_parts: list[str] = []
    plain_parts: list[str] = []
    for comp in comps:
        name = type(comp).__name__
        t = getattr(comp, "text", None)
        if not isinstance(t, str):
            continue
        if name == "Record":
            if t.strip():
                record_parts.append(t)
        elif name == "Plain":
            plain_parts.append(t)
    if record_parts:
        return " ".join(record_parts)
    if plain_parts:
        return " ".join(plain_parts)
    try:
        return chain.get_plain_text() or ""
    except Exception:
        return ""


_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def sniff_image_mime(data: bytes) -> str:
    """按文件头认图片类型（png / jpeg / gif / webp）；不是这四种返回空串。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return ""
    head = bytes(data[:16])
    for magic, mime in _IMAGE_MAGIC:
        if head.startswith(magic):
            return mime
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


async def chain_images(chain) -> list[dict]:
    """从 AstrBot 要发出去的消息链里取出图片组件，读成字节。

    生图 / 画图插件（如 private_companion 的 Image）会把生成的图片放进回复的
    MessageChain（Image 组件，可能是本地路径、file:// 或 base64://），链里通常
    还有说明文字（Plain）。这里只收图片；读不到、不是图片或太大的跳过并记日志，
    不影响文字回复。返回 [{bytes, mime, name}, …]。
    """
    if chain is None:
        return []
    comps = getattr(chain, "chain", None) or []
    out: list[dict] = []
    for comp in comps:
        name = type(comp).__name__
        if name != "Image" and not name.endswith("Image"):
            continue
        if len(out) >= MAX_ATTACHMENTS_PER_MESSAGE:
            break
        path = ""
        try:
            raw_path = getattr(comp, "path", None)
            if isinstance(raw_path, str) and raw_path and os.path.isfile(raw_path):
                path = raw_path
            else:
                got = comp.convert_to_file_path()
                if asyncio.iscoroutine(got):
                    got = await got
                if isinstance(got, str) and got:
                    path = got
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] cannot resolve outgoing image: {exc!r}")
            continue
        if not path or not os.path.isfile(path):
            logger.warning("[coopanion-bridge] outgoing image has no readable file")
            continue
        try:
            with open(path, "rb") as fh:
                data = fh.read(MAX_ATTACHMENT_BYTES + 1)
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] cannot read outgoing image: {exc!r}")
            continue
        if not data:
            continue
        if len(data) > MAX_ATTACHMENT_BYTES:
            logger.warning(f"[coopanion-bridge] outgoing image too large (>{MAX_ATTACHMENT_BYTES} bytes), skipped")
            continue
        mime = sniff_image_mime(data)
        if not mime:
            logger.warning("[coopanion-bridge] outgoing image is not png/jpeg/webp/gif, skipped")
            continue
        out.append({"bytes": bytes(data), "mime": mime, "name": os.path.basename(path) or "image"})
    return out


def _strip_file_uri(ref: str) -> str:
    """把 file:///D:/x.jpg 这种 URI 换成本地路径；不是 file:// 的原样返回。"""
    p = ref.strip()
    if p.lower().startswith("file://"):
        p = p[7:]
        if p.startswith("/") and len(p) > 2 and p[2] == ":":
            p = p[1:]
    return p


def read_send_tool_image(item: dict) -> dict | None:
    """从 send_message_to_user 的一个 image 条目里读出图片字节。

    生图插件（比如 private_companion）画完图后，模型会调用 AstrBot 内置的
    send_message_to_user 把图片直接发到 QQ。桌宠回合里我们把这个工具换成
    代理：不发 QQ，把图片收进 bridge_images 交给桌宠气泡显示。
    条目形如 {"type": "image", "path": "…jpg"}，也可能给 url（file://、
    base64://、data:image/…;base64,…）。返回 {bytes, mime, name} 或 None。
    """
    if not isinstance(item, dict):
        return None
    data = b""
    name = "image"
    seen_ref = False
    for key in ("path", "file", "url"):
        ref = item.get(key)
        if not isinstance(ref, str) or not ref.strip():
            continue
        seen_ref = True
        ref = ref.strip()
        low = ref.lower()
        if low.startswith(("base64://", "data:")):
            b64 = ref[9:] if low.startswith("base64://") else ref.partition(",")[2]
            if low.startswith("data:") and ";base64" not in low.partition(",")[0]:
                continue
            try:
                data = base64.b64decode(b64, validate=False)
            except Exception:
                data = b""
            if data:
                break
            continue
        p = _strip_file_uri(ref)
        if os.path.isfile(p):
            try:
                with open(p, "rb") as fh:
                    data = fh.read(MAX_ATTACHMENT_BYTES + 1)
                name = os.path.basename(p) or "image"
            except Exception as exc:
                logger.warning(f"[coopanion-bridge] cannot read send_message_to_user image: {exc!r}")
                data = b""
            if data:
                break
    if not data:
        if seen_ref:
            logger.warning("[coopanion-bridge] send_message_to_user image could not be read")
        return None
    if len(data) > MAX_ATTACHMENT_BYTES:
        logger.warning(
            f"[coopanion-bridge] send_message_to_user image too large (>{MAX_ATTACHMENT_BYTES} bytes), skipped"
        )
        return None
    mime = sniff_image_mime(data)
    if not mime:
        logger.warning("[coopanion-bridge] send_message_to_user image is not png/jpeg/webp/gif, skipped")
        return None
    return {"bytes": bytes(data), "mime": mime, "name": name}


# ---------------------------------------------------------------------------
# 残留的私有协议标记清理
# AstrBot 里别的插件（如 private_companion）会让模型在回复末尾附带
# <pc_reaction_expression>…</pc_reaction_expression> 之类的标记，正常由那个
# 插件自己剥离。插件停用或异常时这些标记会残留在正文里，桌宠气泡不认识它们，
# 这里统一清掉，保证桥在不同插件组合下都只把干净的文字交给桌宠。
# ---------------------------------------------------------------------------

_PC_ANGLE_LT = r"(?:<|＜|&lt;|&#0*60;|&#x0*3c;)"
_PC_ANGLE_GT = r"(?:>|＞|&gt;|&#0*62;|&#x0*3e;)"
_PC_REACTION_NAME = r"p[\s._-]*c{1,2}[\s._-]*reaction[\s._-]*expression"
_PC_AUX_NAME = (
    r"p[\s._-]*c{1,2}[\s._-]*(?:reaction[\s._-]*expression|closing|boundary[\s._-]*flag)"
)
_PC_OPEN_RE = re.compile(
    rf"{_PC_ANGLE_LT}\s*{_PC_REACTION_NAME}\b[^<>＜＞]*?{_PC_ANGLE_GT}", re.I
)
_PC_CLOSE_RE = re.compile(
    rf"{_PC_ANGLE_LT}\s*/\s*{_PC_REACTION_NAME}\s*{_PC_ANGLE_GT}", re.I
)
_PC_SELF_CLOSE_RE = re.compile(r"/\s*" + _PC_ANGLE_GT + r"$", re.I)
_PC_AUX_TAG_RE = re.compile(
    rf"{_PC_ANGLE_LT}\s*/?\s*{_PC_AUX_NAME}\b[^<>＜＞]*?/?\s*{_PC_ANGLE_GT}", re.I
)


def strip_leaked_protocol_tags(text: str) -> str:
    """清掉残留的 <pc_reaction_expression>…</pc_reaction_expression>（含未闭合、
    自闭合、HTML 实体转义写法）以及 <pc_closing> / <pc_boundary_flag> 这类标签。
    桌宠自己的动作标记（<眨眼>、【开心】等）和普通文本不受影响。"""
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _PC_OPEN_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        if _PC_SELF_CLOSE_RE.search(m.group(0)):
            pos = m.end()
            continue
        close = _PC_CLOSE_RE.search(text, m.end())
        if close:
            pos = close.end()
            continue
        # 没有闭合标签：从这里到结尾都属于那个标记
        pos = n
        break
    cleaned = "".join(out)
    cleaned = _PC_AUX_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# ---------------------------------------------------------------------------
# 多模态附件：Coopanion 在事件正文里用 "[blob 句柄 mime [名字]] 说明" 标记附件
# ---------------------------------------------------------------------------

_BLOB_LINE_RE = re.compile(r"^\[blob\s+(\S+)\s+([^\s\]]+)(?:\s+([^\]]*?))?\]\s?(.*)$")
_ATTACHMENT_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/flac": "flac",
}
MAX_ATTACHMENTS_PER_MESSAGE = 8
MAX_ATTACHMENT_BYTES = 24 * 1024 * 1024


def split_blob_refs(text: str):
    """把 "[blob handle mime [name]] 说明" 行从正文里拆出来，返回 (干净正文, 附件引用列表)。"""
    kept = []
    refs = []
    for line in (text or "").splitlines():
        m = _BLOB_LINE_RE.match(line.strip())
        if not m:
            kept.append(line)
            continue
        refs.append(
            {
                "handle": m.group(1),
                "mime": m.group(2).strip().lower(),
                "name": (m.group(3) or "").strip(),
                "fallback": m.group(4).strip(),
            }
        )
    return "\n".join(kept).strip(), refs


def attachment_kind(mime: str) -> str:
    """mime -> 'image' / 'audio' / ''（不支持的附件类型）。"""
    mt = (mime or "").split(";")[0].strip().lower()
    if mt.startswith("image/"):
        return "image"
    if mt.startswith("audio/"):
        return "audio"
    return ""


def attachment_ext(mime: str, handle: str = "") -> str:
    mt = (mime or "").split(";")[0].strip().lower()
    if mt in _ATTACHMENT_EXT:
        return _ATTACHMENT_EXT[mt]
    m = re.search(r"\.([A-Za-z0-9]{1,5})$", handle or "")
    return m.group(1).lower() if m else "bin"


def build_attachment_note(images: int, audios: int, failed: int = 0) -> str:
    """告诉大肥鱼这条消息带了哪些附件（图片/语音会另挂在 AstrBot 事件上）。"""
    parts = []
    kinds = []
    if images:
        kinds.append(f"图片 {images} 张")
    if audios:
        kinds.append(f"语音原声 {audios} 段")
    if kinds:
        tail = []
        if images:
            tail.append("图片请看消息里的图片附件")
        if audios:
            tail.append("语音原声已作为语音附件转给你；如果你这边听不到音频内容，就跟主人直说没听清")
        parts.append(
            "（附注：主人这条消息附带了" + "、".join(kinds) + "，" + "；".join(tail) + "。）"
        )
    if failed:
        parts.append(f"（附注：另有 {failed} 个附件没能取到，你并没有看到或听到它们。）")
    return "".join(parts)


async def read_response_limited(content, limit: int):
    """读完整个响应体；超过 limit 字节返回 None。

    aiohttp 的 ``StreamReader.read(n)`` 只保证「最多 n 字节」：数据还没全到时
    它会把当前缓冲区的内容直接返回。用它一次读到上限会被截断（实测：180 KB
    的截图只拿到开头几 KB，AstrBot 那边解码时 OSError，图片被当成看不到）。
    这里按块读到 EOF，边读边数，超过上限就放弃。
    """
    chunks = []
    total = 0
    async for chunk in content.iter_chunked(64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# 桌宠工具箱：从 Coopanion 的 system 消息里取环境段、注入 AstrBot 的提示词
# ---------------------------------------------------------------------------

PET_ADDENDUM_TITLE = "## 桌宠模式（Coopanion 桌宠桥）"
PET_ADDENDUM_BODY = """你正在通过 Coopanion 桌宠和主人对话：主人看到的不是普通聊天气泡，而是你身体上方的小气泡。

**说话**：直接正常回复即可——你回复的正文会自动变成 `pet_say` 气泡显示在桌宠上，不要自己调用 pet_say（这里没有这个工具）。想带表情/动作时，把标记直接写进正文，例如：
`【开心】今天也辛苦啦！<眨眼>要不要歇一会儿？`
`【词, 词】` 先做这些，再换一个新气泡说后面的话；`<词>` 说到那里时做。只能用下面词表里的词，不认识的字会被自动忽略。

**桌宠工具**（可选，只在合适的时候调用；它们会在你这轮回答结束后由桌宠依次执行）：
- `pet_act(actions)`：先不说话，只做一串表情/动作，比如 `["dance"]`。
- `pet_move_to(to, run?)`：走到屏幕上的某个位置。`to` 写 0~1 的数字（0 最左、1 最右）或 `left` / `center` / `right` / `cursor`（鼠标所在位置）。
- `pet_quiet(minutes, sound?, roam?)`：临时安静一会儿（默认关音效、不乱走）；`minutes` 写 0 表示马上结束安静。主人说在忙、在开会、夜深了或让你安静一点时用它。
- `pet_ask(question, options, allowOwnAnswer?)`：在桌宠上弹一个带 1~3 个选项的提问气泡。调用它之后就不要再写回复正文了（正文会被忽略，问题已经在气泡里）；主人的回答之后会作为新事件送回来。
- `pet_set(...)`：只能直接改 `figure`（形象）、`scheme`（打扮）、`roam`（走动）、`snoreSeconds`（呼噜时长）这四项，而且只在主人明确要求时才改。其它设置项（音效、大小、称呼等）改不了，需要主人自己到设置里改，别调用。

下面的「桌宠环境」是 Coopanion 此刻真正注入的说明：词表、形象、能做什么，都以它为准。

"""


PET_CUA_ADDENDUM = """## 电脑操作工具（Coopanion 桌宠桥的约定）

桌宠里的电脑操作工具（pet_cua_screenshot / zoom / click / move / drag / mouse_down / mouse_up / scroll / type / key / windows / focus / wait）是**由桌宠真正执行**的：你调用后只会立刻收到一封占位回执，真正的结果（成功的文字，或失败原因，可能还有一张截图）会在下一轮的「桌宠执行完了你上一步的电脑操作」消息里送来。所以：

- 调用电脑操作工具后不要写回复正文——把这一轮当成等结果；下一轮拿到真正的结果后再决定下一步，或者开口跟主人说话。
- 一次只调用一个会动鼠标/键盘的工具（pet_cua_click / move / drag / mouse_down / mouse_up / scroll / type / key / focus），等它的真实结果回来再决定下一步；不要凭空猜屏幕上有什么。同一轮里排在电脑操作后面的其它桌宠动作会被忽略。
- 坐标是最近一张截图里的像素坐标；屏幕尺寸、缩放、鼠标位置、前台窗口都以截图回执的文字为准。字太小看不清可以用 pet_cua_zoom 放大。
- 权限由桌宠自己问主人：被拒绝、超时、失败的回执会原样送到下一轮，照实告诉主人，不要绕开或反复硬试。
- 只因为主人（桌宠里的 [typed] / [voice] / [answer]）明确要你帮忙看屏幕或操作电脑时才用这些工具，不要主动去碰主人的电脑。
- 涉及密码、验证码、支付、转账、删除文件、发送消息、同意条款等不能撤回或敏感的操作，先问清主人再做；登录、输入密码/验证码这类主人自己更合适的事请让主人来。
- 如果只给了 pet_cua_open_settings：电脑操作现在关着。只有主人同意去打开它之后，才调用 pet_cua_open_settings 把设置窗口打开到「习惯」页的「电脑操作」，由主人自己看风险说明并决定是否打开；不要假装你能看屏幕或动电脑。

下面系统提示里的「## 电脑操作」是 Coopanion 自己注入的说明，具体规则以它为准。"""

PET_SEE_SELF_ADDENDUM = """## 看自己（pet_see_self）

`pet_see_self()` 由桌宠自己真正执行：它会把此刻画在屏幕上的你（只有身体：形象、打扮、姿势、表情，灰色底，不含气泡和桌面）拍成一张图送回来。调用后先不要写回复正文——下一轮你会收到桌宠的回执文字和这张图片，那时你就真的看到了自己现在的样子，再决定说什么。

- 主人问你「你现在长什么样 / 穿的什么 / 什么打扮 / 在做什么」时，或者你想确认自己的形象、姿势时可以用它；这之前不要凭空猜自己长什么样。
- 图片是桌宠刚给你自己拍的，不是主人发来的照片；描述它的时候别把灰色底当成桌面。
- 桌宠窗口没显示（显示在浏览器页面里、窗口隐藏着、还没有形象或没连上）时它会失败，回执里写明原因：照实告诉主人看不到，不要编造。
"""


def extract_pet_env(messages, include_cua: bool = False) -> str:
    """从 Coopanion 的 system 消息里取出「## 桌宠」环境段（词表、动作、事件说明）。

    include_cua 为真且系统提示里有「## 电脑操作」时把该段也带上（桌宠开了电脑操作、
    或者只给了 pet_cua_open_settings 的时候）；否则在「## 电脑操作」前截断，
    免得模型以为能看屏。
    """
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") not in ("system", "developer"):
            continue
        text = content_text(msg.get("content"))
        start = text.find("## 桌宠")
        if start < 0:
            continue
        end = len(text)
        markers = ["\nHow you keep your workspace:"]
        if not include_cua:
            markers.append("\n## 电脑操作")
        for marker in markers:
            pos = text.find(marker, start)
            if pos > start:
                end = min(end, pos)
        return text[start:end].strip()
    return ""


def build_pet_system_addendum(env: str) -> str:
    return PET_ADDENDUM_TITLE + "\n\n" + PET_ADDENDUM_BODY + (env or "").strip()


# 给 AstrBot 的桌宠工具声明（照 Coopanion desktop-pet 的 pet_act / pet_move_to 等改写）
PET_TOOL_SCHEMAS = {
    "pet_act": {
        "name": "pet_act",
        "description": "在桌宠上不说话、只按顺序做一串表情或动作（词表见系统提示里的桌宠环境）。立刻返回；标着保持到下一个动作的词会一直保持。",
        "parameters": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 6,
                    "description": "按顺序播放的表情或动作词，只能用当前形象词表里的词。",
                }
            },
            "required": ["actions"],
        },
    },
    "pet_move_to": {
        "name": "pet_move_to",
        "description": "让桌宠走到它所在这块屏幕的某个位置：0 最左、1 最右；left / center / right / cursor（鼠标横向位置）。走到或被叫停才返回。",
        "parameters": {
            "type": "object",
            "properties": {
                "to": {
                    "description": "0~1 的数字（0 最左、1 最右），或 left / center / right / cursor。",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 1},
                        {"type": "string"},
                    ],
                },
                "run": {"type": "boolean", "description": "true 跑过去；默认走过去。"},
            },
            "required": ["to"],
        },
    },
    "pet_quiet": {
        "name": "pet_quiet",
        "description": "让桌宠临时安静一段时间（默认关音效、站着不动，到时自动恢复，不改设置）。minutes 写 0 表示立刻结束安静。",
        "parameters": {
            "type": "object",
            "properties": {
                "minutes": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1440,
                    "description": "安静多少分钟；0 表示马上结束。",
                },
                "sound": {"type": "boolean", "description": "安静期间保留音效吗；默认 false。"},
                "roam": {
                    "type": "string",
                    "enum": ["off", "calm"],
                    "description": "安静期间是否走动：off 不动（默认），calm 偶尔走走。",
                },
            },
            "required": ["minutes"],
        },
    },
    "pet_ask": {
        "name": "pet_ask",
        "description": "在桌宠上弹一个带 1~3 个选项的提问气泡（主人也可以自己写答案）。立刻返回；主人的回答之后会作为新事件送回来。新的气泡会替换还没回答的问题。",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "问题，一句话。"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 3,
                    "description": "1~3 个简短选项（中文每个最多 12 个字）。",
                },
                "allowOwnAnswer": {
                    "type": "boolean",
                    "description": "是否给主人留一个自己写答案的输入框；默认 true。",
                },
            },
            "required": ["question", "options"],
        },
    },
    "pet_set": {
        "name": "pet_set",
        "description": "改桌宠自己的形象和习惯。这里只能直接改四项：figure（形象）、scheme（打扮）、roam（走动）、snoreSeconds（呼噜时长）；只在主人明确要求时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "figure": {
                    "type": "string",
                    "description": "形象 id，例如 coo、whale、kitten。",
                },
                "scheme": {
                    "type": "string",
                    "description": "打扮：一个预设 id，或用 - 连起来的组合（如 whale 的 deepseek、gemini-maid、deepseek-cape）。可选值见桌宠环境。",
                },
                "roam": {
                    "type": "string",
                    "enum": ["free", "calm", "off"],
                    "description": "走动：free 常走、calm 基本待着、off 不走。",
                },
                "snoreSeconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 3600,
                    "description": "每次睡着的呼噜秒数。",
                },
            },
        },
    },
}

PET_TOOL_RECEIPTS = {
    "pet_act": "已记下这串动作，等这轮结束后桌宠会按顺序做出来。",
    "pet_move_to": "已记下要去的位置，等这轮结束后桌宠会走过去。",
    "pet_quiet": "已记下安静的时间，等这轮结束后生效。",
    "pet_ask": "问题气泡已经安排好了；主人回答后会作为新的桌宠事件送来。这一轮不用再写回复正文。",
    "pet_set": "已记下要改的项目，等这轮结束后桌宠会照做（是否直接生效以桌宠的回执为准）。",
    "pet_see_self": "已经让桌宠给你拍一张自己现在的样子；照片和说明会在下一条消息里送回来。这一轮先不要写回复正文。",
}

# 看自己（pet_see_self）：同样由桌宠真正执行，真实结果（文字 + 自己此刻的图片）在回执里送回来。
PET_SEE_SELF_SCHEMA = {
    "name": "pet_see_self",
    "description": "看一眼你自己现在的样子（真实执行：桌宠拍一张此刻画在屏幕上的你，返回一张只有身体、灰色底的图片，以及形象与打扮的说明；不含气泡和桌面）。桌宠窗口隐藏、显示在浏览器页面里或没连上时会失败。调用后不要写回复正文，等桌宠把照片送回来再看、再说话。",
    "parameters": {"type": "object", "properties": {}, "required": []},
}

# ---------------------------------------------------------------------------
# 电脑操作（CUA）：Coopanion 桌宠自己看屏幕、动鼠标键盘。桥只把工具声明给
# AstrBot 的模型，模型选中的动作照原样交给桌宠真正执行；真实结果（文字 +
# 可能附带的截图）会在下一次请求（role=tool 的回执）里送回来，再开一轮 AstrBot。
# ---------------------------------------------------------------------------

MAX_PET_TOOL_CALLS_PER_TURN = 8

_CUA_SHOT_PROP = {
    "type": "boolean",
    "description": "执行后顺便附一张截图；不写则按桌宠的设置。只有不需要看这一步结果的步骤才可以不附；可能弹出窗口或对话框的步骤之后，要先看一眼再决定下一步。",
}
_CUA_BUTTON_PROP = {"type": "string", "enum": ["left", "right", "middle"], "description": "鼠标按键，默认 left。"}
_CUA_X_PROP = {"type": "integer", "minimum": 0, "description": "横坐标（像素），以最近一张截图的坐标为准。"}
_CUA_Y_PROP = {"type": "integer", "minimum": 0, "description": "纵坐标（像素），以最近一张截图的坐标为准。"}

PET_CUA_TOOL_SCHEMAS = {
    "pet_cua_screenshot": {
        "name": "pet_cua_screenshot",
        "description": "截取一块显示屏（真实执行：桌宠帮你截），返回屏幕的截图（鼠标指针画在上面）、尺寸、鼠标位置和前台窗口标题，之后坐标都以这张截图为像素基准。需要主人允许看屏。",
        "parameters": {
            "type": "object",
            "properties": {
                "display": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "第几块显示屏，1 是最左边的；不写则是上次看的那块（第一次是前台窗口所在的那块）。",
                }
            },
            "required": [],
        },
    },
    "pet_cua_zoom": {
        "name": "pet_cua_zoom",
        "description": "把最近一张截图所在的屏幕上的一小块区域重新截一遍放大看（真实执行，需要主人允许看屏），用来读小字或小图标。区域用最近一张截图的像素坐标；放大图只能用来看，不能拿它当新坐标。",
        "parameters": {
            "type": "object",
            "properties": {
                "x": _CUA_X_PROP,
                "y": _CUA_Y_PROP,
                "width": {"type": "integer", "minimum": 1, "description": "区域宽度（截图里的像素）。"},
                "height": {"type": "integer", "minimum": 1, "description": "区域高度（截图里的像素）。"},
            },
            "required": ["x", "y", "width", "height"],
        },
    },
    "pet_cua_click": {
        "name": "pet_cua_click",
        "description": "把鼠标移到 (x, y) 并点击（真实执行）。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "x": _CUA_X_PROP,
                "y": _CUA_Y_PROP,
                "button": _CUA_BUTTON_PROP,
                "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "description": "点击次数：1 单击（默认）、2 双击、3 三击。"},
                "screenshot": _CUA_SHOT_PROP,
            },
            "required": ["x", "y"],
        },
    },
    "pet_cua_move": {
        "name": "pet_cua_move",
        "description": "只把鼠标移到 (x, y)，不点击（真实执行）；用来悬停出提示或菜单。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {"x": _CUA_X_PROP, "y": _CUA_Y_PROP, "screenshot": _CUA_SHOT_PROP},
            "required": ["x", "y"],
        },
    },
    "pet_cua_drag": {
        "name": "pet_cua_drag",
        "description": "按住左键，从 from 拖到 to，再松开（真实执行）。两个点都在最近一张截图的像素坐标里。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "from": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "[x, y] 起点。"},
                "to": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "[x, y] 终点。"},
                "screenshot": _CUA_SHOT_PROP,
            },
            "required": ["from", "to"],
        },
    },
    "pet_cua_mouse_down": {
        "name": "pet_cua_mouse_down",
        "description": "把鼠标移到 (x, y) 并按住一个键不放（真实执行）；直到 pet_cua_mouse_up 或这一轮结束才松开，期间 pet_cua_move 是拖着走。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {"x": _CUA_X_PROP, "y": _CUA_Y_PROP, "button": _CUA_BUTTON_PROP, "screenshot": _CUA_SHOT_PROP},
            "required": ["x", "y"],
        },
    },
    "pet_cua_mouse_up": {
        "name": "pet_cua_mouse_up",
        "description": "在鼠标指针当前位置松开一个鼠标按键（真实执行）。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {"button": _CUA_BUTTON_PROP, "screenshot": _CUA_SHOT_PROP},
            "required": [],
        },
    },
    "pet_cua_scroll": {
        "name": "pet_cua_scroll",
        "description": "把鼠标移到 (x, y) 并转滚轮（真实执行）。down 为正向下滚、为负向上滚；right 为正向右滚、为负向左滚。单位是滚轮格数。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "x": _CUA_X_PROP,
                "y": _CUA_Y_PROP,
                "down": {"type": "integer", "minimum": -30, "maximum": 30},
                "right": {"type": "integer", "minimum": -30, "maximum": 30},
                "screenshot": _CUA_SHOT_PROP,
            },
            "required": ["x", "y"],
        },
    },
    "pet_cua_type": {
        "name": "pet_cua_type",
        "description": "在当前输入焦点处输入文字（任何语言，真实执行）；文字里的换行等于按一次回车。输入之前先用 pet_cua_click 点中输入框。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "maxLength": 2000, "description": "要输入的文字，最长 2000 个字符。"},
                "screenshot": _CUA_SHOT_PROP,
            },
            "required": ["text"],
        },
    },
    "pet_cua_key": {
        "name": "pet_cua_key",
        "description": "按一个键或一组键（真实执行）。同时按的键用 + 连起来，先后按的用空格隔开：\"ctrl+s\"、\"alt+f4\"、\"ctrl+a delete\"、\"enter\"。写了 hold 就把这一个键或组合键按住那么多秒再松开。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "keys": {"type": "string", "description": "要按的键，比如 ctrl+s、enter、win 或 ctrl+a delete。"},
                "hold": {"type": "number", "minimum": 0, "maximum": 30, "description": "按住多少秒（最多 30）；不写就是按一下马上松开。"},
                "screenshot": _CUA_SHOT_PROP,
            },
            "required": ["keys"],
        },
    },
    "pet_cua_windows": {
        "name": "pet_cua_windows",
        "description": "列出所有可见的顶层窗口（真实执行，只读）：标题、在哪块显示屏上（在最近截图的屏幕上时还带截图坐标里的位置）、是否最小化、哪个在前台。之后可以用 pet_cua_focus 把某个窗口提到前台。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "pet_cua_focus": {
        "name": "pet_cua_focus",
        "description": "把一个窗口提到前台（若是最小化就先还原，真实执行）。window 写 pet_cua_windows 给的窗口编号，或者它标题的一部分。需要主人允许动鼠标键盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "window": {"type": "string", "description": "pet_cua_windows 给的窗口编号，或者窗口标题的一部分。"},
                "screenshot": _CUA_SHOT_PROP,
            },
            "required": ["window"],
        },
    },
    "pet_cua_wait": {
        "name": "pet_cua_wait",
        "description": "等几秒钟（最多 30）让屏幕加载完，然后截一张图（真实执行）。等待本身不需要主人允许；这一轮主人还没允许看屏时只等、不截图。",
        "parameters": {
            "type": "object",
            "properties": {"seconds": {"type": "number", "minimum": 0, "maximum": 30, "description": "等多少秒，0 到 30。"}},
            "required": ["seconds"],
        },
    },
    "pet_cua_open_settings": {
        "name": "pet_cua_open_settings",
        "description": "电脑操作现在关着时才有这个工具：把桌宠的设置窗口打开到「电脑操作」那里，由主人自己看风险说明并决定要不要打开。只有主人同意去打开时才调用。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

PET_CUA_TOOL_ORDER = tuple(PET_CUA_TOOL_SCHEMAS)
CUA_ACTION_TOOL_NAMES = tuple(n for n in PET_CUA_TOOL_ORDER if n != "pet_cua_open_settings")

PET_CUA_RECEIPTS = {
    name: "已记下这一步电脑操作，正在交给桌宠真正执行。执行结果（文字，可能还有截图）会在下一条消息里送回来；这一轮先不要写回复正文，也不要猜结果。"
    for name in PET_CUA_TOOL_ORDER
}


def clean_cua_arguments(name, raw):
    """把模型给电脑操作工具的参数清洗成 Coopanion 的 pet_cua_* 能接受的形状。

    返回 (args, error)：成功时 error 为 None；参数不对时 args 为 None、error 是给模型看的说明。
    """
    raw = raw if isinstance(raw, dict) else {}

    def as_int(value, lo=None, hi=None):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
            return None
        iv = int(value)
        if lo is not None and iv < lo:
            return None
        if hi is not None and iv > hi:
            return None
        return iv

    def as_seconds(value, lo, hi):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        fv = float(value)
        if not math.isfinite(fv) or fv < lo or fv > hi:
            return None
        return int(fv) if fv.is_integer() else fv

    if name in ("pet_cua_open_settings", "pet_cua_windows"):
        return {}, None
    args: dict = {}
    if name == "pet_cua_screenshot":
        if raw.get("display") is not None:
            d = as_int(raw.get("display"), 1)
            if d is None:
                return None, "display 要写成不小于 1 的整数（1 是最左边的显示屏），或者不写。"
            args["display"] = d
        return args, None
    if name == "pet_cua_zoom":
        for key in ("x", "y"):
            v = as_int(raw.get(key), 0)
            if v is None:
                return None, "zoom 需要 x、y、width、height 四个整数（最近一张截图里的像素区域）。"
            args[key] = v
        for key in ("width", "height"):
            v = as_int(raw.get(key), 1)
            if v is None:
                return None, "zoom 需要 x、y、width、height 四个整数（最近一张截图里的像素区域）。"
            args[key] = v
        return args, None
    if name == "pet_cua_drag":
        for key in ("from", "to"):
            pt = raw.get(key)
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                return None, "drag 需要 from 和 to，各写成 [x, y] 两个整数（最近一张截图里的像素坐标）。"
            x, y = as_int(pt[0], 0), as_int(pt[1], 0)
            if x is None or y is None:
                return None, "drag 需要 from 和 to，各写成 [x, y] 两个整数（最近一张截图里的像素坐标）。"
            args[key] = [x, y]
    elif name in ("pet_cua_click", "pet_cua_move", "pet_cua_mouse_down", "pet_cua_scroll"):
        for key in ("x", "y"):
            v = as_int(raw.get(key), 0)
            if v is None:
                return None, f"{name} 需要 x、y 两个不小于 0 的整数（最近一张截图里的像素坐标）。"
            args[key] = v
        if name == "pet_cua_click":
            if raw.get("clicks") is not None:
                clicks = as_int(raw.get("clicks"), 1, 3)
                if clicks is None:
                    return None, "clicks 只能是 1、2 或 3（单击 / 双击 / 三击）。"
                args["clicks"] = clicks
            if raw.get("button") is not None:
                if raw.get("button") not in ("left", "right", "middle"):
                    return None, "button 只能是 left / right / middle。"
                args["button"] = raw["button"]
        if name == "pet_cua_mouse_down" and raw.get("button") is not None:
            if raw.get("button") not in ("left", "right", "middle"):
                return None, "button 只能是 left / right / middle。"
            args["button"] = raw["button"]
        if name == "pet_cua_scroll":
            for key in ("down", "right"):
                if raw.get(key) is not None:
                    v = as_int(raw.get(key), -30, 30)
                    if v is None:
                        return None, "down / right 要写成 -30 到 30 的整数（滚轮格数；正数向下或向右）。"
                    args[key] = v
    elif name == "pet_cua_mouse_up":
        if raw.get("button") is not None:
            if raw.get("button") not in ("left", "right", "middle"):
                return None, "button 只能是 left / right / middle。"
            args["button"] = raw["button"]
    elif name == "pet_cua_type":
        text = raw.get("text")
        if not isinstance(text, str) or not text:
            return None, "text 要写成要输入的文字（不能为空）。"
        if len(text) > 2000:
            return None, "text 最长 2000 个字符；太长的话分几次输入。"
        args["text"] = text
    elif name == "pet_cua_key":
        keys = raw.get("keys")
        keys = keys.strip() if isinstance(keys, str) else ""
        if not keys:
            return None, "keys 要写成按键或组合键，比如 ctrl+s、enter、alt+f4。"
        args["keys"] = keys
        if raw.get("hold") is not None:
            hold = as_seconds(raw.get("hold"), 0, 30)
            if hold is None:
                return None, "hold 要写成 0 到 30 之间的秒数，或者不写（按一下就松开）。"
            args["hold"] = hold
    elif name == "pet_cua_focus":
        window = raw.get("window")
        window = window.strip() if isinstance(window, str) else ""
        if not window:
            return None, "window 要写成 pet_cua_windows 给的窗口编号，或者窗口标题的一部分。"
        args["window"] = window
    elif name == "pet_cua_wait":
        seconds = as_seconds(raw.get("seconds"), 0, 30)
        if seconds is None:
            return None, "seconds 要写成 0 到 30 之间的秒数。"
        args["seconds"] = seconds
    else:
        return None, f"不认识的电脑操作工具：{name}。"
    if isinstance(raw.get("screenshot"), bool) and name not in (
        "pet_cua_screenshot",
        "pet_cua_zoom",
        "pet_cua_windows",
        "pet_cua_wait",
    ):
        args["screenshot"] = raw["screenshot"]
    return args, None


def build_cua_result_prompt(call_name: str, arguments_text: str, result_text: str, note: str = "") -> str:
    """把桌宠送回来的电脑操作真实结果包成一条给 AstrBot 的内部提示。"""
    lines = [
        "（桌宠执行完了你上一步的电脑操作——下面是桌宠送回来的真实结果，不是主人打的字：",
        f"你调用的是 {call_name}，参数 {arguments_text or '{}'}",
        "执行结果：",
        (result_text or "").strip() or "（这次没有文字结果）",
    ]
    if note.strip():
        lines.append(note.strip())
    lines.append("接下来：想继续操作，就再调用一个电脑操作工具（一次只调用一个）；想对主人说话，就直接写回复正文——会自动变成桌宠气泡。）")
    return "\n".join(lines)


def build_see_self_result_prompt(result_text: str, images: int = 0, failed: int = 0) -> str:
    """把桌宠送回来的「自己此刻的样子」真实结果包成一条给 AstrBot 的内部提示。"""
    lines = [
        "（这是桌宠送回来的、你自己现在的样子——不是主人打的字，也不是主人发来的照片：",
        "桌宠刚刚给你自己拍了一张照，拍的是此刻画在屏幕上的你。",
        "桌宠的回执：",
        (result_text or "").strip() or "（这次没有文字结果）",
    ]
    if images:
        lines.append(
            f"附带的 {images} 张图片就是你自己现在的样子：只有身体，灰色底不是桌面，气泡不在图里。"
            "真的看到图了再描述；看不到图就照实说看不到，别编。"
        )
    else:
        lines.append("这条消息没有附带图片：你并没有看到自己现在的样子，照实说看不到，别编。")
    if failed:
        lines.append(f"另有 {failed} 个图片附件没能取到，你并没有看到它。")
    lines.append("接下来：想对主人说话，直接写回复正文（会自动变成桌宠气泡）；想先做个表情或动作，可以再调用桌宠工具。）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 合成事件：与 OneBot 私聊同形，但 send / send_streaming 只收集、不发 QQ
# ---------------------------------------------------------------------------

class BridgeEvent(AiocqhttpMessageEvent):
    """一条合成的「主人在 QQ 私聊里说话」事件，回复被截留在内存里。"""

    def __init__(self, message_str, message_obj, platform_meta, session_id, wake: bool = True, bot=None):
        # bot 传平台真正的 aiocqhttp 客户端：有些插件（如 private_companion）靠
        # 「这个事件是不是从该账号的客户端来的」来认领一轮对话，传 None 会被跳过。
        super().__init__(message_str, message_obj, platform_meta, session_id, bot)
        # wake=False 时把消息交给 AstrBot 的唤醒前缀检查，让 "/help" 这类指令能被指令处理器接住
        self.is_wake = bool(wake)
        self.is_at_or_wake_command = True
        self.bridge_parts: list[str] = []
        self.bridge_sent = asyncio.Event()
        # 这一轮由 Coopanion 注入的桌宠环境（词表）；空串表示不注入
        self.pet_env: str = ""
        # AstrBot 这一轮调用过的桌宠工具，按调用顺序记下来，等整轮结束后依次还给 Coopanion
        self.pet_tool_calls: list[dict] = []
        # 这次请求里 Coopanion 给了哪些 pet_cua_* 工具（只有给了的才注入给 AstrBot）
        self.pet_tool_names: list[str] = []
        # AstrBot 这一轮发回来的图片（例如生图 / 画图的结果），[{bytes, mime, name}, …]
        self.bridge_images: list[dict] = []

    async def send(self, message) -> None:
        if message is None:
            return
        text = chain_text(message)
        if text:
            self.bridge_parts.append(text)
            self.bridge_sent.set()
        images = await chain_images(message)
        if images:
            self.bridge_images.extend(images)
            self.bridge_sent.set()
        self._has_send_oper = True

    async def send_streaming(self, generator, use_fallback: bool = False) -> None:
        try:
            async for chunk in generator:
                if chunk is None:
                    continue
                text = chain_text(chunk)
                if text:
                    self.bridge_parts.append(text)
                    self.bridge_sent.set()
                images = await chain_images(chunk)
                if images:
                    self.bridge_images.extend(images)
                    self.bridge_sent.set()
        finally:
            self._has_send_oper = True

    async def send_typing(self) -> None:
        return None

    async def stop_typing(self) -> None:
        return None

    async def capture_outgoing(self, kwargs) -> int:
        """send_message_to_user 在桌宠回合里被调用：不发 QQ，把内容收进这一轮的结果。

        AstrBot 的 send_message_to_user 工具会绕过事件的 send()，直接经平台把消息
        发到 QQ 会话；生图插件正是靠它把画好的图片交给用户。桌宠这边要的结果是
        「大肥鱼在桌宠气泡里说话 / 显示图片」，所以把这部分拦截下来：文字进
        bridge_parts，图片进 bridge_images，由 _ask_astrbot 收尾交给 pet_say。
        返回抓到的条目数（0 表示 messages 为空或不认识）。
        """
        messages = kwargs.get("messages") if isinstance(kwargs, dict) else None
        items = messages if isinstance(messages, list) else []
        captured = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "").strip().lower()
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                if not self.bridge_parts or self.bridge_parts[-1] != text:
                    self.bridge_parts.append(text)
                self.bridge_sent.set()
                # 让 AstrBot 的 respond 阶段知道这段正文已经通过 send_message_to_user 发过，
                # 别再让模型的最终回复把同一句话重复一遍
                try:
                    plain = self.get_extra("_send_message_to_user_current_session_plain_texts", [])
                    plain = list(plain) if isinstance(plain, list) else []
                    if text not in plain:
                        plain.append(text)
                    self.set_extra("_send_message_to_user_current_session_plain_texts", plain)
                except Exception:
                    pass
                captured += 1
            if kind == "image":
                got = read_send_tool_image(item)
                if got:
                    self.bridge_images.append(got)
                    self.bridge_sent.set()
                    captured += 1
        if captured:
            self._has_send_oper = True
        return captured


class BridgeOutgoingSendTool(FunctionTool):
    """桌宠回合里顶替 AstrBot 的 send_message_to_user：内容不直发 QQ，改由桌宠气泡发出。

    生图插件（private_companion）让模型调用 send_message_to_user 把图片发给使用者；
    在桌宠回合里这条消息不该跑到 QQ，而应该出现在桌宠气泡里（pet_say 的 images）。
    保留原工具的名字、描述和参数，模型照常调用；只把执行换成收进 BridgeEvent。
    """

    def __init__(self, original, event):
        super().__init__(
            name=original.name,
            description=original.description,
            parameters=original.parameters,
            active=getattr(original, "active", True),
            handler_module_path=getattr(original, "handler_module_path", None),
        )
        self._event = event

    async def call(self, context, **kwargs):
        event = self._event
        try:
            n = await event.capture_outgoing(kwargs)
            logger.info(f"[coopanion-bridge] send_message_to_user intercepted -> pet bubble (items={n})")
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] capture send_message_to_user failed: {exc!r}", exc_info=True)
        return f"Message sent to session {event.unified_msg_origin}"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------

class CoopanionBridge(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.context = context
        self.conf = config or {}
        self._runner = None
        self._site = None
        self._token = ""
        self._token_path = ""
        self._self_id = ""
        self._turn_lock = asyncio.Lock()
        # 同一时刻只让一个桌宠请求推进动作队列（防并发/重试把顺序打乱）
        self._decide_lock = asyncio.Lock()
        # 桌宠工具队列：正在把这轮 AstrBot 产出的动作依次交给 Coopanion 执行
        self._pet_queue: list[dict] = []
        self._pet_last_call_id: str | None = None
        self._pet_last_name: str | None = None
        # 还在等桌宠回执的那次工具调用的参数（给电脑操作结果的提示用）
        self._pet_last_arguments: dict = {}
        # 最近一次桌宠请求里 Coopanion 提供的全部工具名
        self._pet_tool_names: list[str] = []
        # 最近一次 AstrBot 回合里发回来的图片（等 _start_pet_turn 转存给 Coopanion）
        self._turn_images: list[dict] = []
        # 重试去重：external_event_frame 的 call_id -> 第一次返回的动作
        self._frame_cache: dict[str, dict] = {}
        self._frame_cache_order: list[str] = []

    # ---------- 配置 ----------
    @property
    def listen_host(self) -> str:
        return str(self.conf.get("listen_host") or "127.0.0.1")

    @property
    def listen_port(self) -> int:
        try:
            return int(self.conf.get("listen_port") or 6198)
        except Exception:
            return 6198

    @property
    def platform_id(self) -> str:
        configured = str(self.conf.get("platform_id") or "").strip()
        if configured:
            return configured
        try:
            ids = self._aiocqhttp_platform_ids()
        except Exception:
            ids = []
        return ids[0] if len(ids) == 1 else ""

    @property
    def owner_id(self) -> str:
        return str(self.conf.get("owner_id") or "").strip()

    @property
    def self_id(self) -> str:
        value = str(self.conf.get("self_id") or "").strip()
        if value:
            return value
        # 没手填时每次现问平台：插件初始化时 aiocqhttp 可能还没连上，
        # 那时查到的 _self_id 只是退回的 owner_id，不是机器人自己的 QQ。
        fresh = self._load_self_id()
        if fresh and fresh != self.owner_id:
            self._self_id = fresh
        elif not self._self_id:
            self._self_id = fresh
        return self._self_id or self.owner_id

    @property
    def log_content(self) -> bool:
        """是否在日志里记录聊天原文/回复/工具参数（默认关闭）。"""
        conf = getattr(self, "conf", None)
        value = conf.get("log_content") if hasattr(conf, "get") else None
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() in ("1", "true", "yes", "on")

    @property
    def owner_nickname(self) -> str:
        return str(self.conf.get("owner_nickname") or "主人")

    @property
    def timeout_seconds(self) -> float:
        try:
            return max(15.0, float(self.conf.get("timeout_seconds") or 180))
        except Exception:
            return 180.0

    @property
    def timeout_reply(self) -> str:
        return str(
            self.conf.get("timeout_reply")
            or "呜……刚才想得太久卡住了，主人再说一次好不好喵……"
        )

    @property
    def coopanion_url(self) -> str:
        """Coopanion 的本地 WebUI 地址，用来经 /api/blob 取图片/语音附件。"""
        conf = getattr(self, "conf", None)
        value = conf.get("coopanion_url") if hasattr(conf, "get") else None
        return str(value or "").strip() or "http://127.0.0.1:17788"

    def _aiocqhttp_platform_ids(self) -> list:
        """AstrBot 里类型为 aiocqhttp 的平台 id 列表（用于 platform_id 留空时的自动发现）。"""
        ids = []
        try:
            insts = list(self.context.platform_manager.platform_insts)
        except Exception:
            return ids
        for inst in insts:
            try:
                meta = inst.meta()
            except Exception:
                continue
            if str(getattr(meta, "name", "") or "").lower() != "aiocqhttp":
                continue
            pid = str(getattr(meta, "id", "") or "").strip()
            if pid and pid not in ids:
                ids.append(pid)
        return ids

    # ---------- 启动 / 停止 ----------
    async def initialize(self):
        try:
            self._started_at = time.time()
            self._token = self._load_token()
            self._self_id = self._load_self_id()
            if not self.owner_id:
                logger.warning(
                    "[coopanion-bridge] owner_id is not configured; set the owner's QQ number in the "
                    "AstrBot plugin settings, otherwise desk-pet requests are ignored"
                )
            if not self.platform_id:
                logger.warning(
                    "[coopanion-bridge] platform_id is not configured and no unique aiocqhttp platform "
                    "was found; set platform_id in the AstrBot plugin settings"
                )
            app = web.Application(client_max_size=16 * 1024 * 1024)
            app.router.add_get("/health", self._handle_health)
            app.router.add_get("/v1/health", self._handle_health)
            app.router.add_get("/v1/models", self._handle_models)
            app.router.add_post("/v1/chat/completions", self._handle_chat)
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, self.listen_host, self.listen_port)
            await self._site.start()
            logger.info(
                f"[coopanion-bridge] listening on http://{self.listen_host}:{self.listen_port}/v1 "
                f"(version: {PLUGIN_VERSION}, token file: {self._token_path}, "
                f"token ready: {bool(self._token)}, owner configured: {bool(self.owner_id)}, "
                f"platform: {self.platform_id or '?'})"
            )
        except Exception as exc:  # 不让插件加载失败拖垮 AstrBot
            logger.error(f"[coopanion-bridge] failed to start: {exc!r}", exc_info=True)

    async def terminate(self):
        try:
            if self._runner is not None:
                await self._runner.cleanup()
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] cleanup error: {exc!r}")
        finally:
            self._runner = None
            self._site = None

    # ---------- AstrBot 钩子：只对桌宠触发的这一轮注入词表与桌宠工具 ----------
    @filter.on_llm_request()
    async def on_pet_llm_request(self, event, req):
        if not isinstance(event, BridgeEvent):
            return
        env = event.pet_env or ""
        cua_names = [
            n for n in (getattr(event, "pet_tool_names", None) or []) if n in PET_CUA_TOOL_SCHEMAS
        ]
        see_self = "pet_see_self" in (getattr(event, "pet_tool_names", None) or [])
        if env:
            base = req.system_prompt or ""
            if PET_ADDENDUM_TITLE not in base:
                extra = build_pet_system_addendum(env)
                if cua_names:
                    extra += "\n\n" + PET_CUA_ADDENDUM
                if see_self:
                    extra += "\n\n" + PET_SEE_SELF_ADDENDUM
                req.system_prompt = (base + "\n\n" if base else "") + extra
        try:
            if getattr(req, "func_tool", None) is None:
                req.func_tool = ToolSet([])
            added = 0
            for tool in self._build_pet_tools(event):
                req.func_tool.add_tool(tool)
                added += 1
            for tool in self._build_cua_tools(event):
                req.func_tool.add_tool(tool)
                added += 1
            self._install_send_capture(event, req)
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] cannot inject pet tools: {exc!r}", exc_info=True)
            added = 0
        logger.info(
            f"[coopanion-bridge] pet request hook: env={len(env)} chars, tools+={added}, "
            f"total={len(getattr(getattr(req, 'func_tool', None), 'tools', ()) or ())}, "
            f"cua={len(cua_names)}, see_self={see_self}, system={len(req.system_prompt or '')} chars"
        )

    def _install_send_capture(self, event: BridgeEvent, req) -> None:
        """把 AstrBot 的 send_message_to_user 换成只收不发的代理（仅对这条桌宠事件）。"""
        toolset = getattr(req, "func_tool", None)
        tools = list(getattr(toolset, "tools", ()) or ())
        replaced = 0
        for i, tool in enumerate(tools):
            if getattr(tool, "name", None) != "send_message_to_user":
                continue
            if isinstance(tool, BridgeOutgoingSendTool):
                continue
            tools[i] = BridgeOutgoingSendTool(tool, event)
            replaced += 1
        if replaced:
            req.func_tool = ToolSet(tools=tools)
            logger.info(
                f"[coopanion-bridge] send_message_to_user redirected to pet bubble "
                f"(replaced={replaced}, total={len(tools)})"
            )

    def _record_pet_tool(self, event: BridgeEvent, name: str, arguments: dict) -> str:
        if len(event.pet_tool_calls) >= MAX_PET_TOOL_CALLS_PER_TURN:
            return "（这一轮桌宠动作已经够多了，先把这些做完吧。）"
        event.pet_tool_calls.append({"kind": "tool", "name": name, "arguments": arguments})
        if self.log_content:
            logger.info(
                f"[coopanion-bridge] astrbot called {name} "
                f"{json.dumps(arguments, ensure_ascii=False)[:200]}"
            )
        else:
            logger.info(f"[coopanion-bridge] astrbot called {name} (keys={sorted(arguments)})")
        if name in PET_CUA_RECEIPTS:
            return PET_CUA_RECEIPTS[name]
        return PET_TOOL_RECEIPTS.get(name, "已记下。")

    def _build_pet_tools(self, event: BridgeEvent) -> list:
        """给这一轮动态生成桌宠工具；handler 只记录调用，等整轮结束后由 Coopanion 执行。"""

        def record(name: str, arguments: dict) -> str:
            return self._record_pet_tool(event, name, arguments)

        async def pet_act(_event, **kwargs):
            raw = kwargs.get("actions")
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, list):
                return 'actions 要写成动作词列表，比如 ["dance"]。'
            actions = [
                str(a).strip()
                for a in raw
                if isinstance(a, (str, int, float)) and str(a).strip()
            ][:6]
            if not actions:
                return "actions 里至少要有一个动作词（如 happy / jump / wave / dance）。"
            return record("pet_act", {"actions": actions})

        async def pet_move_to(_event, **kwargs):
            to = kwargs.get("to")
            if isinstance(to, bool) or not isinstance(to, (int, float, str)):
                return "to 要写 0~1 的数字，或 left / center / right / cursor。"
            if isinstance(to, str):
                if not to.strip():
                    return "to 不能是空的。"
                value = to.strip()
            else:
                value = float(to)
                if not math.isfinite(value):
                    return "to 要写成 0~1 之间的数字，或 left / center / right / cursor。"
                value = max(0.0, min(1.0, value))
            args = {"to": value}
            if kwargs.get("run") is True:
                args["run"] = True
            return record("pet_move_to", args)

        async def pet_quiet(_event, **kwargs):
            minutes = kwargs.get("minutes")
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
                return "minutes 要写一个数字（0~1440）。"
            minutes = float(minutes)
            if not math.isfinite(minutes):
                return "minutes 要写一个数字（0~1440）。"
            minutes = max(0.0, min(1440.0, minutes))
            args = {"minutes": int(minutes) if float(minutes).is_integer() else minutes}
            if isinstance(kwargs.get("sound"), bool):
                args["sound"] = kwargs["sound"]
            if kwargs.get("roam") in ("off", "calm"):
                args["roam"] = kwargs["roam"]
            return record("pet_quiet", args)

        async def pet_ask(_event, **kwargs):
            question = kwargs.get("question")
            question = question.strip() if isinstance(question, str) else ""
            if not question:
                return "question 不能是空的。"
            raw = kwargs.get("options")
            options = []
            if isinstance(raw, list):
                options = [o.strip() for o in raw if isinstance(o, str) and o.strip()][:3]
            if not options:
                return "options 至少要有一个选项（最多 3 个）。"
            args = {"question": question, "options": options}
            if kwargs.get("allowOwnAnswer") is False:
                args["allowOwnAnswer"] = False
            return record("pet_ask", args)

        async def pet_set(_event, **kwargs):
            args = {}
            if isinstance(kwargs.get("figure"), str) and kwargs["figure"].strip():
                args["figure"] = kwargs["figure"].strip()
            if isinstance(kwargs.get("scheme"), str) and kwargs["scheme"].strip():
                args["scheme"] = kwargs["scheme"].strip()
            if kwargs.get("roam") in ("free", "calm", "off"):
                args["roam"] = kwargs["roam"]
            snore = kwargs.get("snoreSeconds")
            if not isinstance(snore, bool) and isinstance(snore, (int, float)) and math.isfinite(snore):
                args["snoreSeconds"] = int(max(0, min(3600, snore)))
            if not args:
                return "这里只能改 figure / scheme / roam / snoreSeconds 这四项，至少要给一个有效值。"
            return record("pet_set", args)

        handlers = {
            "pet_act": pet_act,
            "pet_move_to": pet_move_to,
            "pet_quiet": pet_quiet,
            "pet_ask": pet_ask,
            "pet_set": pet_set,
        }
        tools = []
        for name, handler in handlers.items():
            schema = PET_TOOL_SCHEMAS[name]
            try:
                tools.append(
                    FunctionTool(
                        name=schema["name"],
                        description=schema["description"],
                        parameters=schema["parameters"],
                        handler=handler,
                    )
                )
            except Exception as exc:
                logger.warning(f"[coopanion-bridge] cannot build pet tool {name}: {exc!r}")
        if "pet_see_self" in (getattr(event, "pet_tool_names", None) or []):

            async def pet_see_self(_event, **kwargs):
                return record("pet_see_self", {})

            schema = PET_SEE_SELF_SCHEMA
            try:
                tools.append(
                    FunctionTool(
                        name=schema["name"],
                        description=schema["description"],
                        parameters=schema["parameters"],
                        handler=pet_see_self,
                    )
                )
            except Exception as exc:
                logger.warning(f"[coopanion-bridge] cannot build pet tool pet_see_self: {exc!r}")
        return tools

    def _build_cua_tools(self, event: BridgeEvent) -> list:
        """电脑操作（CUA）工具：只注入 Coopanion 这次请求里真正提供了的 pet_cua_* 工具。"""
        available = set(getattr(event, "pet_tool_names", None) or [])
        tools = []
        for name in PET_CUA_TOOL_ORDER:
            if name not in available:
                continue
            schema = PET_CUA_TOOL_SCHEMAS[name]

            async def handler(_event, _name=name, **kwargs):
                args, err = clean_cua_arguments(_name, kwargs)
                if err:
                    return err
                return self._record_pet_tool(event, _name, args)

            try:
                tools.append(
                    FunctionTool(
                        name=schema["name"],
                        description=schema["description"],
                        parameters=schema["parameters"],
                        handler=handler,
                    )
                )
            except Exception as exc:
                logger.warning(f"[coopanion-bridge] cannot build cua tool {name}: {exc!r}")
        return tools

    # ---------- 桌宠动作队列：AstrBot 一轮 -> 依次还给 Coopanion ----------
    async def _store_images_for_coopanion(self, images) -> list[str]:
        """把 AstrBot 发出来的图片交给 Coopanion 的 World 扩展存进附件库，拿回 log: 句柄。

        走 Coopanion 本机 WebUI 的 panel RPC（POST …/api/webui/providers/world%3Adafeiyu/
        panels/status/putImage，body {"args":[{mime, base64, name?}]}）；World 扩展只落库不投递，
        返回 {ok, handle, mime, bytes}。任何一步失败都只记日志、返回已拿到的句柄，不影响文字回复。
        """
        if not images:
            return []
        base = (self.coopanion_url or "").rstrip("/")
        if not re.match(r"^https?://", base, re.I):
            logger.warning(f"[coopanion-bridge] invalid coopanion_url {base!r}; cannot store images")
            return []
        url = f"{base}/api/webui/providers/world%3Adafeiyu/panels/status/putImage"
        handles: list[str] = []
        failed = 0
        wanted = list(images)[:MAX_ATTACHMENTS_PER_MESSAGE]
        try:
            async with ClientSession(timeout=ClientTimeout(total=30)) as session:
                for img in wanted:
                    data = img.get("bytes") if isinstance(img, dict) else None
                    mime = str(img.get("mime") or "") if isinstance(img, dict) else ""
                    if not isinstance(data, (bytes, bytearray)) or not data or not mime:
                        failed += 1
                        continue
                    args = {"mime": mime, "base64": base64.b64encode(bytes(data)).decode("ascii")}
                    name = img.get("name") if isinstance(img, dict) else None
                    if isinstance(name, str) and name.strip():
                        args["name"] = name.strip()[:120]
                    try:
                        async with session.post(url, json={"args": [args]}) as resp:
                            if resp.status != 200:
                                failed += 1
                                logger.warning(
                                    f"[coopanion-bridge] image store failed: HTTP {resp.status} "
                                    f"(coopanion_url={base!r})"
                                )
                                continue
                            payload = await resp.json(content_type=None)
                    except Exception as exc:
                        failed += 1
                        logger.warning(f"[coopanion-bridge] image store error: {exc!r}")
                        continue
                    handle = payload.get("handle") if isinstance(payload, dict) else None
                    if not isinstance(handle, str) or not handle.startswith("log:"):
                        failed += 1
                        logger.warning("[coopanion-bridge] image store returned no log: handle")
                        continue
                    handles.append(handle)
        except Exception as exc:
            failed += max(0, len(wanted) - len(handles))
            logger.warning(f"[coopanion-bridge] image store session error: {exc!r}")
        logger.info(
            f"[coopanion-bridge] outgoing images: stored={len(handles)}, failed={failed}"
        )
        return handles

    async def _start_pet_turn(self, actions, reply: str) -> dict:
        queue: list[dict] = []
        allowed = (
            "pet_act",
            "pet_move_to",
            "pet_quiet",
            "pet_ask",
            "pet_set",
            "pet_see_self",
        ) + PET_CUA_TOOL_ORDER
        for item in actions or []:
            if (
                isinstance(item, dict)
                and item.get("kind") == "tool"
                and item.get("name") in allowed
                and isinstance(item.get("arguments"), dict)
            ):
                queue.append(item)
                if str(item.get("name")).startswith("pet_cua_") or item.get("name") == "pet_see_self":
                    # 电脑操作和「看自己」要真正等桌宠执行完、把结果送回来；那之后的动作由新的一轮重新决定
                    break
        has_ask = any(item.get("name") == "pet_ask" for item in queue)
        has_cua = any(str(item.get("name")).startswith("pet_cua_") for item in queue)
        has_look = any(item.get("name") == "pet_see_self" for item in queue)
        text = (reply or "").strip()
        # AstrBot 这一轮发回来的图片（生图结果等）只跟着自动的 pet_say 走：
        # 这一轮如果是在等桌宠（pet_ask / 电脑操作 / 看自己）的结果，就先不管图片
        images = list(getattr(self, "_turn_images", None) or [])
        self._turn_images = []
        will_say = bool(text or images) and not has_ask and not has_cua and not has_look
        handles: list[str] = []
        if images and will_say:
            handles = await self._store_images_for_coopanion(images)
        if will_say and (text or handles):
            say_args: dict = {"script": text}
            if handles:
                say_args["images"] = handles
            queue.append(self._tool_action("pet_say", say_args))
        queue.append(self._tool_action("end_turn", {}))
        self._pet_queue = queue
        logger.info(
            f"[coopanion-bridge] pet turn plan: "
            f"{[item.get('name') for item in queue]} (text={len(text)} chars, "
            f"images={len(handles)}, "
            f"dropped_by_ask={bool(text and has_ask)}, dropped_by_cua={bool(text and has_cua)}, "
            f"dropped_by_see_self={bool(text and has_look)})"
        )
        return self._advance_pet_queue()

    def _advance_pet_queue(self) -> dict:
        while self._pet_queue:
            nxt = self._pet_queue.pop(0)
            if isinstance(nxt, dict) and nxt.get("kind") == "tool":
                return nxt
        return self._tool_action("end_turn", {})

    def _reset_pet_turn(self):
        self._pet_queue = []
        self._pet_last_call_id = None
        self._pet_last_name = None
        self._pet_last_arguments = {}
        self._turn_images = []

    def _remember_frame(self, key: str, action: dict):
        """记下某个事件帧第一次返回的动作，供同一帧的重试直接重放。"""
        if not key:
            return
        self._frame_cache[key] = {
            "kind": action.get("kind"),
            "name": action.get("name"),
            "arguments": dict(action.get("arguments") or {}),
        }
        self._frame_cache_order.append(key)
        while len(self._frame_cache_order) > 16:
            old = self._frame_cache_order.pop(0)
            self._frame_cache.pop(old, None)

    # ---------- 令牌 / 小号 ----------
    def _plugin_data_dir(self) -> str:
        try:
            return str(StarTools.get_data_dir(NAME))
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] cannot resolve plugin data dir: {exc!r}")
            return os.path.join(os.path.expanduser("~"), ".astrbot_plugin_coopanion_bridge")

    # ---------- 多模态附件：从 Coopanion 本地 /api/blob 取回图片 / 语音原声 ----------
    def _attachments_dir(self) -> str:
        return os.path.join(self._plugin_data_dir(), "attachments")

    async def _fetch_attachments(self, refs):
        """把事件帧里的图片 / 语音引用下载到插件数据目录，返回 (附件列表, 失败个数)。"""
        supported = []
        for ref in refs or []:
            if not isinstance(ref, dict):
                continue
            handle = str(ref.get("handle") or "").strip()
            mime = str(ref.get("mime") or "").strip()
            kind = attachment_kind(mime)
            if kind and handle:
                supported.append((kind, handle, mime))
        if not supported:
            return [], 0
        picked = supported[:MAX_ATTACHMENTS_PER_MESSAGE]
        overflow = len(supported) - len(picked)
        base = (self.coopanion_url or "").rstrip("/")
        if not re.match(r"^https?://", base, re.I):
            logger.warning(f"[coopanion-bridge] invalid coopanion_url {base!r}; cannot fetch attachments")
            return [], len(supported)
        try:
            os.makedirs(self._attachments_dir(), exist_ok=True)
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] cannot create attachments dir: {exc!r}")
            return [], len(supported)

        saved = []
        timeout = ClientTimeout(total=20)
        try:
            async with ClientSession(timeout=timeout) as session:
                for kind, handle, mime in picked:
                    try:
                        async with session.get(f"{base}/api/blob", params={"handle": handle}) as resp:
                            if resp.status != 200:
                                logger.warning(
                                    f"[coopanion-bridge] attachment fetch failed "
                                    f"(handle={handle[:24]}, status={resp.status})"
                                )
                                continue
                            data = await read_response_limited(resp.content, MAX_ATTACHMENT_BYTES)
                        if data is None:
                            logger.warning(
                                f"[coopanion-bridge] attachment too large "
                                f"(handle={handle[:24]}, limit={MAX_ATTACHMENT_BYTES})"
                            )
                            continue
                        if not data:
                            logger.warning(
                                f"[coopanion-bridge] attachment empty "
                                f"(handle={handle[:24]}, bytes={len(data)})"
                            )
                            continue
                        name = uuid.uuid4().hex + "." + attachment_ext(mime, handle)
                        path = os.path.join(self._attachments_dir(), name)
                        with open(path, "wb") as fh:
                            fh.write(data)
                        saved.append({"kind": kind, "mime": mime, "path": path, "bytes": len(data)})
                    except Exception as exc:
                        logger.warning(
                            f"[coopanion-bridge] attachment fetch error "
                            f"(handle={handle[:24]}): {exc!r}"
                        )
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] attachments session error: {exc!r}")
        failed = overflow + (len(picked) - len(saved))
        logger.info(
            f"[coopanion-bridge] attachments: fetched={len(saved)} "
            f"(images={sum(1 for a in saved if a['kind'] == 'image')}, "
            f"audios={sum(1 for a in saved if a['kind'] == 'audio')}), failed={failed}"
        )
        return saved, failed

    def _discard_attachments(self, attachments):
        """一轮结束后删掉落到本机的临时附件文件。"""
        for att in attachments or []:
            path = att.get("path") if isinstance(att, dict) else None
            if not path:
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except Exception as exc:
                logger.warning(f"[coopanion-bridge] cannot remove attachment: {exc!r}")

    def _load_token(self) -> str:
        path = resolve_token_path(self.conf.get("token_file"), self._plugin_data_dir())
        self._token_path = path
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                token = handle.read().strip()
            if token:
                return token
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning(f"[coopanion-bridge] token file unreadable: {exc!r}")
        token = secrets.token_urlsafe(32)
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(token + "\n")
            logger.info(f"[coopanion-bridge] generated access token: {path}")
        except Exception as exc:
            logger.error(f"[coopanion-bridge] cannot write token file {path}: {exc!r}")
        return token

    def _load_self_id(self) -> str:
        """机器人自己的 QQ：配置 self_id → 从平台适配器探测 → 退回 owner_id。"""
        value = str(self.conf.get("self_id") or "").strip()
        if value:
            return value
        try:
            platform = self.context.get_platform_inst(self.platform_id) if self.platform_id else None
        except Exception:
            platform = None
        if platform is not None:
            try:
                client = platform.get_client() if hasattr(platform, "get_client") else None
                if client is not None:
                    # aiocqhttp 的 CQHttp 会把任意未知属性名变成 call_action 的 partial
                    # （getattr(client, "self_id") 得到的是 functools.partial，不是号码），
                    # 所以只认真正连上的账号：_wsr_api_clients 的键就是 X-Self-ID。
                    clients = getattr(client, "_wsr_api_clients", None)
                    if isinstance(clients, dict):
                        keys = {str(k) for k in clients.keys() if str(k).isdigit()}
                        if len(keys) == 1:
                            return next(iter(keys))
                    direct = getattr(client, "self_id", None)
                    if isinstance(direct, (str, int)) and not isinstance(direct, bool) and str(direct).isdigit():
                        return str(direct)
                direct = getattr(platform, "self_id", None)
                if isinstance(direct, (str, int)) and not isinstance(direct, bool) and str(direct).strip():
                    return str(direct)
            except Exception:
                pass
        return self.owner_id

    def _authorized(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return bool(self._token) and bool(supplied) and secrets.compare_digest(supplied, self._token)

    # ---------- HTTP: 健康检查 / 模型列表 ----------
    async def _handle_health(self, request: web.Request):
        """给 Coopanion 的「大肥鱼桥」World 扩展看的状态页（无鉴权，不含任何密钥）。

        只回服务名、插件名与版本、启动时刻；不返回令牌、QQ 号或会话内容。
        """
        started = getattr(self, "_started_at", None)
        return web.json_response(
            {
                "ok": True,
                "service": "coopanion-bridge",
                "plugin": NAME,
                "version": PLUGIN_VERSION,
                "auth": "bearer",
                "since": int(started) if isinstance(started, (int, float)) else None,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_models(self, request: web.Request):
        if not self._authorized(request):
            return web.json_response({"error": {"message": "unauthorized"}}, status=401)
        return web.json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": "dafeiyu",
                        "object": "model",
                        "created": 0,
                        "owned_by": "astrbot",
                    }
                ],
            }
        )

    # ---------- HTTP: /v1/chat/completions ----------
    async def _handle_chat(self, request: web.Request):
        if not self._authorized(request):
            return web.json_response(
                {"error": {"message": "unauthorized", "type": "authentication_error"}},
                status=401,
            )
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response(
                {"error": {"message": f"bad json: {exc}", "type": "invalid_request_error"}},
                status=400,
            )
        if not isinstance(body, dict):
            return web.json_response(
                {"error": {"message": "body must be a JSON object", "type": "invalid_request_error"}},
                status=400,
            )
        messages = body.get("messages")
        if not isinstance(messages, list):
            messages = []
        tools = body.get("tools")
        if not isinstance(tools, list):
            tools = []
        stream = bool(body.get("stream"))
        model = str(body.get("model") or "dafeiyu")

        try:
            action = await self._decide(messages, tools)
        except Exception as exc:
            logger.exception(f"[coopanion-bridge] decide failed: {exc!r}")
            self._reset_pet_turn()
            action = {"kind": "text", "text": ""}

        try:
            return await self._encode_action(request, action, stream, model)
        except (ConnectionResetError, asyncio.CancelledError):
            logger.info("[coopanion-bridge] client went away")
            return web.Response(status=499)

    async def _decide(self, messages, tools) -> dict:
        names = set()
        for tool in tools or []:
            if isinstance(tool, dict):
                fn = tool.get("function") or {}
                name = fn.get("name") or tool.get("name")
                if name:
                    names.add(name)

        if "pet_say" not in names or "end_turn" not in names:
            # 不是桌宠主对话循环（例如标题/摘要之类的辅助请求）：不调 AstrBot。
            logger.info(f"[coopanion-bridge] non-pet request (tools={sorted(names)[:8]}), reply empty text")
            return {"kind": "text", "text": ""}

        # 记下这次请求提供了哪些工具（尤其是有没有 pet_cua_*），供接下来的 AstrBot 回合注入
        self._pet_tool_names = sorted(str(n) for n in names if isinstance(n, str))

        # 桌宠的请求一次只处理一个：防止并发 / 重试同时改动作队列
        async with self._decide_lock:
            return await self._decide_pet(messages)

    def _wake_prefixes(self) -> list:
        """AstrBot 配置里的唤醒前缀（wake_prefix）；读不到就当没有，全部按普通聊天处理。"""
        try:
            cfg = self.context.get_config()
        except Exception:
            return []
        return command_prefixes_from_config(cfg)

    async def _decide_pet(self, messages) -> dict:
        last = messages[-1] if messages and isinstance(messages[-1], dict) else {}
        role = last.get("role")
        cua_on = any(
            str(n) in CUA_ACTION_TOOL_NAMES for n in (getattr(self, "_pet_tool_names", None) or [])
        )

        if role == "tool":
            call_id = last.get("tool_call_id")
            call_name = find_call_name(messages, call_id) or last.get("name")
            if call_name == "external_event_frame":
                frame_key = call_id if isinstance(call_id, str) else ""
                cached = self._frame_cache.get(frame_key) if frame_key else None
                if cached is not None:
                    logger.info(
                        f"[coopanion-bridge] duplicate frame {frame_key!r} -> replay {cached.get('name')!r}"
                    )
                    return {
                        "kind": "tool",
                        "name": cached.get("name"),
                        "arguments": dict(cached.get("arguments") or {}),
                    }
                frame = content_text(last.get("content"))
                raw_events = extract_events(frame)
                events = []
                refs = []
                for tag, body in raw_events:
                    clean_body, found = split_blob_refs(body)
                    events.append((tag, clean_body))
                    refs.extend(found)
                prompt = build_pet_prompt(events)
                attachments = []
                failed = 0
                if refs:
                    attachments, failed = await self._fetch_attachments(refs)
                    n_img = sum(1 for a in attachments if a.get("kind") == "image")
                    n_aud = sum(1 for a in attachments if a.get("kind") == "audio")
                    note = build_attachment_note(n_img, n_aud, failed)
                    if note:
                        prompt = (prompt + "\n\n" + note) if prompt.strip() else note
                if not refs:
                    # 主人在桌宠里直接打的 AstrBot 指令（如 "/help"、" /reset"）：
                    # 不包装成聊天正文，原样交给 AstrBot 管线，让指令过滤器执行
                    command_text = extract_pet_command(events, self._wake_prefixes())
                    if command_text is not None:
                        started = time.monotonic()
                        reply, actions = await self._ask_astrbot(
                            command_text,
                            pet_env=extract_pet_env(messages, include_cua=cua_on),
                            as_command=True,
                        )
                        took = time.monotonic() - started
                        tags = [t for t, _ in events][:6]
                        if self.log_content:
                            logger.info(
                                f"[coopanion-bridge] asked astrbot ({took:.1f}s) events={tags} "
                                f"command={command_text[:80]!r} -> {reply[:120]!r} "
                                f"actions={action_names(actions)}"
                            )
                        else:
                            logger.info(
                                f"[coopanion-bridge] asked astrbot ({took:.1f}s) events={tags} "
                                f"command_chars={len(command_text)} reply_chars={len(reply)} "
                                f"actions={action_names(actions)}"
                            )
                        if not reply.strip() and not actions and not (getattr(self, "_turn_images", None) or []):
                            self._reset_pet_turn()
                            action = self._tool_action("end_turn", {})
                            self._remember_frame(frame_key, action)
                            return action
                        action = await self._start_pet_turn(actions, reply)
                        self._remember_frame(frame_key, action)
                        return action
                if not prompt.strip():
                    logger.info(
                        f"[coopanion-bridge] frame without usable events ({[t for t, _ in events][:6]}) -> end_turn"
                    )
                    self._reset_pet_turn()
                    action = self._tool_action("end_turn", {})
                    self._remember_frame(frame_key, action)
                    return action
                started = time.monotonic()
                if attachments:
                    reply, actions = await self._ask_astrbot(
                        prompt,
                        pet_env=extract_pet_env(messages, include_cua=cua_on),
                        attachments=attachments,
                    )
                else:
                    reply, actions = await self._ask_astrbot(
                        prompt, pet_env=extract_pet_env(messages, include_cua=cua_on)
                    )
                took = time.monotonic() - started
                if self.log_content:
                    logger.info(
                        f"[coopanion-bridge] asked astrbot ({took:.1f}s) "
                        f"events={[t for t, _ in events][:6]} prompt={prompt[:80]!r} -> {reply[:120]!r} "
                        f"actions={action_names(actions)} attachments={len(attachments)}"
                    )
                else:
                    logger.info(
                        f"[coopanion-bridge] asked astrbot ({took:.1f}s) "
                        f"events={[t for t, _ in events][:6]} prompt_chars={len(prompt)} "
                        f"reply_chars={len(reply)} actions={action_names(actions)} "
                        f"attachments={len(attachments)}"
                    )
                if not reply.strip() and not actions and not (getattr(self, "_turn_images", None) or []):
                    self._reset_pet_turn()
                    action = self._tool_action("end_turn", {})
                    self._remember_frame(frame_key, action)
                    return action
                action = await self._start_pet_turn(actions, reply)
                self._remember_frame(frame_key, action)
                return action
            # 可能是上一轮 AstrBot 让桌宠做的动作的回执：继续发下一个动作
            if call_id and self._pet_queue and call_id == self._pet_last_call_id:
                if isinstance(call_name, str) and call_name.startswith("pet_cua_"):
                    # 电脑操作是桌宠真正执行的：把它的真实结果（文字 + 可能有的截图）
                    # 当成新的 AstrBot 回合送回去，让模型看着结果决定下一步
                    return await self._continue_after_cua(messages, last, call_name, cua_on)
                if call_name == "pet_see_self":
                    # 「看自己」也是桌宠真正拍的：把回执文字 + 自己此刻的图片
                    # 当成新的 AstrBot 回合送回去，让模型真的看到自己的样子
                    return await self._continue_after_see_self(messages, last, cua_on)
                nxt = self._advance_pet_queue()
                logger.info(
                    f"[coopanion-bridge] receipt from {call_name!r} -> next {nxt.get('name')!r}"
                )
                return nxt
            if call_name == "end_turn":
                self._reset_pet_turn()
                return {"kind": "text", "text": ""}
            logger.info(f"[coopanion-bridge] tool result from {call_name!r} -> end_turn")
            self._reset_pet_turn()
            return self._tool_action("end_turn", {})

        if role == "user":
            # [设置变化]、[启动引导] 之类的内部提示随 user 消息一起送来
            notice = build_notice_prompt(content_text(last.get("content")))
            if not notice:
                logger.info("[coopanion-bridge] user message without pet notice -> end_turn")
                self._reset_pet_turn()
                return self._tool_action("end_turn", {})
            started = time.monotonic()
            reply, actions = await self._ask_astrbot(
                notice, pet_env=extract_pet_env(messages, include_cua=cua_on)
            )
            took = time.monotonic() - started
            if self.log_content:
                logger.info(
                    f"[coopanion-bridge] notice asked astrbot ({took:.1f}s) "
                    f"prompt={notice[:80]!r} -> {reply[:120]!r} "
                    f"actions={action_names(actions)}"
                )
            else:
                logger.info(
                    f"[coopanion-bridge] notice asked astrbot ({took:.1f}s) "
                    f"prompt_chars={len(notice)} reply_chars={len(reply)} "
                    f"actions={action_names(actions)}"
                )
            if not reply.strip() and not actions and not (getattr(self, "_turn_images", None) or []):
                self._reset_pet_turn()
                return self._tool_action("end_turn", {})
            return await self._start_pet_turn(actions, reply)

        logger.info(f"[coopanion-bridge] last message role={role!r} -> silent stop")
        return {"kind": "text", "text": ""}

    async def _continue_after_cua(self, messages, last, call_name: str, cua_on: bool) -> dict:
        """桌宠执行完一次电脑操作：读回执文字，取回附带的截图，开一轮新的 AstrBot 回合。"""
        raw = content_text(last.get("content"))
        result_text, refs = split_blob_refs(raw)
        attachments = []
        failed = 0
        if refs:
            attachments, failed = await self._fetch_attachments(refs)
        n_img = sum(1 for a in attachments if a.get("kind") == "image")
        note = build_attachment_note(n_img, 0, failed) if (attachments or failed) else ""
        try:
            arguments_text = json.dumps(self._pet_last_arguments or {}, ensure_ascii=False)
        except Exception:
            arguments_text = "{}"
        prompt = build_cua_result_prompt(call_name, arguments_text, result_text, note)
        self._reset_pet_turn()
        started = time.monotonic()
        env = extract_pet_env(messages, include_cua=cua_on)
        if attachments:
            reply, actions = await self._ask_astrbot(prompt, pet_env=env, attachments=attachments)
        else:
            reply, actions = await self._ask_astrbot(prompt, pet_env=env)
        took = time.monotonic() - started
        if self.log_content:
            logger.info(
                f"[coopanion-bridge] cua result {call_name!r} asked astrbot ({took:.1f}s) "
                f"result={result_text[:80]!r} -> {reply[:120]!r} actions={action_names(actions)} "
                f"attachments={len(attachments)}"
            )
        else:
            logger.info(
                f"[coopanion-bridge] cua result {call_name!r} asked astrbot ({took:.1f}s) "
                f"result_chars={len(result_text)} reply_chars={len(reply)} "
                f"actions={action_names(actions)} attachments={len(attachments)}"
            )
        if not reply.strip() and not actions and not (getattr(self, "_turn_images", None) or []):
            self._reset_pet_turn()
            return self._tool_action("end_turn", {})
        return await self._start_pet_turn(actions, reply)

    async def _continue_after_see_self(self, messages, last, cua_on: bool) -> dict:
        """桌宠拍完了「自己此刻的样子」：读回执文字，取回图片，开一轮新的 AstrBot 回合。"""
        raw = content_text(last.get("content"))
        result_text, refs = split_blob_refs(raw)
        attachments = []
        failed = 0
        if refs:
            attachments, failed = await self._fetch_attachments(refs)
        n_img = sum(1 for a in attachments if a.get("kind") == "image")
        prompt = build_see_self_result_prompt(result_text, n_img, failed)
        self._reset_pet_turn()
        started = time.monotonic()
        env = extract_pet_env(messages, include_cua=cua_on)
        if attachments:
            reply, actions = await self._ask_astrbot(prompt, pet_env=env, attachments=attachments)
        else:
            reply, actions = await self._ask_astrbot(prompt, pet_env=env)
        took = time.monotonic() - started
        if self.log_content:
            logger.info(
                f"[coopanion-bridge] see_self result asked astrbot ({took:.1f}s) "
                f"result={result_text[:80]!r} -> {reply[:120]!r} actions={action_names(actions)} "
                f"attachments={len(attachments)}"
            )
        else:
            logger.info(
                f"[coopanion-bridge] see_self result asked astrbot ({took:.1f}s) "
                f"result_chars={len(result_text)} reply_chars={len(reply)} "
                f"actions={action_names(actions)} attachments={len(attachments)}"
            )
        if not reply.strip() and not actions and not (getattr(self, "_turn_images", None) or []):
            self._reset_pet_turn()
            return self._tool_action("end_turn", {})
        return await self._start_pet_turn(actions, reply)

    @staticmethod
    def _tool_action(name: str, arguments: dict) -> dict:
        return {"kind": "tool", "name": name, "arguments": arguments}

    # ---------- AstrBot: 合成私聊事件并等回复 ----------
    def _build_event(self, text: str, attachments=None, as_command: bool = False):
        owner = self.owner_id
        if not owner:
            raise RuntimeError("owner_id is not configured in the AstrBot plugin settings")
        platform_id = self.platform_id
        if not platform_id:
            raise RuntimeError("platform_id is not configured and no unique aiocqhttp platform was found")
        platform = self.context.get_platform_inst(platform_id)
        if platform is None:
            raise RuntimeError(f"platform {platform_id!r} not found")
        meta = platform.meta()
        self_id = self.self_id or owner
        now = int(time.time())
        payload = {
            "time": now,
            "self_id": self_id,
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": int(now * 1000) % 2147483647,
            "user_id": int(owner) if owner.isdigit() else owner,
            "message": [{"type": "text", "data": {"text": text}}],
            "raw_message": text,
            "font": 0,
            "sender": {
                "user_id": int(owner) if owner.isdigit() else owner,
                "nickname": self.owner_nickname,
                "sex": "unknown",
                "age": 0,
            },
        }
        try:
            from aiocqhttp import Event

            raw_event = Event.from_payload(payload)
        except Exception:
            raw_event = payload

        message = AstrBotMessage()
        message.type = MessageType.FRIEND_MESSAGE
        message.self_id = str(self_id)
        message.session_id = owner
        message.message_id = f"coopanion-{uuid.uuid4().hex[:16]}"
        message.sender = MessageMember(user_id=owner, nickname=self.owner_nickname)
        message.message = [Plain(text)]
        for att in attachments or []:
            kind = att.get("kind") if isinstance(att, dict) else ""
            path = att.get("path") if isinstance(att, dict) else ""
            if not path:
                continue
            try:
                if kind == "image":
                    message.message.append(Image.fromFileSystem(path))
                elif kind == "audio":
                    message.message.append(Record.fromFileSystem(path))
            except Exception as exc:
                logger.warning(f"[coopanion-bridge] cannot attach {kind}: {exc!r}")
        message.message_str = text
        message.raw_message = raw_event
        message.timestamp = now

        try:
            client = platform.get_client() if hasattr(platform, "get_client") else None
        except Exception:
            client = None
        event = BridgeEvent(text, message, meta, owner, wake=not as_command, bot=client)
        return event

    async def _ask_astrbot(self, text: str, pet_env: str = "", attachments=None, as_command: bool = False):
        """把一条合成私聊事件交给 AstrBot 管线，返回 (回复文本, AstrBot 叫桌宠做的动作列表)。

        attachments 是本轮下载到本机的图片/语音文件；无论结果如何，这一轮结束后都会删掉。
        as_command=True 用于 "/help" 这类 AstrBot 指令：事件不预置唤醒状态，
        由 AstrBot 自己的唤醒前缀检查去匹配，再交给指令过滤器执行。
        """
        try:
            async with self._turn_lock:
                self._turn_images = []
                try:
                    if as_command:
                        event = self._build_event(text, attachments, as_command=True)
                    elif attachments:
                        event = self._build_event(text, attachments)
                    else:
                        event = self._build_event(text)
                except Exception as exc:
                    logger.error(f"[coopanion-bridge] cannot build event: {exc!r}", exc_info=True)
                    return "", []
                event.pet_env = pet_env or ""
                event.pet_tool_names = [
                    n
                    for n in (getattr(self, "_pet_tool_names", None) or [])
                    if n in PET_CUA_TOOL_SCHEMAS or n == "pet_see_self"
                ]
                try:
                    await self.context.get_event_queue().put(event)
                except Exception as exc:
                    logger.error(f"[coopanion-bridge] cannot enqueue event: {exc!r}", exc_info=True)
                    return "", []

                timeout = self.timeout_seconds
                deadline = time.monotonic() + timeout
                while not getattr(event.trace, "_finished", False):
                    if time.monotonic() >= deadline:
                        logger.warning(
                            f"[coopanion-bridge] astrbot pipeline timed out after {timeout:.0f}s "
                            f"(captured_chars={len(''.join(event.bridge_parts))})"
                        )
                        self._turn_images = list(getattr(event, "bridge_images", []) or [])
                        return self.timeout_reply, list(event.pet_tool_calls)
                    await asyncio.sleep(0.05)
                # 给分段回复的最后一个回调一点收尾时间
                await asyncio.sleep(0.05)
                reply = strip_leaked_protocol_tags("".join(event.bridge_parts).strip())
                # 这一轮 AstrBot 发回来的图片（生图结果等）：交给 _start_pet_turn 转存并附在 pet_say 上
                self._turn_images = list(getattr(event, "bridge_images", []) or [])
                return reply, list(event.pet_tool_calls)
        finally:
            self._discard_attachments(attachments)

    # ---------- HTTP: 把动作编码成 OpenAI chat completion ----------
    async def _encode_action(self, request, action, stream: bool, model: str):
        cid = "chatcmpl-" + uuid.uuid4().hex
        created = int(time.time())
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        if action.get("kind") == "tool":
            call_id = "call_" + uuid.uuid4().hex[:24]
            self._pet_last_call_id = call_id
            self._pet_last_name = action.get("name")
            self._pet_last_arguments = dict(action.get("arguments") or {})
            arguments = json.dumps(action.get("arguments") or {}, ensure_ascii=False)
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": action["name"], "arguments": arguments},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": action.get("text") or ""}
            finish = "stop"

        if not stream:
            return web.json_response(
                {
                    "id": cid,
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": finish}
                    ],
                    "usage": usage,
                }
            )

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)

        def chunk(delta: dict, finish_reason) -> dict:
            return {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }

        async def send(obj: dict):
            await resp.write(
                ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
            )

        if action.get("kind") == "tool":
            tc = {
                "index": 0,
                "id": call_id,
                "type": "function",
                "function": {"name": action["name"], "arguments": arguments},
            }
            await send(chunk({"role": "assistant", "content": None, "tool_calls": [tc]}, None))
            await send(chunk({}, finish))
            await send(
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [],
                    "usage": usage,
                }
            )
        else:
            text = action.get("text") or ""
            if text:
                await send(chunk({"role": "assistant", "content": text}, None))
            await send(chunk({"role": "assistant", "content": ""} if not text else {}, finish))
            await send(
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [],
                    "usage": usage,
                }
            )
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp
