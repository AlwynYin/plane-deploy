"""Conversion between Slack mrkdwn and the HTML Plane stores for comments and
descriptions. Stdlib only; deliberately small and lossy at the edges (tables,
images) rather than clever."""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Callable

# Slack user id -> (display name, Plane user id or None)
SlackMentions = dict[str, tuple[str, str | None]]

_ANGLE = re.compile(r"<([^<>\s][^<>]*)>")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]*?\S)\*(?![\w*])")
_ITALIC = re.compile(r"(?<![\w_])_(?=\S)([^_\n]*?\S)_(?![\w_])")
_STRIKE = re.compile(r"(?<![\w~])~(?=\S)([^~\n]*?\S)~(?![\w~])")
_BARE_URL = re.compile(r"https?://[^\s<>\x00]+")
_BULLET = re.compile(r"^\s*(?:[•◦▪\-\*])\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_QUOTE = re.compile(r"^\s*(?:&gt;|>)\s?(.*)$")
_SAFE_SCHEMES = ("http://", "https://", "mailto:")


def _esc(text: str) -> str:
    """Slack already escapes & < >; normalise so we never double-escape."""
    return html.escape(html.unescape(text), quote=False)


def mention_html(plane_user_id: str) -> str:
    return (
        f'<mention-component entity_name="user_mention" entity_identifier="{html.escape(plane_user_id)}">'
        "</mention-component>"
    )


def _angle_to_html(body: str, mentions: SlackMentions) -> str:
    target, _, label = body.partition("|")
    if target.startswith("@"):
        name, plane_id = mentions.get(target[1:], (label or target[1:], None))
        return mention_html(plane_id) if plane_id else "@" + _esc(name)
    if target.startswith("#"):
        return "#" + _esc(label or target[1:])
    if target.startswith("!"):
        if target.startswith("!subteam"):
            return _esc(label or "@group")
        if target.startswith("!date"):
            return _esc(label or "")
        return "@" + _esc(target[1:].split("^")[0])
    if target.lower().startswith(_SAFE_SCHEMES):
        href = html.escape(html.unescape(target), quote=True)
        text = _esc(label) if label else _esc(target.removeprefix("mailto:"))
        return f'<a href="{href}">{text}</a>'
    return _esc("<" + body + ">")


def _inline(text: str, mentions: SlackMentions) -> str:
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    def bare_url(m: re.Match) -> str:
        url = m.group(0)
        tail = ""
        while url and (url[-1] in ".,;:!?'\"" or (url[-1] == ")" and url.count("(") < url.count(")"))):
            url, tail = url[:-1], url[-1] + tail
        href = html.escape(html.unescape(url), quote=True)
        return keep(f'<a href="{href}">{_esc(url)}</a>') + tail

    text = _INLINE_CODE.sub(lambda m: keep("<code>" + _esc(m.group(1)) + "</code>"), text)
    text = _ANGLE.sub(lambda m: keep(_angle_to_html(m.group(1), mentions)), text)
    text = _BARE_URL.sub(bare_url, text)  # typed into a modal; Slack wraps URLs in messages itself
    text = _esc(text)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(r"<em>\1</em>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], text)


def _blocks(text: str, mentions: SlackMentions) -> list[str]:
    out: list[str] = []
    para: list[str] = []
    listing: tuple[str, list[str]] | None = None
    quote: list[str] = []

    def flush() -> None:
        nonlocal listing
        if para:
            out.append("<p>" + "<br>".join(para) + "</p>")
            para.clear()
        if listing:
            tag, items = listing
            out.append(f"<{tag}>" + "".join(f"<li><p>{i}</p></li>" for i in items) + f"</{tag}>")
            listing = None
        if quote:
            out.append("<blockquote><p>" + "<br>".join(quote) + "</p></blockquote>")
            quote.clear()

    for line in text.split("\n"):
        if not line.strip():
            flush()
            continue
        for pattern, tag in ((_BULLET, "ul"), (_NUMBERED, "ol")):
            m = pattern.match(line)
            if m:
                if para or quote or (listing and listing[0] != tag):
                    flush()
                if listing is None:
                    listing = (tag, [])
                listing[1].append(_inline(m.group(1), mentions))
                break
        else:
            m = _QUOTE.match(line)
            if m:
                if para or listing:
                    flush()
                quote.append(_inline(m.group(1), mentions))
            else:
                if listing or quote:
                    flush()
                para.append(_inline(line.strip(), mentions))
    flush()
    return out


def mrkdwn_to_html(text: str, mentions: SlackMentions | None = None) -> str:
    """Slack message text -> HTML that Plane's sanitizer accepts."""
    mentions = mentions or {}
    parts: list[str] = []
    for i, segment in enumerate((text or "").split("```")):
        if i % 2 == 1:
            code = segment.strip("\n")
            if code:
                parts.append("<pre><code>" + _esc(code) + "</code></pre>")
        else:
            parts.extend(_blocks(segment, mentions))
    return "".join(parts) or "<p></p>"


def slack_text_to_plain(text: str, mentions: SlackMentions | None = None) -> str:
    """Readable plain text from Slack message text (for prefilled modal inputs)."""
    mentions = mentions or {}

    def angle(m: re.Match) -> str:
        target, _, label = m.group(1).partition("|")
        if target.startswith("@"):
            return "@" + mentions.get(target[1:], (label or target[1:], None))[0]
        if target.startswith("#"):
            return "#" + (label or target[1:])
        if target.startswith("!"):
            return label or "@" + target[1:].split("^")[0]
        if label and label != target:
            return f"{label} ({target})"
        return target.removeprefix("mailto:")

    return html.unescape(_ANGLE.sub(angle, text or ""))


def slack_text_to_plain_stripped(text: str, mentions: SlackMentions | None = None) -> str:
    """Plain text with Slack's mrkdwn markers removed as well (bold, italics,
    strike, code, quotes): what a reader sees, without formatting."""
    lines = []
    for line in (text or "").replace("```", "").split("\n"):
        quote = _QUOTE.match(line)
        lines.append(quote.group(1) if quote else line)
    stripped = "\n".join(lines)
    for pattern in (_INLINE_CODE, _BOLD, _ITALIC, _STRIKE):
        stripped = pattern.sub(r"\1", stripped)
    return slack_text_to_plain(stripped, mentions).strip()


def slack_mention_ids(text: str) -> list[str]:
    """Slack user ids mentioned in a message text, in order, de-duplicated."""
    seen: list[str] = []
    for m in re.finditer(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>", text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def plane_mention_ids(html_text: str) -> list[str]:
    """Plane user ids @mentioned in a comment/description HTML."""
    found: list[str] = []
    for tag in re.finditer(r"<mention-component\b([^>]*)>", html_text or "", flags=re.I):
        attrs = dict(re.findall(r'([\w-]+)\s*=\s*"([^"]*)"', tag.group(1)))
        if attrs.get("entity_name", "user_mention") == "user_mention" and attrs.get("entity_identifier"):
            if attrs["entity_identifier"] not in found:
                found.append(attrs["entity_identifier"])
    return found


# ---------------------------------------------------------------------------
# HTML -> mrkdwn


def _mesc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_INLINE_MARKS = {"strong": "*", "b": "*", "em": "_", "i": "_", "s": "~", "del": "~", "strike": "~"}
_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "blockquote", "pre"}


class _ToMrkdwn(HTMLParser):
    def __init__(self, resolve_mention: Callable[[str], str]):
        super().__init__(convert_charrefs=True)
        self._resolve = resolve_mention
        self._bufs: list[list[str]] = [[]]
        self._frames: list[tuple[str, dict]] = []  # tags that opened a buffer
        self._lists: list[dict] = []
        self._pre = 0
        self._fresh_li = False  # just wrote a list marker; the <p> inside must not break the line

    # buffer helpers
    def _emit(self, text: str) -> None:
        self._bufs[-1].append(text)

    def _tail(self) -> str:
        return "".join(self._bufs[-1])[-2:]

    def _break(self, n: int = 1) -> None:
        current = "".join(self._bufs[-1])
        if not current.strip("\n"):
            return
        have = len(current) - len(current.rstrip("\n"))
        if have < n:
            self._emit("\n" * (n - have))

    def _push(self, tag: str, attrs: dict) -> None:
        self._frames.append((tag, attrs))
        self._bufs.append([])

    def _pop(self, tag: str) -> tuple[str, dict] | None:  # (inner text, attrs)
        """Close the innermost open frame for `tag` (tolerates sloppy nesting)."""
        for idx in range(len(self._frames) - 1, -1, -1):
            if self._frames[idx][0] == tag:
                while len(self._frames) - 1 > idx:  # fold unclosed inner frames
                    self._frames.pop()
                    inner = "".join(self._bufs.pop())
                    self._emit(inner)
                _, attrs = self._frames.pop()
                return "".join(self._bufs.pop()), attrs
        return None

    def handle_starttag(self, tag: str, attrs_list) -> None:
        attrs = {k: (v or "") for k, v in attrs_list}
        if tag in ("p", "div"):
            if not self._fresh_li:
                self._break(1 if self._lists else 2)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._break(2)
            self._push(tag, attrs)
        elif tag == "br":
            self._emit("\n")
        elif tag in _INLINE_MARKS or tag == "a" or tag == "blockquote":
            if tag == "blockquote":
                self._break(2)
            self._push(tag, attrs)
        elif tag == "code":
            if not self._pre:
                self._push(tag, attrs)
        elif tag == "pre":
            self._break(2)
            self._pre += 1
            self._push(tag, attrs)
        elif tag in ("ul", "ol"):
            self._break(1 if self._lists else 2)
            self._lists.append({"type": tag, "n": 0})
        elif tag == "li":
            self._break(1)
            depth = max(len(self._lists) - 1, 0)
            marker = "• "
            if self._lists and self._lists[-1]["type"] == "ol":
                self._lists[-1]["n"] += 1
                marker = f"{self._lists[-1]['n']}. "
            if "data-checked" in attrs:
                marker = "☑ " if attrs["data-checked"] == "true" else "☐ "
            self._emit("    " * depth + marker)
            self._fresh_li = True
        elif tag == "hr":
            self._break(2)
            self._emit("———")
            self._break(2)
        elif tag == "img":
            src = attrs.get("src", "")
            self._emit(f"<{src}|image>" if src.lower().startswith(("http://", "https://")) else "[image]")
        elif tag == "mention-component":
            if attrs.get("entity_name", "user_mention") == "user_mention" and attrs.get("entity_identifier"):
                self._emit(self._resolve(attrs["entity_identifier"]))
            else:
                self._emit("@mention")
        elif tag == "tr":
            self._break(1)
        elif tag in ("td", "th"):
            if not self._tail().endswith("\n") and "".join(self._bufs[-1]).strip():
                self._emit(" | ")

    def handle_startendtag(self, tag: str, attrs_list) -> None:
        self.handle_starttag(tag, attrs_list)
        if tag not in ("br", "hr", "img", "mention-component"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("p", "div"):
            self._break(1 if self._lists else 2)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            popped = self._pop(tag)
            if popped:
                core = popped[0].strip().replace("*", "")
                if core:
                    self._emit(f"*{core}*")
                self._break(2)
        elif tag in _INLINE_MARKS:
            popped = self._pop(tag)
            if popped:
                self._emit(self._wrap(popped[0], _INLINE_MARKS[tag]))
        elif tag == "code":
            if not self._pre:
                popped = self._pop(tag)
                if popped:
                    self._emit(self._wrap(popped[0], "`"))
        elif tag == "a":
            popped = self._pop(tag)
            if popped:
                inner, attrs = popped
                href = attrs.get("href", "")
                label = inner.strip()
                if href.lower().startswith(_SAFE_SCHEMES) and "|" not in href and ">" not in href:
                    self._emit(f"<{href}|{label}>" if label and label != href else f"<{href}>")
                else:
                    self._emit(inner)
        elif tag == "blockquote":
            popped = self._pop(tag)
            if popped:
                lines = popped[0].strip("\n").split("\n")
                self._emit("\n".join("> " + ln for ln in lines))
                self._break(2)
        elif tag == "pre":
            popped = self._pop(tag)
            self._pre = max(self._pre - 1, 0)
            if popped:
                self._emit("```\n" + popped[0].strip("\n") + "\n```")
                self._break(2)
        elif tag in ("ul", "ol"):
            if self._lists:
                self._lists.pop()
            self._break(1 if self._lists else 2)
        elif tag == "li":
            self._break(1)
        elif tag == "table":
            self._break(2)

    @staticmethod
    def _wrap(inner: str, mark: str) -> str:
        core = inner.strip()
        if not core:
            return inner
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()) :]
        return f"{lead}{mark}{core}{mark}{trail}"

    def handle_data(self, data: str) -> None:
        if self._pre:
            self._emit(_mesc(data))
            return
        text = re.sub(r"\s+", " ", data)
        if not text.strip():
            # whitespace between block tags is layout, not content
            if "".join(self._bufs[-1]).endswith(("\n", " ")) or not "".join(self._bufs[-1]):
                return
        else:
            self._fresh_li = False
        self._emit(_mesc(text))

    def result(self) -> str:
        while len(self._bufs) > 1:  # unclosed tags: keep their text
            inner = "".join(self._bufs.pop())
            self._emit(inner)
        text = "".join(self._bufs[0])
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_mrkdwn(html_text: str, resolve_mention: Callable[[str], str] | None = None, limit: int = 2900) -> str:
    """Plane HTML -> Slack mrkdwn. `resolve_mention(plane_user_id)` returns
    the text for an @mention (e.g. "<@U123>" or "@Alice")."""
    parser = _ToMrkdwn(resolve_mention or (lambda _id: "@someone"))
    parser.feed(html_text or "")
    parser.close()
    text = parser.result()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text
