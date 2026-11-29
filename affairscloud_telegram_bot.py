#!/usr/bin/env python3
"""Run a shareable Telegram bot that builds monthly AffairsCloud study PDFs.

Install lxml and reportlab in the same Python environment, then run this file.
At startup, enter the private token from @BotFather. The terminal prints the
public t.me link. Send that link to the people you want to use the bot.
"""

import getpass
import json
import os
import re
import sys
import time
from calendar import month_name
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPException
from io import BytesIO
from itertools import groupby
from pathlib import Path
from unicodedata import normalize
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
from xml.sax.saxutils import escape, quoteattr

try:
    from lxml import etree, html
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
except ModuleNotFoundError:
    if __name__ != "__main__":
        raise
    raise SystemExit(f'Missing dependency. Run "{sys.executable}" -m pip install lxml reportlab') from None


_NEWS_HOSTS = {"affairscloud.com", "www.affairscloud.com"}
_MONTH_SLUGS = "|".join(name.lower() for name in month_name[1:])
_MONTH_PATH = re.compile(
    rf"/(?:current-affairs/)?current-affairs-({_MONTH_SLUGS})-(20\d{{2}})/?", re.IGNORECASE
)
_DAILY_PATH = re.compile(
    rf"/current-affairs-(?:0?[1-9]|[12]\d|3[01])"
    rf"(?:-(?:and-)?(?:0?[1-9]|[12]\d|3[01])){{0,3}}-({_MONTH_SLUGS})-(20\d{{2}})/?",
    re.IGNORECASE,
)
_ARTICLE = '//*[contains(concat(" ", normalize-space(@class), " "), " td-post-content ")]'
_STYLE = "translate(@style, 'ABCDEF ', 'abcdef')"
_CATEGORY = f'.//span[contains({_STYLE}, "#ff0000")]'
_HEADLINE = f'.//span[contains({_STYLE}, "#0000ff")]'
_NEWS_END = re.compile(r"^(?:\*{4,}|current affairs today\b|aspirant\s*:)", re.IGNORECASE)
_NUMBER = r"(?:\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_UNIT = r"crores?|lakhs?|trillion|billion|million|thousand"
_DATE_END = r"(?:,?\s+20\d{2})?"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_DAY_RANGE = rf"{_DAY}(?:\s*(?:[-–—]|to)\s*{_DAY})?"
_FACT = re.compile(
    rf"\b(?:{_MONTH_SLUGS})\s+{_DAY_RANGE}{_DATE_END}\b"
    rf"|\b{_DAY_RANGE}\s+(?:{_MONTH_SLUGS}){_DATE_END}\b"
    rf"|(?<!\w)(?:₹|US\$|A\$|S\$|C\$|\$|€|£|Rs\.?|INR|USD|EUR|GBP)\s*{_NUMBER}(?:\s*(?:{_UNIT})\b)?"
    rf"|\b{_NUMBER}\s*%|\b{_NUMBER}\s+(?:{_UNIT}|km|MW|GW|MWh|GWh|hectares|tonnes|basis points)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Digest:
    filename: str
    pdf: bytes
    month: str
    stories: int
    editions: int
    pending: tuple[str, ...]


@dataclass
class _NewsEdition:
    date: str
    url: str
    groups: list[tuple[str, list[tuple[str, tuple[str, ...]]]]]

    @property
    def story_count(self) -> int:
        return sum(len(stories) for _, stories in self.groups)


def _clean_news(value: str) -> str:
    return " ".join(value.split())


def _parse_news_url(value: str, allow_http: bool = False):
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("Send an AffairsCloud monthly or daily current affairs link.") from None
    schemes = {"http", "https"} if allow_http else {"https"}
    if parsed.scheme not in schemes or parsed.netloc.lower() not in _NEWS_HOSTS:
        raise ValueError("Send an AffairsCloud monthly or daily current affairs link.")
    if not (_MONTH_PATH.fullmatch(parsed.path) or _DAILY_PATH.fullmatch(parsed.path)):
        raise ValueError("Send an AffairsCloud monthly or daily current affairs link.")
    return parsed


def digest_url(text: str) -> str:
    """Resolve a month, monthly index link or daily edition link to one monthly URL."""
    value = text.strip()
    iso = re.fullmatch(r"(20\d{2})-(0[1-9]|1[0-2])", value)
    if iso:
        month, year = month_name[int(iso[2])].lower(), iso[1]
    else:
        parsed = _parse_news_url(value, allow_http=True)
        matched = _MONTH_PATH.fullmatch(parsed.path) or _DAILY_PATH.fullmatch(parsed.path)
        month, year = matched[1].lower(), matched[2]
    return f"https://affairscloud.com/current-affairs/current-affairs-{month}-{year}/"


class _NewsRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).query or urlsplit(newurl).fragment:
            raise ValueError("AffairsCloud sent an unexpected redirect.")
        _parse_news_url(newurl)
        if digest_url(newurl) != digest_url(req.full_url):
            raise ValueError("AffairsCloud redirected to a different month.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_news_page(url: str):
    _parse_news_url(url)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with build_opener(_NewsRedirects()).open(request, timeout=15) as response:
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("AffairsCloud returned an unusually large page.")
            encoding = response.headers.get_content_charset() or "utf-8"
            return html.fromstring(data.decode(encoding, errors="replace"), base_url=response.url)
    except (OSError, HTTPException, LookupError, etree.ParserError) as error:
        detail = getattr(error, "code", None)
        if detail == 404:
            raise ValueError("AffairsCloud has no page for that month or edition.") from None
        raise ValueError("Could not read AffairsCloud. Try again in a little while.") from None


def _month_editions(index: str, month: str):
    document = _read_news_page(index)
    for table in document.xpath("//table"):
        rows = table.xpath("./tr | ./tbody/tr | ./thead/tr")
        if not rows:
            continue
        heading = [_clean_news(cell.text_content()).casefold() for cell in rows[0]]
        if heading[1:3] != ["news links", "video links"] or month.casefold() not in heading[0]:
            continue
        editions, pending = [], []
        seen = set()
        for row in rows[1:]:
            cells = row.xpath("./td")
            if len(cells) < 2:
                continue
            label = _clean_news(cells[0].text_content())
            label = re.sub(r",\s*(?=\d)", ", ", label)
            label = re.sub(rf"(?<=\d)(?=(?:{_MONTH_SLUGS})\b)", " ", label, flags=re.IGNORECASE)
            if not re.match(r"^\d{1,2}\b", label) or month.casefold() not in label.casefold():
                continue
            href = next((
                link.get("href").strip() for link in cells[1].xpath(".//a[@href]")
                if _clean_news(link.text_content()).casefold() == "news"
            ), "")
            if not href or href.startswith("#"):
                pending.append(label)
                continue
            target = urljoin(document.base_url, href)
            parsed = _parse_news_url(target)
            if not _DAILY_PATH.fullmatch(parsed.path) or digest_url(target) != index:
                raise ValueError(f"The News link for {label} points to an unexpected edition.")
            canonical = f"https://affairscloud.com{parsed.path.rstrip('/')}/"
            if canonical not in seen:
                editions.append((label, canonical))
                seen.add(canonical)
        if len(editions) > 31:
            raise ValueError("The AffairsCloud index lists more than 31 daily editions.")
        return (
            sorted(editions, key=lambda item: int(re.match(r"\d+", item[0])[0])),
            tuple(sorted(set(pending), key=lambda label: int(re.match(r"\d+", label)[0]))),
        )
    raise ValueError("The monthly AffairsCloud page has no recognised News table.")


def _story_facts(headline: str, text: str) -> tuple[str, ...]:
    excluded = {_clean_news(match[0]).casefold() for match in _FACT.finditer(headline)}
    facts = []
    for match in _FACT.finditer(text):
        value = _clean_news(match[0])
        if value.casefold() in excluded:
            continue
        facts.append(value)
        excluded.add(value.casefold())
        if len(facts) == 4:
            break
    return tuple(facts)


def _news_edition(record: tuple[str, str]) -> _NewsEdition:
    label, url = record
    body = _read_news_page(url).xpath(_ARTICLE)
    if not body:
        raise ValueError(f"Could not identify the News section for {label}.")
    groups = []
    ended = False
    for block in body[0]:
        if not isinstance(block.tag, str):
            continue
        text = _clean_news(block.text_content())
        if _NEWS_END.match(text):
            ended = True
            break
        if block.tag != "p":
            continue
        red = block.xpath(_CATEGORY)
        if red and _clean_news(red[0].text_content()) == text and "center" in block.get("style", ""):
            groups.append((text, []))
            continue
        blue = block.xpath(_HEADLINE)
        if not blue or not groups:
            continue
        headline = _clean_news(blue[0].text_content())
        if not headline or not text.startswith(headline):
            continue
        facts = _story_facts(headline, text[len(headline):])
        if len(headline) > 160:
            headline = headline[:157].rsplit(" ", 1)[0] + "..."
        groups[-1][1].append((headline, facts))
    groups = [(group, stories) for group, stories in groups if stories]
    if not groups or not ended:
        raise ValueError(f"Could not identify the complete News section for {label}.")
    return _NewsEdition(label, url, groups)


def _study_fonts() -> tuple[str, str]:
    windows = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    linux = Path("/usr/share/fonts/truetype/dejavu")
    for normal, bold in ((windows / "arial.ttf", windows / "arialbd.ttf"),
                         (linux / "DejaVuSans.ttf", linux / "DejaVuSans-Bold.ttf")):
        if normal.is_file() and bold.is_file():
            regular_name, bold_name = "CurrentAffairs", "CurrentAffairsBold"
            if regular_name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(regular_name, str(normal)))
                pdfmetrics.registerFont(TTFont(bold_name, str(bold)))
            return regular_name, bold_name
    return "Helvetica", "Helvetica-Bold"


def _study_pdf(month: str, index: str, editions: list[_NewsEdition], pending: tuple[str, ...]) -> bytes:
    regular, bold = _study_fonts()
    ink, muted, teal = (colors.HexColor(value) for value in ("#152E3A", "#405962", "#086B63"))
    rule = colors.HexColor("#CFE3E0")
    roman = pdfmetrics.getFont(regular)
    glyphs = getattr(roman.face, "charWidths", None)

    def plain(value: str) -> str:
        value = value.translate(str.maketrans("‐‑‒–—−", "------"))
        if glyphs is None:
            value = normalize("NFKD", value.replace("₹", "Rs. ")).encode("cp1252", "replace").decode("cp1252")
        else:
            value = "".join(
                "".join(run) if supported else "..."
                for supported, run in groupby(value, key=lambda char: ord(char) in glyphs)
            )
        return escape(_clean_news(value))

    def jump(label: str, href: str) -> str:
        return f'<link href={quoteattr(href)} color="#086B63">{plain(label)}</link>'

    def style(name, *, size=11, lead=15, font=regular, color=ink, **kwargs):
        return ParagraphStyle(name, fontName=font, fontSize=size, leading=lead, textColor=color, **kwargs)

    title = style("Title", size=33, lead=38, font=bold, spaceAfter=10)
    subtitle = style("Month", size=21, lead=26, font=bold, color=teal, spaceAfter=17)
    detail = style("Detail", size=10, lead=14, color=muted, spaceAfter=9)
    heading = style("Heading", size=17, lead=21, font=bold, spaceBefore=11, spaceAfter=4, keepWithNext=True)
    category = style("Category", size=10, lead=14, font=bold, color=teal, spaceBefore=7,
                     spaceAfter=3, keepWithNext=True)
    brief = style("Story", size=10.5, lead=14, spaceAfter=4, leftIndent=12, bulletIndent=1, bulletFontName=regular,
                  allowOrphans=False, allowWidows=False)
    source = style("Source", size=9, lead=13, color=muted, spaceAfter=8, keepWithNext=True)
    toc = style("Index", size=9.5, lead=13)

    output = BytesIO()
    margin = 46
    doc = SimpleDocTemplate(output, pagesize=A4, title=f"{month} Current Affairs Study Digest",
                            leftMargin=margin, rightMargin=margin, topMargin=46, bottomMargin=44)
    total = sum(edition.story_count for edition in editions)

    def page_style(canvas, page):
        width, height = page.pagesize
        canvas.saveState()
        canvas.setStrokeColor(rule)
        canvas.setFillColor(muted)
        canvas.setFont(regular, 8)
        if page.page > 1:
            canvas.drawString(margin, height - 28, month.upper())
            canvas.line(margin, height - 34, width - margin, height - 34)
        canvas.line(margin, 34, width - margin, 34)
        canvas.drawString(margin, 22, "CURRENT AFFAIRS STUDY DIGEST")
        canvas.drawRightString(width - margin, 22, str(page.page))
        canvas.restoreState()

    flow = [
        Spacer(1, 16),
        Paragraph("Current affairs", title),
        Paragraph(plain(month), subtitle),
        Paragraph(f"{total} topics across {len(editions)} published editions", detail),
        Paragraph(jump("AffairsCloud monthly index", index), detail),
        Paragraph("Read by edition", heading),
    ]
    if pending:
        flow.insert(-1, Paragraph("News links pending for " + plain(", ".join(pending)), detail))

    half = (len(editions) + 1) // 2
    toc_rows = []
    for left in range(half):
        row = []
        for position in (left, left + half):
            if position >= len(editions):
                row.append("")
            else:
                edition = editions[position]
                line = f'{jump(edition.date, f"#edition-{position + 1}")} &nbsp; {edition.story_count}'
                row.append(Paragraph(line, toc))
        toc_rows.append(row)
    width = (A4[0] - 2 * margin - 12) / 2
    toc_table = Table(toc_rows, colWidths=[width, width], hAlign="LEFT")
    toc_table.setStyle(TableStyle([
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.HexColor("#ECF6F4"), colors.white]),
    ]))
    flow.extend([toc_table, Spacer(1, 11),
                 Paragraph("Select a date to jump to its headlines. The notes show selected dates and figures from the source.", detail),
                 PageBreak()])

    for position, edition in enumerate(editions, start=1):
        flow.append(Paragraph(f'<a name="edition-{position}"/>{plain(edition.date)}', heading))
        flow.append(Paragraph(jump("Read the full edition on AffairsCloud", edition.url), source))
        for name, stories in edition.groups:
            flow.append(Paragraph(plain(name.title()), category))
            for headline, facts in stories:
                line = plain(headline)
                if facts:
                    line += f'<br/><font color="#405962" size="9">Dates and figures · {plain(" • ".join(facts))}</font>'
                flow.append(Paragraph(line, brief, bulletText="•"))

    doc.build(flow, onFirstPage=page_style, onLaterPages=page_style)
    return output.getvalue()


def build_digest(url: str) -> Digest:
    """Download all linked editions for the month and return its study PDF."""
    index = digest_url(url)
    parsed = _MONTH_PATH.fullmatch(urlsplit(index).path)
    month = f"{parsed[1].title()} {parsed[2]}"
    records, pending = _month_editions(index, month)
    if not records:
        raise ValueError("That month has no published AffairsCloud News links yet.")
    with ThreadPoolExecutor(max_workers=4) as pool:
        editions = list(pool.map(_news_edition, records))
    filename = f"affairscloud-{parsed[1]}-{parsed[2]}-study-digest.pdf"
    return Digest(filename, _study_pdf(month, index, editions, pending), month,
                  sum(edition.story_count for edition in editions), len(editions), pending)


BOT_HELP = (
    "Send an AffairsCloud monthly index or daily News link. "
    "I'll reply with the whole month's study PDF with headlines, key facts and source links.\n\n"
    "Example:\nhttps://affairscloud.com/current-affairs/current-affairs-november-2026/"
)
CACHE_TTL = 20 * 60
CACHE_SIZE = 6
MAX_PDF_SIZE = 50_000_000


class TelegramError(Exception):
    def __init__(self, code, message, retry_after=0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class NoTelegramRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def multipart_pdf(chat_id, filename, document, caption):
    boundary = "AffairsCloud-" + uuid4().hex
    fields = (("chat_id", str(chat_id)), ("caption", caption))
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'
        f"{value}\r\n".encode("utf-8")
        for key, value in fields
    ]
    parts.extend([
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
        f'filename="{filename}"\r\nContent-Type: application/pdf\r\n\r\n'.encode("ascii"),
        document,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ])
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class TelegramClient:
    def __init__(self, token):
        self.endpoint = f"https://api.telegram.org/bot{token}/"
        self.opener = build_opener(NoTelegramRedirect())

    def call(self, method, fields=None, *, upload=None, timeout=20):
        if upload is None:
            data = json.dumps(fields or {}).encode("utf-8")
            content_type = "application/json"
        else:
            data, content_type = upload
        request = Request(self.endpoint + method, data, {"Content-Type": content_type}, method="POST")
        status = None
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read()
        except HTTPError as error:
            status = error.code
            raw = error.read()
            error.close()
        except (OSError, HTTPException, LookupError) as error:
            cause = getattr(error, "reason", error)
            raise TelegramError(0, f"Could not reach Telegram ({type(cause).__name__}).") from None
        try:
            result = json.loads(raw)
        except ValueError:
            raise TelegramError(status or 0, "Telegram returned an unreadable response.") from None
        if result.get("ok"):
            return result["result"]
        code = result.get("error_code", status or 0)
        retry_after = result.get("parameters", {}).get("retry_after", 0)
        # Error descriptions from remote servers may contain sensitive values.
        raise TelegramError(code, f"Telegram request failed (code {code}).", retry_after)

    def username(self):
        name = self.call("getMe").get("username", "")
        if not re.fullmatch(r"[A-Za-z0-9_]+", name):
            raise TelegramError(0, "Telegram did not return a shareable bot username.")
        return name

    def poll(self, offset):
        fields = {"timeout": 25, "limit": 15, "allowed_updates": ["message"]}
        if offset is not None:
            fields["offset"] = offset
        return self.call("getUpdates", fields, timeout=35)

    def send_message(self, chat_id, message):
        self.call("sendMessage", {
            "chat_id": chat_id,
            "text": message,
            "link_preview_options": {"is_disabled": True},
        })

    def send_pdf(self, chat_id, digest):
        caption = f"{digest.month} · {digest.stories} stories across {digest.editions} published editions."
        if digest.pending:
            caption += "\nDates awaiting News links: " + ", ".join(digest.pending)
        data = multipart_pdf(chat_id, digest.filename, digest.pdf, caption[:1000])
        self.call("sendDocument", upload=data, timeout=60)
        print(f"Telegram PDF sent: {digest.month}, {digest.stories} stories.", flush=True)


def message_url(text, entities):
    candidates = [
        text,
        *(entity["url"] for entity in entities
          if entity.get("type") == "text_link" and isinstance(entity.get("url"), str)),
        *(link.rstrip(".,;:!?)]}") for link in re.findall(r"https?://[^\s<>]+", text, re.I)),
    ]
    for candidate in candidates:
        try:
            return digest_url(candidate)
        except ValueError:
            continue
    return None


class MonthlyTelegramBot:
    def __init__(self, client):
        self.client = client
        self.cache = OrderedDict()
        self.recent = OrderedDict()

    def digest(self, url):
        cached = self.cache.get(url)
        if cached and time.monotonic() - cached[0] < CACHE_TTL:
            self.cache.move_to_end(url)
            return cached[1]
        result = build_digest(url)
        self.cache[url] = (time.monotonic(), result)
        self.cache.move_to_end(url)
        if len(self.cache) > CACHE_SIZE:
            self.cache.popitem(last=False)
        return result

    def handle(self, update):
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if chat.get("type") != "private" or (message.get("from") or {}).get("is_bot"):
            return
        chat_id = chat["id"]
        text = (message.get("text") or "").strip()
        words = text.split(maxsplit=1)
        command = words[0].split("@", 1)[0] if words else ""
        url = None if command in {"/start", "/help"} else message_url(text, message.get("entities") or [])
        key = (chat_id, url is not None)
        now = time.monotonic()
        previous = self.recent.get(key)
        if previous is not None and now - previous < 3:
            return
        self._reply(chat_id, url)
        self.recent[key] = now
        self.recent.move_to_end(key)
        if len(self.recent) > 256:
            self.recent.popitem(last=False)

    def _reply(self, chat_id, url):
        if not url:
            self.client.send_message(chat_id, BOT_HELP)
            return
        try:
            digest = self.digest(url)
        except (ValueError, OSError):
            self.client.send_message(
                chat_id, "I couldn't build a PDF for this month. Check that the News links are published, "
                "or try again in a few minutes.",
            )
            return
        if len(digest.pdf) > MAX_PDF_SIZE:
            self.client.send_message(chat_id, "This PDF is too large to send through Telegram.")
            return
        self.client.send_pdf(chat_id, digest)

    def run(self):
        offset = None
        while True:
            try:
                updates = self.client.poll(offset)
            except TelegramError as error:
                if error.code in {401, 404, 409}:
                    raise
                print(f"{error} Retrying polling.", file=sys.stderr, flush=True)
                time.sleep(max(5, error.retry_after))
                continue
            for update in updates:
                try:
                    self.handle(update)
                except TelegramError as error:
                    if error.code in {401, 404, 409}:
                        raise
                    print(f"{error} A reply could not be delivered.", file=sys.stderr, flush=True)
                    if error.retry_after:
                        time.sleep(error.retry_after)
                offset = update["update_id"] + 1


def bot_token():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        if not sys.stdin.isatty():
            raise ValueError("Run this in PowerShell or set the TELEGRAM_BOT_TOKEN environment variable.")
        token = getpass.getpass("Paste your BotFather token here (hidden): ").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise ValueError("That does not look like a Telegram bot token. Copy it from @BotFather.")
    return token


def main():
    try:
        client = TelegramClient(bot_token())
        username = client.username()
        print(f"\nShare this link: https://t.me/{username}", flush=True)
        print("Bot is running. Leave this PowerShell window open. Press Ctrl+C to stop.", flush=True)
        MonthlyTelegramBot(client).run()
    except (KeyboardInterrupt, EOFError):
        print("\nBot stopped.")
    except TelegramError as error:
        messages = {
            401: "Telegram rejected the token. Copy the current token from @BotFather.",
            404: "Telegram could not find the bot. Check the token from @BotFather.",
            409: "Telegram already has a webhook or another running copy of this bot.",
        }
        print(messages.get(error.code, str(error)), file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
