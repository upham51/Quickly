"""Decide whether a reply is a person asking us to stop emailing them.

Runs on every inbound lead reply, with or without the AI classifier, because an
opt-out must not depend on an optional feature. It only says yes to words the
person wrote themselves: automatic mail is ignored, and the quoted original (our
own footer mentions stopping) is cut away first.

When it is unsure it says no; ``stop_on_reply`` and the AI classifier still
handle the reply as before.
"""
from __future__ import annotations

import html as _html
import re
from collections.abc import Iterable

# ── Automatic mail ───────────────────────────────────────────────────────────

_ROBOT_SENDER_RE = re.compile(r"^(mailer-daemon|postmaster|no-?reply|do-?not-?reply)\b", re.IGNORECASE)
_AUTO_SUBJECT_RE = re.compile(
    r"^\s*(auto(matic|mated)?[\s\-_:]*(reply|response|antwort)|out[\s\-]of[\s\-](the[\s\-])?office|"
    r"undeliver(ed|able)|delivery\b.*\b(fail|status|delay|notification)|returned mail|"
    r"mail delivery|failure notice)",
    re.IGNORECASE,
)
_AUTO_PRECEDENCE = {"auto_reply", "auto-reply", "bulk", "junk", "list"}


def is_automatic_message(headers: Iterable[tuple[str, str]], subject: str = "", from_addr: str = "") -> bool:
    """True for out of office notes, bounces and other mail no person typed."""
    for name, value in headers:
        name, value = name.lower(), (value or "").strip().lower()
        if name == "auto-submitted" and value and not value.startswith("no"):
            return True
        if name in ("x-autoreply", "x-autorespond") and value not in ("", "no", "false"):
            return True
        if name == "precedence" and value in _AUTO_PRECEDENCE:
            return True
    return bool(_ROBOT_SENDER_RE.match(from_addr or "") or _AUTO_SUBJECT_RE.match(subject or ""))


# ── The words the person typed ───────────────────────────────────────────────

_HTML_QUOTE_RE = re.compile(
    r"<blockquote\b|<div[^>]*\b(?:class|id)\s*=\s*[\"']?[^\"'>]*"
    r"(?:gmail_quote|gmail_attr|yahoo_quoted|moz-cite-prefix|divRplyFwdMsg|appendonsend|OutlookMessageHeader)",
    re.IGNORECASE,
)
_HTML_DROP_RE = re.compile(r"<(style|script|head)\b.*?</\1\s*>|<!--.*?-->", re.IGNORECASE | re.DOTALL)
_HTML_BREAK_RE = re.compile(r"<br\b[^>]*>|</(p|div|li|tr|h[1-6])\s*>|<hr\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_QUOTE_LINE_RE = re.compile(
    r"^\s*(>|-{3,}|_{5,}|(from|sent|von|de)\s*:\s*\S|begin forwarded message)", re.IGNORECASE
)
# "On Tue, Dec 23, 2026 at 6:16 AM Jayson <j@x.com> wrote:", also wrapped over lines.
_ON_WROTE_RE = re.compile(r"^[ \t]*On\b(?=[^\n]*\d)[^\n]*(?:\n[^\n]*){0,3}?\bwrote:", re.IGNORECASE | re.MULTILINE)
_SPACE_RE = re.compile(r"\s+")


def _html_to_text(body: str) -> str:
    quote = _HTML_QUOTE_RE.search(body)
    if quote:
        body = body[: quote.start()]
    body = _HTML_BREAK_RE.sub("\n", _HTML_DROP_RE.sub(" ", body.replace("\r", " ").replace("\n", " ")))
    return _html.unescape(_HTML_TAG_RE.sub(" ", body))


def _norm(line: str) -> str:
    line = line.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return _SPACE_RE.sub(" ", line).strip().lower()


def typed_lines(plain: str, html: str = "", sent_bodies: Iterable[str] = ()) -> list[str]:
    """Lower-cased lines the person wrote, without the quoted original.

    *sent_bodies* are the campaign's own emails. Any of their lines still left
    (a mail app with an unknown quote style) are removed too.
    """
    text = (plain or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        text = _html_to_text(html or "")
    elif re.search(r"<(html|div|p|br)\b", text, re.IGNORECASE):
        text = _html_to_text(text)
    wrote = _ON_WROTE_RE.search(text)
    if wrote:
        text = text[: wrote.start()]

    ours = {
        line
        for body in sent_bodies
        for line in (_norm(raw) for raw in _html_to_text(re.sub(r"\n", "<br>", body or "")).split("\n"))
        if len(line) >= 12 and "{{" not in line
    }
    lines: list[str] = []
    for raw in text.split("\n"):
        if _QUOTE_LINE_RE.match(raw):
            break
        line = _norm(raw)
        for sent in ours:
            line = line.replace(sent, " ")
        line = line.strip()
        if line:
            lines.append(line)
    return lines


# ── What counts as "stop" ────────────────────────────────────────────────────

_POLITE = r"(?:(?:please|pls|plz|kindly|just|hi|hello|thanks|thank you)[\s,.!]*)*"
_ME = r"(?:me|us)"
_MAIL = r"(?:e-?mails?|e-?mailing|messages?|messaging|mail|spam|contact(?:ing)?|writing)"
_NOT = r"(?<!don't )(?<!do not )(?<!dont )(?<!never )(?<!didn't )"

# The whole line is the request: "Stop", "Unsubscribe please", "Remove me."
_WHOLE_LINE_RE = re.compile(
    rf"^{_POLITE}(?:stop(?: it| now)?|unsubscribe(?: {_ME})?|remove(?: {_ME})?|opt[\s-]?(?:{_ME} )?out|"
    rf"no more(?: {_MAIL})?|stop (?:all |any |these |the |your |sending |more |this )*{_MAIL})"
    r"(?:[\s,.!]*(?:please|pls|now|immediately|thanks|thank you))*[\s.!]*$"
)
# The request sits inside a sentence. Each names me or us, or a list, so a line
# about their own work ("we want to stop contacting agencies") does not match.
_IN_SENTENCE_RES = [
    re.compile(p)
    for p in (
        rf"{_NOT}\bstop (?:e-?mailing|contacting|messaging|spamming|bothering|writing(?: to)?) {_ME}\b",
        rf"{_NOT}\bstop sending {_ME}\b",
        rf"{_NOT}\b(?:remove|delete|take) {_ME} (?:from|off)\b",
        rf"{_NOT}\b(?:remove|delete|take) (?:my|our|this) (?:e-?mail|name|address|contact|info)[\w\s-]{{0,30}}"
        r"\b(?:from|off)\b",
        rf"{_NOT}\b(?:unsubscribe|opt) {_ME}\b",
        r"\b(?:i|we)(?:'d| would)? (?:want|like|wish|need) to (?:unsubscribe|opt out|be (?:removed|taken off))\b",
        r"\bhow (?:do|can) (?:i|we) (?:unsubscribe|opt out)\b",
        rf"\b(?:do not|don't|dont|never) (?:e-?mail|contact|message|write(?: to)?) {_ME}"
        r"(?:[\s,]+(?:again|any ?more|any further|further|ever|please|thanks|thank you))*"
        # "Don't email me, call me" is still a no to email.
        r"\s*(?:$|[\s,]*(?:(?:and|but|just|please|instead)\s+)*(?:call|phone|text|ring) me\b)",
        rf"\bleave {_ME} alone\b",
        r"\bcease and desist\b",
    )
]
_NO_RE = re.compile(r"^(?:no|nope|no,? thanks|no,? thank you)[\s.!]*$")
_OFFERS_NO_RE = re.compile(r"\brepl(?:y|ying)(?: with)? \"?'?no\b")
_GREETING_RE = re.compile(r"^(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b[^.!?]{0,40}[,.!]?$")
_SENTENCE_RE = re.compile(r"[.!?;]+(?:\s|$)")


def asks_to_stop(
    plain: str,
    html: str = "",
    *,
    sent_bodies: Iterable[str] = (),
    first_reply: bool = False,
) -> bool:
    """True when the person's own words ask us to stop emailing them.

    A bare "no" counts only as the first reply to a campaign whose copy says to
    reply no. Later in a conversation it may be answering a question.
    """
    sent_bodies = list(sent_bodies)
    lines = typed_lines(plain, html, sent_bodies)
    if not lines:
        return False
    if any(_WHOLE_LINE_RE.match(line) for line in lines[:3]):
        return True

    # Joined, because mail apps wrap long lines; and line by line, because an
    # unpunctuated last line would otherwise run into the signature.
    for sentence in (s for text in (" ".join(lines), *lines) for s in _SENTENCE_RE.split(text)):
        if any(rx.search(sentence) for rx in _IN_SENTENCE_RES):
            return True

    if first_reply:
        said = [line for line in lines if not _GREETING_RE.match(line)]
        if said and _NO_RE.match(said[0]) and not any("?" in line for line in said):
            return any(_OFFERS_NO_RE.search(_norm(body or "")) for body in sent_bodies)
    return False
