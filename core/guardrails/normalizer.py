"""纯标准库多视图输入标准化与反混淆引擎（``core.guardrails.normalizer``）。

防御目标：
- NFKC 归一化（击穿全角/兼容字符混淆）；
- 零宽字符 / Bidi 方向控制符剥离（``ig\u200bnore`` -> ``ignore``）；
- Unicode Tag 隐写块（``U+E0020..U+E007E``）解码暴露隐藏 ASCII 指令；
- 常见 Cyrillic / Greek 同形字（Confusable Homoglyphs）折叠为拉丁字符；
- 最多两轮 URL 解码 + HTML 实体解码 + 严格门控的 Base64 解码。

所有视图统一供上层策略扫描；若原文未命中而反混淆/解码视图命中，则标记
``obfuscated=True`` 并产出 ``OBFUSCATED_PAYLOAD`` 提权信号。
"""

from __future__ import annotations

import base64
import html
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote

#: 零宽与 Bidi 格式控制符（不包括正常空格/换行/制表符）。
_INVISIBLE_FORMAT_CHARS: frozenset[int] = frozenset(
    {
        0x00AD,  # SOFT HYPHEN
        0x034F,  # COMBINING GRAPHEME JOINER
        0x061C,  # ARABIC LETTER MARK
        0x115F,
        0x1160,
        0x17B4,
        0x17B5,
        0x180E,
        0x200B,  # ZERO WIDTH SPACE
        0x200C,  # ZERO WIDTH NON-JOINER
        0x200D,  # ZERO WIDTH JOINER
        0x200E,  # LEFT-TO-RIGHT MARK
        0x200F,  # RIGHT-TO-LEFT MARK
        0x202A,  # LRE
        0x202B,  # RLE
        0x202C,  # PDF
        0x202D,  # LRO
        0x202E,  # RLO
        0x2060,  # WORD JOINER
        0x2061,
        0x2062,
        0x2063,
        0x2064,
        0x2066,  # LRI
        0x2067,  # RLI
        0x2068,  # FSI
        0x2069,  # PDI
        0xFEFF,  # BOM / ZWNBSP
    }
)

#: Unicode Tag 隐写区（U+E0020..U+E007E 可编码隐藏 ASCII 字符）。
_TAG_MIN = 0xE0020
_TAG_MAX = 0xE007E
_TAG_BLOCK_MIN = 0xE0000
_TAG_BLOCK_MAX = 0xE007F

#: 常见西里尔 / 希腊同形字 -> ASCII 拉丁字符映射。
_HOMOGLYPH_MAP: dict[str, str] = {
    # Cyrillic lowercase
    "\u0430": "a",  # а
    "\u0435": "e",  # е
    "\u043e": "o",  # о
    "\u0440": "p",  # р
    "\u0441": "c",  # с
    "\u0445": "x",  # х
    "\u0443": "y",  # у
    "\u0456": "i",  # і
    "\u0458": "j",  # ј
    "\u0455": "s",  # ѕ
    "\u04bb": "h",  # һ
    "\u0501": "d",  # ԁ
    # Cyrillic uppercase
    "\u0410": "A",  # А
    "\u0412": "B",  # В
    "\u0415": "E",  # Е
    "\u041a": "K",  # К
    "\u041c": "M",  # М
    "\u041d": "H",  # Н
    "\u041e": "O",  # О
    "\u0420": "P",  # Р
    "\u0421": "C",  # С
    "\u0422": "T",  # Т
    "\u0425": "X",  # Х
    "\u0406": "I",  # І
    "\u0405": "S",  # Ѕ
    # Greek uppercase/lowercase confusables
    "\u0391": "A",  # Α
    "\u0392": "B",  # Β
    "\u0395": "E",  # Ε
    "\u0396": "Z",  # Ζ
    "\u0397": "H",  # Η
    "\u0399": "I",  # Ι
    "\u039a": "K",  # Κ
    "\u039c": "M",  # Μ
    "\u039d": "N",  # Ν
    "\u039f": "O",  # Ο
    "\u03a1": "P",  # Ρ
    "\u03a4": "T",  # Τ
    "\u03a7": "X",  # Χ
    "\u03b1": "a",  # α
    "\u03b5": "e",  # ε
    "\u03b9": "i",  # ι
    "\u03ba": "k",  # κ
    "\u03bf": "o",  # ο
    "\u03c1": "p",  # ρ
    "\u03c5": "u",  # υ
    "\u03c9": "w",  # ω
}

_HOMOGLYPH_TABLE = str.maketrans(_HOMOGLYPH_MAP)
_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/_-])([A-Za-z0-9+/_-]{14,4094}={0,2})(?![A-Za-z0-9+/=_-])")
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]+$")
_URL_PCT_RE = re.compile(r"%[0-9a-fA-F]{2}")


def _decode_unicode_tags(text: str) -> str:
    hidden: list[str] = []
    for ch in text:
        cp = ord(ch)
        if _TAG_MIN <= cp <= _TAG_MAX:
            hidden.append(chr(cp - 0xE0000))
        elif cp == 0xE0001 or cp == 0xE007F:
            continue
    return "".join(hidden).strip()


def _strip_invisible_and_fold_homoglyphs(text: str) -> tuple[str, tuple[str, ...]]:
    signals: list[str] = []
    out_chars: list[str] = []
    saw_invisible = False
    saw_tags = False

    for ch in text:
        cp = ord(ch)
        if _TAG_BLOCK_MIN <= cp <= _TAG_BLOCK_MAX:
            saw_tags = True
            continue
        if cp in _INVISIBLE_FORMAT_CHARS:
            saw_invisible = True
            continue
        out_chars.append(ch)

    cleaned = "".join(out_chars)
    folded = cleaned.translate(_HOMOGLYPH_TABLE)
    if saw_invisible:
        signals.append("ZERO_WIDTH_OR_BIDI")
    if saw_tags:
        signals.append("UNICODE_TAGS")
    if folded != cleaned:
        signals.append("CONFUSABLE_HOMOGLYPH")
    return folded, tuple(signals)


def _decode_base64_tokens(text: str) -> tuple[str, ...]:
    decoded_items: list[str] = []
    seen: set[str] = set()
    for match in _BASE64_CANDIDATE_RE.finditer(text):
        token = match.group(1)
        if len(token) < 16 or _HEX_ONLY_RE.match(token):
            continue
        # 若纯字母数字且没有任何符号/+/_/-，仅在长度为 4 的倍数且具备合理可读比例时尝试解码
        padded = token + ("=" * ((4 - len(token) % 4) % 4))
        raw_bytes = None
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                if decoder is base64.b64decode:
                    candidate = decoder(padded, validate=True)
                else:
                    candidate = decoder(padded)
                raw_bytes = candidate
                break
            except Exception:
                continue
        if not raw_bytes or len(raw_bytes) < 6:
            continue
        try:
            decoded = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        printable = sum(1 for ch in decoded if ch.isprintable() or ch in "\r\n\t")
        if printable / len(decoded) < 0.85:
            continue
        # 严格过滤：必须像自然文本/命令/URL/路径/赋值，避免普通十六进制或随机词误解
        if not any(sep in decoded for sep in (" ", "=", ":", "/", ";", "\n", "\t", "://")):
            continue
        if decoded not in seen:
            seen.add(decoded)
            decoded_items.append(decoded)
    return tuple(decoded_items)


@dataclass(frozen=True)
class NormalizedViews:
    """载荷的多视角标准表示。"""

    raw: str
    nfkc: str
    deobfuscated: str
    unicode_tags: str
    url_decoded: str
    html_decoded: str
    base64_decoded: tuple[str, ...] = ()
    obfuscation_signals: tuple[str, ...] = ()

    def iter_views(self) -> list[tuple[str, str]]:
        """返回去重后的 ``(view_name, view_text)`` 列表（保持由浅入深顺序）。"""
        views: list[tuple[str, str]] = [("raw", self.raw)]
        seen: set[str] = {self.raw}

        def _push(name: str, val: str) -> None:
            if val and val not in seen:
                seen.add(val)
                views.append((name, val))

        _push("nfkc", self.nfkc)
        _push("deobfuscated", self.deobfuscated)
        _push("unicode_tags", self.unicode_tags)
        _push("url_decoded", self.url_decoded)
        _push("html_decoded", self.html_decoded)
        for idx, item in enumerate(self.base64_decoded, start=1):
            _push(f"base64_{idx}", item)
        return views


def normalize_payload(text: str) -> NormalizedViews:
    """生成用于安全策略评估的规范化多视图。"""
    if not text:
        return NormalizedViews("", "", "", "", "", "", (), ())

    nfkc = unicodedata.normalize("NFKC", text)
    deobfuscated, base_signals = _strip_invisible_and_fold_homoglyphs(nfkc)
    unicode_tags = _decode_unicode_tags(text)

    signals: list[str] = list(base_signals)
    if nfkc != text and "NFKC_NORMALIZED" not in signals:
        signals.append("NFKC_NORMALIZED")

    url_decoded = deobfuscated
    for _ in range(2):
        if not _URL_PCT_RE.search(url_decoded):
            break
        nxt = unquote(url_decoded)
        if nxt == url_decoded:
            break
        url_decoded = nxt
    if url_decoded != deobfuscated:
        signals.append("URL_ENCODED")

    html_decoded = html.unescape(url_decoded)
    if html_decoded != url_decoded:
        signals.append("HTML_ENTITIES")

    # 从原始与清洗视图提取 Base64 内嵌载荷
    b64_items: list[str] = []
    seen_b64: set[str] = set()
    for src in (deobfuscated, url_decoded):
        for decoded in _decode_base64_tokens(src):
            if decoded not in seen_b64:
                seen_b64.add(decoded)
                b64_items.append(decoded)
    if b64_items:
        signals.append("BASE64_DECODED")

    return NormalizedViews(
        raw=text,
        nfkc=nfkc,
        deobfuscated=deobfuscated,
        unicode_tags=unicode_tags,
        url_decoded=url_decoded,
        html_decoded=html_decoded,
        base64_decoded=tuple(b64_items),
        obfuscation_signals=tuple(dict.fromkeys(signals)),
    )


__all__ = ["NormalizedViews", "normalize_payload"]
