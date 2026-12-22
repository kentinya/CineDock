"""从消息与文件名提取字幕、音轨、片源和编码信息，补全 AI 识别结果。"""
from __future__ import annotations

import re
from typing import Any


SUBTITLE_LANGS = ("chs", "cht", "eng", "jpn", "kor")
SUBTITLE_FORMATS = ("embedded", "external", "hardsub")
AUDIO_LANGS = ("mandarin", "cantonese", "english", "japanese", "korean")
HDR_FORMATS = ("hdr10", "hdr10plus", "dolby_vision", "hlg")
SOURCES = ("remux", "bluray", "web-dl", "webrip", "hdtv", "dvd")
CODECS = ("h265", "h264", "av1")
PACKAGING = ("single", "batch", "season", "complete")
HDR_PREFERENCES = ("any", "prefer", "avoid")

LABELS = {
    "chs": "简体中字", "cht": "繁体中字", "eng": "英字", "jpn": "日字", "kor": "韩字",
    "embedded": "内封字幕", "external": "外挂字幕", "hardsub": "内嵌字幕",
    "mandarin": "国语", "cantonese": "粤语", "english": "英语", "japanese": "日语", "korean": "韩语",
    "hdr10": "HDR10", "hdr10plus": "HDR10+", "dolby_vision": "杜比视界", "hlg": "HLG",
    "remux": "Remux", "bluray": "蓝光", "web-dl": "WEB-DL", "webrip": "WEBRip", "hdtv": "HDTV", "dvd": "DVD",
    "h265": "H.265", "h264": "H.264", "av1": "AV1",
    "single": "单集", "batch": "多集合集", "season": "整季", "complete": "全集",
}

SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "subtitles": {"type": "array", "items": {"type": "string", "enum": list(SUBTITLE_LANGS)}},
        "subtitle_formats": {"type": "array", "items": {"type": "string", "enum": list(SUBTITLE_FORMATS)}},
        "audio": {"type": "array", "items": {"type": "string", "enum": list(AUDIO_LANGS)}},
        "hdr": {"type": "array", "items": {"type": "string", "enum": list(HDR_FORMATS)}},
        "source": {"type": ["string", "null"], "enum": [*SOURCES, None]},
        "codec": {"type": ["string", "null"], "enum": [*CODECS, None]},
        "packaging": {"type": ["string", "null"], "enum": [*PACKAGING, None]},
        "group": {"type": ["string", "null"]},
    },
    "required": ["subtitles", "subtitle_formats", "audio", "hdr", "source", "codec", "packaging", "group"],
}
_LISTS = {"subtitles": SUBTITLE_LANGS, "subtitle_formats": SUBTITLE_FORMATS, "audio": AUDIO_LANGS, "hdr": HDR_FORMATS}
_ONE_OF = {"source": SOURCES, "codec": CODECS, "packaging": PACKAGING}

PROMPT_FIELDS = (
    "release(发布版本信息对象：subtitles 字幕语言数组 chs简体/cht繁体/eng/jpn/kor，"
    "subtitle_formats 字幕形式数组 embedded内封/external外挂/hardsub内嵌硬字幕（可同时有内封和外挂），"
    "audio 音轨语言数组 mandarin国语/cantonese粤语/english/japanese/korean，hdr 数组 hdr10/hdr10plus/dolby_vision/hlg，"
    "source 片源 remux/bluray/web-dl/webrip/hdtv/dvd，codec h265/h264/av1，"
    "packaging 打包形式 single单集/batch多集合集/season整季/complete全集完结，group 发布组或字幕组；"
    "消息没写的项：数组字段给 []，source/codec/packaging/group 给 null)"
)


def empty() -> dict[str, Any]:
    return {"subtitles": [], "subtitle_formats": [], "audio": [], "hdr": [], "source": None,
            "codec": None, "packaging": None, "group": None}


def validate(value: Any, label: str = "release") -> dict[str, Any]:
    """校验并补齐为完整结构；未知字段、非法枚举值都拒绝。"""
    if not isinstance(value, dict) or set(value) - set(SCHEMA["properties"]):
        raise ValueError(f"{label} 必须是只含 {'/'.join(SCHEMA['properties'])} 的对象")
    out = empty()
    for key, allowed in _LISTS.items():
        items = value.get(key, [])
        if type(items) is not list or any(item not in allowed for item in items) or len(set(items)) != len(items):
            raise ValueError(f"{label}.{key} 只能包含 {'、'.join(allowed)}，且不能重复")
        out[key] = list(items)
    for key, allowed in _ONE_OF.items():
        item = value.get(key)
        if item is not None and item not in allowed:
            raise ValueError(f"{label}.{key} 只能是 {'、'.join(allowed)}")
        out[key] = item
    group = value.get("group")
    if group is not None and (type(group) is not str or len(group) > 100):
        raise ValueError(f"{label}.group 必须是不超过 100 字的字符串")
    out["group"] = group.strip() or None if group else None
    return out


# --------------------------------------------------------------------------- #
# 规则抽取：只认明确的标记
# --------------------------------------------------------------------------- #
_TOKEN = r"(?<![A-Za-z0-9])(?:{})(?![A-Za-z0-9])"
_RULES: list[tuple[str, str, re.Pattern]] = [
    ("subtitles", "chs", re.compile(r"简繁|简中|简体|中字|中文字幕|简日|简英|中英(?:双|字)|双语字幕")),
    ("subtitles", "cht", re.compile(r"简繁|繁中|繁体|繁體|繁日|繁英")),
    ("subtitles", "eng", re.compile(r"中英(?:双|字)|简英|繁英|英字|英文字幕|双语字幕")),
    ("subtitle_formats", "embedded", re.compile(r"内封")),
    ("subtitle_formats", "external", re.compile(r"外挂")),
    ("subtitle_formats", "hardsub", re.compile(r"内嵌|硬字幕")),
    ("audio", "mandarin", re.compile(r"国语|國語|国配|普通话|国粤|國粵")),
    ("audio", "cantonese", re.compile(r"粤语|粵語|粤配|国粤|國粵")),
    ("audio", "english", re.compile(r"英语音轨|英配|英语原声")),
    ("audio", "japanese", re.compile(r"日语|日配|日语原声")),
    ("audio", "korean", re.compile(r"韩语|韓語")),
    ("hdr", "hdr10plus", re.compile(_TOKEN.format(r"HDR10\+|HDR10Plus"), re.I)),
    ("hdr", "hdr10", re.compile(_TOKEN.format(r"HDR10(?!\+)|HDR(?!10)"), re.I)),
    ("hdr", "dolby_vision", re.compile(_TOKEN.format(r"DV|DoVi|Dolby[ .]?Vision") + r"|杜比视界", re.I)),
    ("hdr", "hlg", re.compile(_TOKEN.format(r"HLG"), re.I)),
]
_SINGLE: list[tuple[str, str, re.Pattern]] = [
    ("source", "remux", re.compile(_TOKEN.format(r"REMUX"), re.I)),
    ("source", "bluray", re.compile(_TOKEN.format(r"Blu-?Ray|BDRip|BD") + r"|蓝光|原盘", re.I)),
    ("source", "web-dl", re.compile(_TOKEN.format(r"WEB-?DL"), re.I)),
    ("source", "webrip", re.compile(_TOKEN.format(r"WEB-?Rip"), re.I)),
    ("source", "hdtv", re.compile(_TOKEN.format(r"HDTV"), re.I)),
    ("source", "dvd", re.compile(_TOKEN.format(r"DVD(?:Rip)?"), re.I)),
    ("codec", "h265", re.compile(_TOKEN.format(r"H\.?265|HEVC|x265"), re.I)),
    ("codec", "h264", re.compile(_TOKEN.format(r"H\.?264|AVC|x264"), re.I)),
    ("codec", "av1", re.compile(_TOKEN.format(r"AV1"), re.I)),
    ("packaging", "complete", re.compile(r"全集|完结|全\s*\d+\s*集")),
    ("packaging", "season", re.compile(r"整季|全季")),
    ("packaging", "batch", re.compile(r"合集|打包")),
]


def from_text(text: str | None) -> dict[str, Any]:
    value = empty()
    content = text or ""
    for key, item, pattern in _RULES:
        if item not in value[key] and pattern.search(content):
            value[key].append(item)
    for key, item, pattern in _SINGLE:
        if value[key] is None and pattern.search(content):
            value[key] = item
    return value


def fill(primary: dict | None, fallback: dict) -> dict[str, Any]:
    """LLM 结果为主，规则只补 LLM 留空的项。"""
    value = dict(primary or empty())
    for key in SCHEMA["properties"]:
        if not value.get(key) and fallback.get(key):
            value[key] = fallback[key]
    return value


def describe(value: dict | None) -> list[str]:
    """展示用的中文标签，如 ["简体中字", "内封字幕", "国语", "杜比视界", "WEB-DL"]。"""
    value = value or {}
    out = [LABELS[item] for key in ("subtitles", "subtitle_formats", "audio", "hdr") for item in value.get(key) or []]
    out += [LABELS[value[key]] for key in ("source", "codec", "packaging") if value.get(key)]
    return out


# --------------------------------------------------------------------------- #
# 用户偏好与版本比较
# --------------------------------------------------------------------------- #
DEFAULT_PREFERENCES: dict[str, Any] = {"prefer_subtitles": ["chs", "cht"], "prefer_audio": [], "hdr": "any",
                                       "prefer_sources": []}


def size_bytes(value: Any) -> int | None:
    """把 '1.46 GB' / '800 MB' / 字节数换算成字节；无法识别返回 None。"""
    if value in (None, ""):
        return None
    if type(value) in (int, float):
        return int(value)
    match = re.match(r"\s*([0-9.]+)\s*(TB|GB|MB|KB|T|G|M|K|B)?", str(value), re.I)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    unit = (match.group(2) or "B").upper().rstrip("B") or "B"
    return int(number * {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[unit])
