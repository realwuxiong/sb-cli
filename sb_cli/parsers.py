"""Data models, HTML-to-Markdown converter, and API/RSS parsers for sb.sb (烧饼论坛)."""

from __future__ import annotations

import email.utils
import html as html_mod
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any

# All official sb.sb forums (slug -> display name), kept in site order.
FORUM_LABELS: dict[str, str] = {
    "general": "综合",
    "ai": "AI",
    "hosting": "主机",
    "domains": "域名",
    "email": "邮箱",
    "promotion": "推广",
    "discounts": "优惠",
    "trade": "交易",
    "cosub": "拼车",
    "share": "分享",
    "tech": "技术",
    "hardware": "硬件",
    "games": "游戏",
    "off-topic": "水区",
    "jobs": "工作",
    "invest": "投资",
    "announcement": "公告",
}

# Market forums require structured listing forms via web/official app.
MARKET_FORUMS: set[str] = {"trade", "cosub"}

# Forums normally postable via POST /api/v1/topics/
POSTABLE_FORUMS: tuple[tuple[str, str], ...] = tuple(
    (slug, name) for slug, name in FORUM_LABELS.items() if slug not in MARKET_FORUMS
)

FORUM_ALIASES: dict[str, str] = {
    "all": "",
    "全部": "",
    "首页": "",
    "综合": "general",
    "综合讨论": "general",
    "ai": "ai",
    "人工智能": "ai",
    "主机": "hosting",
    "vps": "hosting",
    "服务器": "hosting",
    "域名": "domains",
    "domain": "domains",
    "邮箱": "email",
    "mail": "email",
    "推广": "promotion",
    "优惠": "discounts",
    "discount": "discounts",
    "羊毛": "discounts",
    "交易": "trade",
    "拼车": "cosub",
    "合租": "cosub",
    "carpool": "cosub",
    "分享": "share",
    "技术": "tech",
    "开发": "tech",
    "硬件": "hardware",
    "游戏": "games",
    "game": "games",
    "水区": "off-topic",
    "灌水": "off-topic",
    "水": "off-topic",
    "offtopic": "off-topic",
    "工作": "jobs",
    "招聘": "jobs",
    "职场": "jobs",
    "投资": "invest",
    "金融": "invest",
    "股市": "invest",
    "公告": "announcement",
}

SPECIAL_KINDS: dict[str, str] = {
    "hot": "热议",
    "featured": "精华",
    "pinned": "置顶",
    "redpacket": "红包",
    "bounty": "悬赏",
    "poll": "投票",
    "prize": "抽奖",
}

KIND_ALIASES: dict[str, str] = {
    "hot": "hot",
    "热议": "hot",
    "今日热议": "hot",
    "热门": "hot",
    "featured": "featured",
    "精华": "featured",
    "pinned": "pinned",
    "置顶": "pinned",
    "redpacket": "redpacket",
    "红包": "redpacket",
    "bounty": "bounty",
    "悬赏": "bounty",
    "poll": "poll",
    "投票": "poll",
    "prize": "prize",
    "抽奖": "prize",
    "lottery": "prize",
}

NOTIFICATION_KIND_LABELS: dict[str, str] = {
    "reply": "回复",
    "mention": "提及",
    "like": "支持",
    "light": "点亮",
    "points": "奖励",
    "invite": "邀请",
    "system": "通知",
    "report": "举报",
}

SORT_ALIASES: dict[str, str] = {
    "comment": "comment",
    "reply": "comment",
    "replytime": "comment",
    "active": "comment",
    "活跃": "comment",
    "回复": "comment",
    "最新回复": "comment",
    "post": "post",
    "new": "post",
    "created": "post",
    "posttime": "post",
    "最新": "post",
    "发帖": "post",
    "最新发布": "post",
}

_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_ANSI_OTHER_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[ -/]*[@-~]|[@-Z\\-_])")


def sanitize_ansi_sgr_line(text: str) -> str:
    """Strip unsafe terminal control sequences while preserving normal text."""
    if not text:
        return ""
    # Strip OSC / non-SGR CSI and raw C0 controls except \t
    cleaned = _ANSI_OTHER_RE.sub("", text)
    cleaned = _ANSI_SGR_RE.sub("", cleaned)
    return "".join(ch for ch in cleaned if ch == "\t" or ord(ch) >= 0x20)


def normalize_forum(raw: str) -> str:
    key = (raw or "").strip().lower()
    if not key:
        return ""
    if key in FORUM_LABELS:
        return key
    if key in FORUM_ALIASES:
        return FORUM_ALIASES[key]
    for slug, label in FORUM_LABELS.items():
        if label.lower() == key:
            return slug
    return key


def forum_short(slug: str, fallback: str = "") -> str:
    s = (slug or "").strip().lower()
    if s in FORUM_LABELS:
        return FORUM_LABELS[s]
    return fallback or s or "综合"


def normalize_kind(raw: str) -> str | None:
    key = (raw or "").strip().lower()
    if not key:
        return ""
    return KIND_ALIASES.get(key)


def kind_label(kind: str) -> str:
    return SPECIAL_KINDS.get((kind or "").strip().lower(), kind or "")


def normalize_sort(raw: str) -> str | None:
    key = (raw or "").strip().lower()
    if not key:
        return None
    return SORT_ALIASES.get(key)


def sort_label(sort_by: str) -> str:
    return "最新发布" if sort_by == "post" else "最新回复"


def parse_iso_timestamp(value: str | None) -> float:
    if not value:
        return 0.0
    raw = value.strip()
    if not raw:
        return 0.0
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt2 = email.utils.parsedate_to_datetime(raw)
        if dt2.tzinfo is None:
            dt2 = dt2.replace(tzinfo=timezone.utc)
        return dt2.timestamp()
    except (TypeError, ValueError):
        return 0.0


DISPLAY_TZ = timezone(timedelta(hours=8))  # 北京时间 (UTC+8)


def format_relative_time(timestamp: float | None, fallback: str = "") -> str:
    if not timestamp or timestamp <= 0:
        return fallback
    delta = time.time() - timestamp
    if delta < 0:
        delta = 0
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)}分钟前"
    if delta < 86400:
        return f"{int(delta // 3600)}小时前"
    if delta < 86400 * 30:
        return f"{int(delta // 86400)}天前"
    dt = datetime.fromtimestamp(timestamp, tz=DISPLAY_TZ)
    return dt.strftime("%Y-%m-%d")


def format_abs_time(timestamp: float | None, fallback: str = "") -> str:
    if not timestamp or timestamp <= 0:
        return fallback
    dt = datetime.fromtimestamp(timestamp, tz=DISPLAY_TZ)
    return dt.strftime("%Y-%m-%d %H:%M")


def format_count(val: int | None) -> str:
    if val is None:
        return ""
    if val >= 10000:
        return f"{val / 10000:.1f}w"
    if val >= 1000:
        return f"{val / 1000:.1f}k"
    return str(val)


def abs_url(path_or_url: str, base_url: str = "https://sb.sb") -> str:
    raw = (path_or_url or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("//"):
        return "https:" + raw
    return urllib.parse.urljoin(base_url.rstrip("/") + "/", raw.lstrip("/"))


def extract_topic_id(target: str) -> tuple[int | None, int | None]:
    """Extract the topic ID and floor number without a reply ID."""
    topic_id, reply_no, _ = extract_topic_target(target)
    return topic_id, reply_no


def extract_topic_target(target: str) -> tuple[int | None, int | None, int | None]:
    """Extract the topic ID, floor number, and reply ID from a topic target."""
    raw = html_mod.unescape((target or "").strip())
    # e.g. 30606#5 or 30606
    m_hash = re.fullmatch(r"(\d+)(?:#(\d+))?", raw)
    if m_hash:
        return int(m_hash[1]), int(m_hash[2]) if m_hash[2] else None, None
    try:
        url = urllib.parse.urlsplit(raw)
    except ValueError:
        return None, None, None
    topic = re.match(r"/?t/(\d+)(?=[-/]|$)", url.path)
    if not topic:
        return None, None, None

    query = urllib.parse.parse_qs(url.query)
    floor = query.get("reply", [""])[0]
    reply = query.get("reply_id", [""])[0]
    floor_fragment = re.fullmatch(r"(?:reply-)?(\d+)", url.fragment)
    reply_fragment = re.fullmatch(r"post-(\d+)", url.fragment)
    no = int(floor_fragment[1]) if floor_fragment else None
    reply_id = int(reply_fragment[1]) if reply_fragment else None
    if re.fullmatch(r"[0-9]+", floor):
        no = int(floor)
    if re.fullmatch(r"[0-9]+", reply):
        reply_id = int(reply)
    return int(topic[1]), no, reply_id


def is_sticker_image(url: str, alt: str = "") -> bool:
    low = (url or "").lower()
    if any(tok in low for tok in ("smoji", "twemoji", "/emojis/", "/stickers/", "/assets/medals/", "/assets/levels/", "/assets/frames/")):
        return True
    return False


# ── Data Models ──────────────────────────────────────────────────


@dataclass
class PostImage:
    index: int
    url: str
    alt: str = ""
    floor: str = ""

    def label(self) -> str:
        alt_clean = (self.alt or "").strip()
        if alt_clean and alt_clean.lower() not in ("image", "img", "图片"):
            return alt_clean
        path = urllib.parse.urlparse(self.url).path
        name = path.rsplit("/", 1)[-1] if path else ""
        return name[:32] if name else f"图片 #{self.index}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ForumInfo:
    id: int
    slug: str
    name: str
    description: str = ""
    url: str = ""
    can_post: bool = False
    can_reply: bool = False
    post_interval_seconds: int = 0
    market_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SiteInfo:
    name: str = "烧饼论坛"
    base_url: str = "https://sb.sb"
    version: str = ""
    forums: list[ForumInfo] = field(default_factory=list)
    limits: dict[str, Any] = field(default_factory=dict)
    features: dict[str, bool] = field(default_factory=dict)
    notification_kinds: list[dict[str, str]] = field(default_factory=list)
    report_reasons: list[dict[str, str]] = field(default_factory=list)
    url_scheme: dict[str, Any] = field(default_factory=dict)
    oidc: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UserBrief:
    uid: int = 0
    username: str = "火星人"
    avatar: str = ""
    url: str = ""
    level: int | None = None
    level_name: str = ""
    is_staff: bool = False
    uid_vanity: bool = False
    uid_gold: bool = False
    verifies: list[dict[str, str]] = field(default_factory=list)
    group_name: str = ""
    wealth: int | None = None
    post_count: int | None = None
    signature_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UserProfile:
    uid: int
    username: str
    url: str = ""
    avatar: str = ""
    level: int | None = None
    level_name: str = ""
    is_staff: bool = False
    uid_vanity: bool = False
    verifies: list[dict[str, str]] = field(default_factory=list)
    bio: str = ""
    points: int | None = None
    growth: int | None = None
    online: bool = False
    locked: bool = False
    created_at: str = ""
    created_ts: float = 0.0
    following_count: int = 0
    follower_count: int = 0
    topic_count: int = 0
    reply_count: int = 0
    following: bool | None = None
    blocked: bool | None = None
    can_message: bool | None = None
    message_token: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MeProfile(UserProfile):
    email_verified: bool = True
    can_speak: bool = True
    can_manage: bool = False
    in_debt: bool = False
    unread_notifications: int = 0
    unread_messages: int | None = None
    checked_today: bool = False
    checkin_streak: int = 0
    bookmark_topic_count: int = 0
    bookmark_reply_count: int = 0
    wallets: dict[str, Any] = field(default_factory=dict)
    personal: dict[str, Any] = field(default_factory=dict)
    privacy: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TopicSummary:
    topic_id: int
    title: str
    url: str = ""
    forum_slug: str = ""
    forum_name: str = ""
    author: UserBrief = field(default_factory=UserBrief)
    created_at: str = ""
    created_ts: float = 0.0
    last_reply_at: str = ""
    last_reply_ts: float = 0.0
    last_reply_user: UserBrief | None = None
    reply_count: int = 0
    view_count: int = 0
    like_count: int = 0
    dislike_count: int = 0
    pinned: bool = False
    pinned_here: bool = False
    featured: bool = False
    closed: bool = False
    kind: str = ""
    special_ended: bool = False
    replied: bool = False
    joined: bool = False
    description: str = ""  # RSS snippet or search match excerpt
    match_reply_id: int | None = None

    @property
    def active_ts(self) -> float:
        return self.last_reply_ts or self.created_ts

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TopicListPage:
    topics: list[TopicSummary] = field(default_factory=list)
    sort: str = "comment"
    forum: str = ""
    kind: str = ""
    total: int = 0
    next_cursor: str = ""
    source: str = "api"  # "api" | "search" | "rss"
    keyword: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FloorBox:
    replies: list[ReplyItem] = field(default_factory=list)
    total: int = 0
    next_cursor: str = ""
    prev_cursor: str = ""
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReplyItem:
    id: int
    no: int
    parent_no: int = 0
    root_no: int = 0
    author: UserBrief = field(default_factory=UserBrief)
    to_user: UserBrief | None = None
    body_html: str = ""
    body_md: str = ""
    raw_body: str = ""  # Editable raw Markdown when returned for author
    created_at: str = ""
    created_ts: float = 0.0
    edited_at: str = ""
    light_count: int = 0
    my_light: int = 0
    saved: bool = False
    is_op: bool = False
    deleted: bool = False
    deleted_by: str = ""
    muted: bool = False
    url: str = ""
    can_manage: bool = False
    can_edit: bool = False
    device: str = ""
    images: list[PostImage] = field(default_factory=list)
    box: FloorBox | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TopicDetail:
    topic_id: int
    title: str
    url: str = ""
    forum_slug: str = ""
    forum_name: str = ""
    author: UserBrief = field(default_factory=UserBrief)
    body_html: str = ""
    body_md: str = ""
    raw_body: str = ""
    created_at: str = ""
    created_ts: float = 0.0
    edited_at: str = ""
    reply_count: int = 0
    floor_count: int = 0
    view_count: int = 0
    like_count: int = 0
    dislike_count: int = 0
    bookmark_count: int = 0
    tip_points: int = 0
    tip_count: int = 0
    pinned: bool = False
    featured: bool = False
    closed: bool = False
    locked: bool = False
    muted: bool = False
    kind: str = ""
    special_ended: bool = False
    layout: str = "tree"  # "tree" | "flat"
    reply_order_desc: bool = False
    can_reply: bool = False
    can_manage: bool = False
    can_edit: bool = False
    can_delete: bool = False
    my_vote: int = 0
    bookmarked: bool = False
    following_author: bool | None = None
    device: str = ""
    listing: dict[str, Any] | None = None
    pinned_replies: list[ReplyItem] = field(default_factory=list)
    top_lit: list[ReplyItem] = field(default_factory=list)
    replies: list[ReplyItem] = field(default_factory=list)  # floors (tree) or replies (flat)
    images: list[PostImage] = field(default_factory=list)
    next_cursor: str = ""
    prev_cursor: str = ""
    focus_no: int | None = None
    focus_root: int | None = None
    source: str = "api"

    def find_reply(self, *, reply_no: int | None = None, reply_id: int | None = None) -> ReplyItem | None:
        if reply_no is None and reply_id is None:
            return None
        for floor in [*self.replies, *self.pinned_replies, *self.top_lit]:
            for reply in [floor, *(floor.box.replies if floor.box else [])]:
                matches = reply.id == reply_id if reply_id is not None else reply.no == reply_no
                if matches:
                    return reply
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NotificationItem:
    id: int
    kind: str
    kind_label: str
    content: str
    content_md: str = ""
    sender: UserBrief | None = None
    read: bool = False
    created_at: str = ""
    created_ts: float = 0.0
    topic_id: int | None = None
    topic_title: str = ""
    topic_url: str = ""
    reply_id: int | None = None
    reply_no: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NotificationPage:
    notifications: list[NotificationItem] = field(default_factory=list)
    unread: int = 0
    unread_by_kind: dict[str, int] = field(default_factory=dict)
    total: int = 0
    next_cursor: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MessageConversation:
    token: str
    other: UserBrief | None = None
    preview: str = ""
    last_at: str = ""
    last_ts: float = 0.0
    unread: int = 0
    from_me: bool = False
    pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MessageItem:
    id: int
    from_me: bool
    content: str
    content_md: str = ""
    reply_to: int | None = None
    created_at: str = ""
    created_ts: float = 0.0
    read: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MessageThread:
    token: str
    other: UserBrief | None = None
    messages: list[MessageItem] = field(default_factory=list)
    total: int = 0
    has_earlier: bool = False
    oldest_id: int | None = None
    gone: bool = False
    blocked: bool = False
    can_send: bool = True
    pinned: bool = False
    online: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PointEntry:
    points: int
    growth: int
    reason: str
    reason_label: str
    note: str
    balance_points: int
    created_at: str
    created_ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PointsPage:
    entries: list[PointEntry] = field(default_factory=list)
    points: int = 0
    growth: int = 0
    total: int = 0
    next_cursor: str = ""
    level_progress_pct: int | None = None
    level_progress_note: str = ""
    daily_growth_total: str = ""
    daily_growth_items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UserReplySummary:
    id: int
    no: int
    excerpt: str
    created_at: str
    created_ts: float = 0.0
    light_count: int = 0
    url: str = ""
    topic_id: int = 0
    topic_title: str = ""
    topic_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CheckinStatus:
    enabled: bool = True
    checked_today: bool = False
    streak: int = 0
    longest: int = 0
    total_days: int = 0
    month_days: int = 0
    today_count: int = 0
    crit_pct: int = 0
    crit_cards: int = 0
    result: dict[str, Any] | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PostingNotice:
    required: bool = False
    title: str = ""
    items: list[dict[str, str]] = field(default_factory=list)
    rules_text: str = ""
    rules_url: str = ""
    button: str = "我已阅读，开始发帖"
    note: str = ""
    seconds: int = 30
    remaining: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── HTML -> Markdown Converter ───────────────────────────────────


class _HTMLToMarkdownParser(HTMLParser):
    """Convert sb.sb rendered body_html into clean terminal-friendly Markdown."""

    def __init__(self, *, base_url: str = "https://sb.sb", image_start_idx: int = 1, floor_label: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.floor_label = floor_label
        self.next_img_idx = image_start_idx
        self.images: list[PostImage] = []
        self._parts: list[str] = []
        self._in_pre = False
        self._pre_lang = ""
        self._pre_buf: list[str] = []
        self._in_code = False
        self._quote_depth = 0
        self._list_stack: list[tuple[str, int]] = []  # ("ul"|"ol", counter)
        self._link_stack: list[tuple[str, int]] = []  # (href, start_part_idx)
        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._cur_row: list[str] | None = None
        self._cur_cell_buf: list[str] | None = None
        self._skip_depth = 0

    def _emit(self, text: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._pre_buf.append(text)
            return
        if self._cur_cell_buf is not None:
            self._cur_cell_buf.append(text)
            return
        self._parts.append(text)

    def _ensure_newline(self, count: int = 1) -> None:
        if self._cur_cell_buf is not None:
            return
        joined = "".join(self._parts[-4:])
        trailing = 0
        for ch in reversed(joined):
            if ch == "\n":
                trailing += 1
            else:
                break
        if trailing < count and self._parts:
            self._parts.append("\n" * (count - trailing))

    def _prefix(self) -> str:
        return "> " * self._quote_depth

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if t == "br":
            if self._cur_cell_buf is not None:
                self._cur_cell_buf.append(" ")
            elif self._in_pre:
                self._pre_buf.append("\n")
            else:
                self._emit("\n" + self._prefix())
            return

        if t == "hr":
            self._ensure_newline(2)
            self._emit(f"{self._prefix()}---\n\n")
            return

        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            lvl = int(t[1])
            self._ensure_newline(2)
            self._emit(f"{self._prefix()}{'#' * lvl} ")
            return

        if t == "p":
            self._ensure_newline(2)
            if self._quote_depth > 0:
                self._emit(self._prefix())
            return

        if t == "blockquote":
            self._ensure_newline(2)
            self._quote_depth += 1
            return

        if t == "pre":
            self._ensure_newline(2)
            self._in_pre = True
            self._pre_lang = ""
            self._pre_buf = []
            return

        if t == "code":
            if self._in_pre:
                cls = attr_map.get("class", "")
                m = re.search(r"language-([A-Za-z0-9_+#.-]+)", cls)
                if m:
                    self._pre_lang = m.group(1)
            else:
                self._in_code = True
                self._emit("`")
            return

        if t in ("strong", "b"):
            self._emit("**")
            return
        if t in ("em", "i"):
            self._emit("*")
            return
        if t in ("del", "s", "strike"):
            self._emit("~~")
            return

        if t == "ul":
            self._ensure_newline(1)
            self._list_stack.append(("ul", 0))
            return
        if t == "ol":
            self._ensure_newline(1)
            self._list_stack.append(("ol", 0))
            return
        if t == "li":
            self._ensure_newline(1)
            indent = "  " * max(0, len(self._list_stack) - 1)
            if self._list_stack:
                kind, cnt = self._list_stack[-1]
                cnt += 1
                self._list_stack[-1] = (kind, cnt)
                bullet = f"{cnt}. " if kind == "ol" else "- "
            else:
                bullet = "- "
            self._emit(f"{self._prefix()}{indent}{bullet}")
            return

        if t == "a":
            href = abs_url(attr_map.get("href", ""), self.base_url)
            if self._cur_cell_buf is None:
                self._link_stack.append((href, len(self._parts)))
            return

        if t == "img":
            cls = attr_map.get("class", "").lower()
            alt = attr_map.get("alt", "").strip()
            src = abs_url(attr_map.get("src", ""), self.base_url)
            if "twemoji" in cls and alt:
                self._emit(alt)
                return
            if "smoji" in cls or is_sticker_image(src, alt):
                label = alt or "表情"
                self._emit(f"[{label}]")
                return
            if src:
                img = PostImage(index=self.next_img_idx, url=src, alt=alt, floor=self.floor_label)
                self.next_img_idx += 1
                self.images.append(img)
                if self._cur_cell_buf is not None:
                    self._cur_cell_buf.append(f"[图片:{img.label()}]")
                else:
                    self._ensure_newline(1)
                    self._emit(f"![{alt or img.label()}]({src})\n")
            return

        if t == "table":
            self._ensure_newline(2)
            self._in_table = True
            self._table_rows = []
            return
        if t == "tr" and self._in_table:
            self._cur_row = []
            return
        if t in ("th", "td") and self._cur_row is not None:
            self._cur_cell_buf = []
            return

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return

        if t in ("h1", "h2", "h3", "h4", "h5", "h6", "p"):
            self._ensure_newline(2)
            return

        if t == "blockquote":
            self._quote_depth = max(0, self._quote_depth - 1)
            self._ensure_newline(2)
            return

        if t == "pre":
            code_txt = "".join(self._pre_buf).strip("\n")
            self._in_pre = False
            self._pre_buf = []
            lang = self._pre_lang
            self._pre_lang = ""
            if self._quote_depth > 0:
                pref = self._prefix()
                body = "\n".join(f"{pref}{ln}" for ln in code_txt.splitlines())
                self._emit(f"{pref}```{lang}\n{body}\n{pref}```\n\n")
            else:
                self._emit(f"```{lang}\n{code_txt}\n```\n\n")
            return

        if t == "code":
            if not self._in_pre and self._in_code:
                self._in_code = False
                self._emit("`")
            return

        if t in ("strong", "b"):
            self._emit("**")
            return
        if t in ("em", "i"):
            self._emit("*")
            return
        if t in ("del", "s", "strike"):
            self._emit("~~")
            return

        if t in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
            self._ensure_newline(2)
            return
        if t == "li":
            self._ensure_newline(1)
            return

        if t == "a":
            if self._link_stack and self._cur_cell_buf is None:
                href, start_idx = self._link_stack.pop()
                label = "".join(self._parts[start_idx:]).strip()
                del self._parts[start_idx:]
                if not href:
                    self._parts.append(label)
                elif not label or label == href:
                    self._parts.append(href)
                elif label.startswith("@") and "/u/" in href:
                    self._parts.append(label)
                elif label.startswith("!["):
                    self._parts.append(label)
                else:
                    self._parts.append(f"[{label}]({href})")
            return

        if t in ("th", "td") and self._cur_row is not None and self._cur_cell_buf is not None:
            cell = " ".join("".join(self._cur_cell_buf).split())
            self._cur_row.append(cell)
            self._cur_cell_buf = None
            return
        if t == "tr" and self._in_table and self._cur_row is not None:
            if any(c for c in self._cur_row):
                self._table_rows.append(self._cur_row)
            self._cur_row = None
            return
        if t == "table" and self._in_table:
            self._in_table = False
            if self._table_rows:
                cols = max(len(r) for r in self._table_rows)
                norm_rows = [r + [""] * (cols - len(r)) for r in self._table_rows]
                lines = [
                    "| " + " | ".join(c.replace("|", "\\|") for c in norm_rows[0]) + " |",
                    "| " + " | ".join(["---"] * cols) + " |",
                ]
                for row in norm_rows[1:]:
                    lines.append("| " + " | ".join(c.replace("|", "\\|") for c in row) + " |")
                self._emit("\n".join(lines) + "\n\n")
            self._table_rows = []
            return

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._pre_buf.append(data)
            return
        if self._cur_cell_buf is not None:
            self._cur_cell_buf.append(data)
            return
        # Collapse raw HTML inter-tag indentation/newlines into single spaces outside <pre>
        if not data.strip():
            if self._parts and not self._parts[-1].endswith((" ", "\n", "> ", "- ", "`", "*", "~")):
                self._parts.append(" ")
            return
        cleaned = re.sub(r"[ \t\r\n]+", " ", data)
        self._parts.append(cleaned)

    def result(self) -> tuple[str, list[PostImage]]:
        text = "".join(self._parts)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip(), self.images


def html_to_markdown(
    body_html: str,
    *,
    base_url: str = "https://sb.sb",
    image_start_idx: int = 1,
    floor_label: str = "",
) -> tuple[str, list[PostImage]]:
    if not body_html:
        return "", []
    parser = _HTMLToMarkdownParser(
        base_url=base_url,
        image_start_idx=image_start_idx,
        floor_label=floor_label,
    )
    parser.feed(body_html)
    parser.close()
    return parser.result()


def html_to_plain_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    txt = re.sub(r"<[^>]+>", " ", raw_html)
    txt = html_mod.unescape(txt)
    return " ".join(txt.split()).strip()


# ── JSON Payload Parsers ─────────────────────────────────────────


def parse_user_brief(data: dict[str, Any] | None, *, base_url: str = "https://sb.sb") -> UserBrief:
    if not isinstance(data, dict):
        return UserBrief()
    verifies = []
    for v in data.get("verifies") or []:
        if isinstance(v, dict):
            verifies.append({
                "name": str(v.get("name") or ""),
                "value": str(v.get("value") or ""),
                "color": str(v.get("color") or ""),
            })
    group = data.get("group")
    group_name = str(group.get("name") or group.get("short") or "") if isinstance(group, dict) else ""
    sig_html = str(data.get("signature_html") or "")
    sig_txt = html_to_plain_text(sig_html) if sig_html else ""
    level_raw = data.get("level")
    wealth_raw = data.get("wealth")
    post_cnt_raw = data.get("post_count")
    return UserBrief(
        uid=int(data.get("uid") or 0),
        username=str(data.get("username") or "火星人"),
        avatar=str(data.get("avatar") or ""),
        url=abs_url(str(data.get("url") or ""), base_url),
        level=int(level_raw) if isinstance(level_raw, (int, float)) else None,
        level_name=str(data.get("level_name") or ""),
        is_staff=bool(data.get("is_staff", False)),
        uid_vanity=bool(data.get("uid_vanity", False)),
        uid_gold=bool(data.get("uid_gold", False)),
        verifies=verifies,
        group_name=group_name,
        wealth=int(wealth_raw) if isinstance(wealth_raw, (int, float)) else None,
        post_count=int(post_cnt_raw) if isinstance(post_cnt_raw, (int, float)) else None,
        signature_text=sig_txt,
    )


def parse_site_info(data: dict[str, Any]) -> SiteInfo:
    forums: list[ForumInfo] = []
    for f in data.get("forums") or []:
        if not isinstance(f, dict):
            continue
        forums.append(
            ForumInfo(
                id=int(f.get("id") or 0),
                slug=str(f.get("slug") or ""),
                name=str(f.get("name") or ""),
                description=str(f.get("description") or ""),
                url=str(f.get("url") or ""),
                can_post=bool(f.get("can_post", False)),
                can_reply=bool(f.get("can_reply", False)),
                post_interval_seconds=int(f.get("post_interval_seconds") or 0),
                market_kind=str(f.get("market_kind") or ""),
            )
        )
    return SiteInfo(
        name=str(data.get("name") or "烧饼论坛"),
        base_url=str(data.get("base_url") or "https://sb.sb").rstrip("/"),
        version=str(data.get("version") or ""),
        forums=forums,
        limits=dict(data.get("limits") or {}),
        features={str(k): bool(v) for k, v in (data.get("features") or {}).items()},
        notification_kinds=list(data.get("notification_kinds") or []),
        report_reasons=list(data.get("report_reasons") or []),
        url_scheme=dict(data.get("url_scheme") or {}),
        oidc=dict(data.get("oidc") or {}),
    )


def parse_topic_summary(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> TopicSummary:
    forum = data.get("forum") if isinstance(data.get("forum"), dict) else {}
    f_slug = str(forum.get("slug") or "")
    f_name = str(forum.get("name") or forum_short(f_slug))
    created_at = str(data.get("created_at") or "")
    last_reply_at = str(data.get("last_reply_at") or "")
    last_user_raw = data.get("last_reply_user")
    match_obj = data.get("match") if isinstance(data.get("match"), dict) else None
    desc = ""
    match_rid: int | None = None
    if match_obj:
        desc = str(match_obj.get("excerpt") or "")
        if match_obj.get("reply_id") is not None:
            match_rid = int(match_obj["reply_id"])
    return TopicSummary(
        topic_id=int(data.get("id") or 0),
        title=str(data.get("title") or ""),
        url=abs_url(str(data.get("url") or f"/t/{data.get('id', 0)}/"), base_url),
        forum_slug=f_slug,
        forum_name=f_name,
        author=parse_user_brief(data.get("author"), base_url=base_url),
        created_at=created_at,
        created_ts=parse_iso_timestamp(created_at),
        last_reply_at=last_reply_at,
        last_reply_ts=parse_iso_timestamp(last_reply_at),
        last_reply_user=parse_user_brief(last_user_raw, base_url=base_url) if isinstance(last_user_raw, dict) else None,
        reply_count=int(data.get("reply_count") or 0),
        view_count=int(data.get("view_count") or 0),
        like_count=int(data.get("like_count") or 0),
        dislike_count=int(data.get("dislike_count") or 0),
        pinned=bool(data.get("pinned", False)),
        pinned_here=bool(data.get("pinned_here", False)),
        featured=bool(data.get("featured", False)),
        closed=bool(data.get("closed", False)),
        kind=str(data.get("kind") or ""),
        special_ended=bool(data.get("special_ended", False)),
        replied=bool(data.get("replied", False)),
        joined=bool(data.get("joined", False)),
        description=desc,
        match_reply_id=match_rid,
    )


def parse_topic_list(
    data: dict[str, Any],
    *,
    forum: str = "",
    kind: str = "",
    source: str = "api",
    keyword: str = "",
    base_url: str = "https://sb.sb",
) -> TopicListPage:
    raw_topics = data.get("topics") or []
    topics = [parse_topic_summary(t, base_url=base_url) for t in raw_topics if isinstance(t, dict)]
    return TopicListPage(
        topics=topics,
        sort=str(data.get("sort") or "comment"),
        forum=forum,
        kind=kind,
        total=int(data.get("total") or len(topics)),
        next_cursor=str(data.get("next") or ""),
        source=source,
        keyword=keyword,
    )


def parse_reply_item(
    data: dict[str, Any],
    *,
    base_url: str = "https://sb.sb",
    image_counter: list[int] | None = None,
) -> ReplyItem:
    if image_counter is None:
        image_counter = [1]
    no = int(data.get("no") or 0)
    floor_lbl = f"#{no}" if no > 0 else ""
    deleted = bool(data.get("deleted", False))
    body_html = str(data.get("body_html") or "")
    raw_body = str(data.get("body") or "")
    if deleted:
        by = str(data.get("deleted_by") or "")
        who_txt = {"author": "作者", "staff": "管理员", "system": "系统"}.get(by, "")
        body_md = f"（该楼层已被{who_txt}删除）"
        imgs: list[PostImage] = []
    else:
        body_md, imgs = html_to_markdown(
            body_html,
            base_url=base_url,
            image_start_idx=image_counter[0],
            floor_label=floor_lbl,
        )
        image_counter[0] += len(imgs)
        if not body_md and raw_body:
            body_md = raw_body.strip()

    box_raw = data.get("box")
    box_obj: FloorBox | None = None
    if isinstance(box_raw, dict):
        sub_replies = [
            parse_reply_item(sub, base_url=base_url, image_counter=image_counter)
            for sub in (box_raw.get("replies") or [])
            if isinstance(sub, dict)
        ]
        box_obj = FloorBox(
            replies=sub_replies,
            total=int(box_raw.get("total") or len(sub_replies)),
            next_cursor=str(box_raw.get("next") or ""),
            prev_cursor=str(box_raw.get("prev") or ""),
            url=abs_url(str(box_raw.get("url") or ""), base_url),
        )

    created_at = str(data.get("created_at") or "")
    to_raw = data.get("to")
    return ReplyItem(
        id=int(data.get("id") or 0),
        no=no,
        parent_no=int(data.get("parent_no") or 0),
        root_no=int(data.get("root_no") or 0),
        author=parse_user_brief(data.get("author"), base_url=base_url),
        to_user=parse_user_brief(to_raw, base_url=base_url) if isinstance(to_raw, dict) else None,
        body_html=body_html,
        body_md=body_md,
        raw_body=raw_body,
        created_at=created_at,
        created_ts=parse_iso_timestamp(created_at),
        edited_at=str(data.get("edited_at") or ""),
        light_count=int(data.get("light_count") or 0),
        my_light=int(data.get("my_light") or 0),
        saved=bool(data.get("saved", False)),
        is_op=bool(data.get("is_op", False)),
        deleted=deleted,
        deleted_by=str(data.get("deleted_by") or ""),
        muted=bool(data.get("muted", False)),
        url=abs_url(str(data.get("url") or ""), base_url),
        can_manage=bool(data.get("can_manage", False)),
        can_edit=bool(data.get("can_edit", False)),
        device=str(data.get("device") or ""),
        images=imgs,
        box=box_obj,
    )


def parse_topic_detail(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> TopicDetail:
    forum = data.get("forum") if isinstance(data.get("forum"), dict) else {}
    f_slug = str(forum.get("slug") or "")
    f_name = str(forum.get("name") or forum_short(f_slug))
    created_at = str(data.get("created_at") or "")
    img_counter = [1]

    body_html = str(data.get("body_html") or "")
    raw_body = str(data.get("body") or "")
    body_md, body_imgs = html_to_markdown(
        body_html,
        base_url=base_url,
        image_start_idx=img_counter[0],
        floor_label="#0 楼主",
    )
    img_counter[0] += len(body_imgs)
    if not body_md and raw_body:
        body_md = raw_body.strip()
    if data.get("locked") and not body_md:
        body_md = "（该帖子需要登录后查看）"

    layout = str(data.get("layout") or ("floors" in data and "tree" or "flat"))
    raw_list = data.get("floors") if "floors" in data else data.get("replies")
    replies = [
        parse_reply_item(item, base_url=base_url, image_counter=img_counter)
        for item in (raw_list or [])
        if isinstance(item, dict)
    ]
    pinned_replies = [
        parse_reply_item(item, base_url=base_url, image_counter=img_counter)
        for item in (data.get("pinned_replies") or [])
        if isinstance(item, dict)
    ]
    top_lit = [
        parse_reply_item(item, base_url=base_url, image_counter=img_counter)
        for item in (data.get("top_lit") or [])
        if isinstance(item, dict)
    ]

    all_images: list[PostImage] = list(body_imgs)
    for r in replies:
        all_images.extend(r.images)
        if r.box:
            for sr in r.box.replies:
                all_images.extend(sr.images)

    focus = data.get("focus") if isinstance(data.get("focus"), dict) else {}
    focus_no = int(focus["no"]) if focus.get("no") is not None else None
    focus_root = int(focus["root"]) if focus.get("root") is not None else None

    return TopicDetail(
        topic_id=int(data.get("id") or 0),
        title=str(data.get("title") or ""),
        url=abs_url(str(data.get("url") or f"/t/{data.get('id', 0)}/"), base_url),
        forum_slug=f_slug,
        forum_name=f_name,
        author=parse_user_brief(data.get("author"), base_url=base_url),
        body_html=body_html,
        body_md=body_md,
        raw_body=raw_body,
        created_at=created_at,
        created_ts=parse_iso_timestamp(created_at),
        edited_at=str(data.get("edited_at") or ""),
        reply_count=int(data.get("reply_count") or 0),
        floor_count=int(data.get("floor_count") or len(replies)),
        view_count=int(data.get("view_count") or 0),
        like_count=int(data.get("like_count") or 0),
        dislike_count=int(data.get("dislike_count") or 0),
        bookmark_count=int(data.get("bookmark_count") or 0),
        tip_points=int(data.get("tip_points") or 0),
        tip_count=int(data.get("tip_count") or 0),
        pinned=bool(data.get("pinned", False)),
        featured=bool(data.get("featured", False)),
        closed=bool(data.get("closed", False)),
        locked=bool(data.get("locked", False)),
        muted=bool(data.get("muted", False)),
        kind=str(data.get("kind") or ""),
        special_ended=bool(data.get("special_ended", False)),
        layout=layout,
        reply_order_desc=bool(data.get("reply_order_desc", False)),
        can_reply=bool(data.get("can_reply", False)),
        can_manage=bool(data.get("can_manage", False)),
        can_edit=bool(data.get("can_edit", False)),
        can_delete=bool(data.get("can_delete", False)),
        my_vote=int(data.get("my_vote") or 0),
        bookmarked=bool(data.get("bookmarked", False)),
        following_author=data.get("following_author") if isinstance(data.get("following_author"), bool) else None,
        device=str(data.get("device") or ""),
        listing=data.get("listing") if isinstance(data.get("listing"), dict) else None,
        pinned_replies=pinned_replies,
        top_lit=top_lit,
        replies=replies,
        images=all_images,
        next_cursor=str(data.get("next") or ""),
        prev_cursor=str(data.get("prev") or ""),
        focus_no=focus_no,
        focus_root=focus_root,
    )


def parse_user_profile(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> UserProfile:
    brief = parse_user_brief(data, base_url=base_url)
    created_at = str(data.get("created_at") or "")
    pts = data.get("points")
    grw = data.get("growth")
    return UserProfile(
        uid=brief.uid,
        username=brief.username,
        url=brief.url,
        avatar=brief.avatar,
        level=brief.level,
        level_name=brief.level_name,
        is_staff=brief.is_staff,
        uid_vanity=brief.uid_vanity,
        verifies=brief.verifies,
        bio=str(data.get("bio") or ""),
        points=int(pts) if isinstance(pts, (int, float)) else None,
        growth=int(grw) if isinstance(grw, (int, float)) else None,
        online=bool(data.get("online", False)),
        locked=bool(data.get("locked", False)),
        created_at=created_at,
        created_ts=parse_iso_timestamp(created_at),
        following_count=int(data.get("following_count") or 0),
        follower_count=int(data.get("follower_count") or 0),
        topic_count=int(data.get("topic_count") or 0),
        reply_count=int(data.get("reply_count") or 0),
        following=data.get("following") if isinstance(data.get("following"), bool) else None,
        blocked=data.get("blocked") if isinstance(data.get("blocked"), bool) else None,
        can_message=data.get("can_message") if isinstance(data.get("can_message"), bool) else None,
        message_token=str(data.get("message_token") or ""),
    )


def parse_me_profile(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> MeProfile:
    base = parse_user_profile(data, base_url=base_url)
    checkin = data.get("checkin") if isinstance(data.get("checkin"), dict) else {}
    unread_msg_raw = data.get("unread_messages")
    return MeProfile(
        **{k: getattr(base, k) for k in UserProfile.__dataclass_fields__},
        email_verified=bool(data.get("email_verified", True)),
        can_speak=bool(data.get("can_speak", True)),
        can_manage=bool(data.get("can_manage", False)),
        in_debt=bool(data.get("in_debt", False)),
        unread_notifications=int(data.get("unread_notifications") or 0),
        unread_messages=int(unread_msg_raw) if isinstance(unread_msg_raw, (int, float)) else None,
        checked_today=bool(checkin.get("checked_today", False)),
        checkin_streak=int(checkin.get("streak") or 0),
        bookmark_topic_count=int(data.get("bookmark_topic_count") or 0),
        bookmark_reply_count=int(data.get("bookmark_reply_count") or 0),
        wallets=dict(data.get("wallets") or {}),
        personal=dict(data.get("personal") or {}),
        privacy=dict(data.get("privacy") or {}),
    )


def parse_notifications(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> NotificationPage:
    items: list[NotificationItem] = []
    for raw in data.get("notifications") or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "system")
        topic = raw.get("topic") if isinstance(raw.get("topic"), dict) else {}
        topic_url = abs_url(html_mod.unescape(str(topic.get("url") or "")), base_url)
        url_topic_id, url_reply_no, url_reply_id = extract_topic_target(topic_url)
        content = str(raw.get("content") or "")
        content_html = str(raw.get("content_html") or "")
        content_md = content.strip()
        if not content_md and content_html:
            content_md, _ = html_to_markdown(content_html, base_url=base_url)
        created_at = str(raw.get("created_at") or "")
        sender_raw = raw.get("sender")
        items.append(
            NotificationItem(
                id=int(raw.get("id") or 0),
                kind=kind,
                kind_label=str(raw.get("kind_label") or NOTIFICATION_KIND_LABELS.get(kind, kind)),
                content=content,
                content_md=content_md,
                sender=parse_user_brief(sender_raw, base_url=base_url) if isinstance(sender_raw, dict) else None,
                read=bool(raw.get("read", False)),
                created_at=created_at,
                created_ts=parse_iso_timestamp(created_at),
                topic_id=int(topic["id"]) if topic.get("id") is not None else url_topic_id,
                topic_title=str(topic.get("title") or ""),
                topic_url=topic_url,
                reply_id=int(topic["reply_id"]) if topic.get("reply_id") is not None else url_reply_id,
                reply_no=int(topic["reply_no"]) if topic.get("reply_no") is not None else url_reply_no,
            )
        )
    by_kind = {
        str(k): int(v)
        for k, v in (data.get("unread_by_kind") or {}).items()
        if isinstance(v, (int, float))
    }
    return NotificationPage(
        notifications=items,
        unread=int(data.get("unread") or 0),
        unread_by_kind=by_kind,
        total=int(data.get("total") or len(items)),
        next_cursor=str(data.get("next") or ""),
    )


def parse_conversations(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> list[MessageConversation]:
    out: list[MessageConversation] = []
    for raw in data.get("conversations") or []:
        if not isinstance(raw, dict):
            continue
        last_at = str(raw.get("last_at") or "")
        other_raw = raw.get("other")
        out.append(
            MessageConversation(
                token=str(raw.get("token") or ""),
                other=parse_user_brief(other_raw, base_url=base_url) if isinstance(other_raw, dict) else None,
                preview=str(raw.get("preview") or ""),
                last_at=last_at,
                last_ts=parse_iso_timestamp(last_at),
                unread=int(raw.get("unread") or 0),
                from_me=bool(raw.get("from_me", False)),
                pinned=bool(raw.get("pinned", False)),
            )
        )
    return out


def parse_message_thread(token: str, data: dict[str, Any], *, base_url: str = "https://sb.sb") -> MessageThread:
    msgs: list[MessageItem] = []
    for raw in data.get("messages") or []:
        if not isinstance(raw, dict):
            continue
        content = str(raw.get("content") or "")
        content_html = str(raw.get("content_html") or "")
        content_md = content.strip()
        if not content_md and content_html:
            content_md, _ = html_to_markdown(content_html, base_url=base_url)
        created_at = str(raw.get("created_at") or "")
        msgs.append(
            MessageItem(
                id=int(raw.get("id") or 0),
                from_me=bool(raw.get("from_me", False)),
                content=content,
                content_md=content_md,
                reply_to=int(raw["reply_to"]) if raw.get("reply_to") is not None else None,
                created_at=created_at,
                created_ts=parse_iso_timestamp(created_at),
                read=bool(raw.get("read", False)),
            )
        )
    other_raw = data.get("other")
    return MessageThread(
        token=token,
        other=parse_user_brief(other_raw, base_url=base_url) if isinstance(other_raw, dict) else None,
        messages=msgs,
        total=int(data.get("total") or len(msgs)),
        has_earlier=bool(data.get("has_earlier", False)),
        oldest_id=int(data["oldest_id"]) if data.get("oldest_id") is not None else None,
        gone=bool(data.get("gone", False)),
        blocked=bool(data.get("blocked", False)),
        can_send=bool(data.get("can_send", True)),
        pinned=bool(data.get("pinned", False)),
        online=bool(data.get("online", False)),
    )


def parse_points_page(data: dict[str, Any]) -> PointsPage:
    entries: list[PointEntry] = []
    for raw in data.get("entries") or []:
        if not isinstance(raw, dict):
            continue
        created_at = str(raw.get("created_at") or "")
        entries.append(
            PointEntry(
                points=int(raw.get("points") or 0),
                growth=int(raw.get("growth") or 0),
                reason=str(raw.get("reason") or ""),
                reason_label=str(raw.get("reason_label") or raw.get("reason") or ""),
                note=str(raw.get("note") or ""),
                balance_points=int(raw.get("balance_points") or 0),
                created_at=created_at,
                created_ts=parse_iso_timestamp(created_at),
            )
        )
    return PointsPage(
        entries=entries,
        points=int(data.get("points") or 0),
        growth=int(data.get("growth") or 0),
        total=int(data.get("total") or len(entries)),
        next_cursor=str(data.get("next") or ""),
    )


def parse_user_replies(data: dict[str, Any], *, base_url: str = "https://sb.sb") -> tuple[list[UserReplySummary], int, str]:
    out: list[UserReplySummary] = []
    for raw in data.get("replies") or []:
        if not isinstance(raw, dict):
            continue
        topic = raw.get("topic") if isinstance(raw.get("topic"), dict) else {}
        created_at = str(raw.get("created_at") or "")
        out.append(
            UserReplySummary(
                id=int(raw.get("id") or 0),
                no=int(raw.get("no") or 0),
                excerpt=str(raw.get("excerpt") or ""),
                created_at=created_at,
                created_ts=parse_iso_timestamp(created_at),
                light_count=int(raw.get("light_count") or 0),
                url=abs_url(str(raw.get("url") or ""), base_url),
                topic_id=int(topic.get("id") or 0),
                topic_title=str(topic.get("title") or ""),
                topic_url=abs_url(str(topic.get("url") or ""), base_url),
            )
        )
    return out, int(data.get("total") or len(out)), str(data.get("next") or "")


def parse_posting_notice(data: dict[str, Any]) -> PostingNotice:
    req = bool(data.get("required", False))
    notice = data.get("notice") if isinstance(data.get("notice"), dict) else {}
    rules = notice.get("rules") if isinstance(notice.get("rules"), dict) else {}
    rem = notice.get("remaining", data.get("remaining"))
    return PostingNotice(
        required=req,
        title=str(notice.get("title") or "发帖前，请先阅读以下提示"),
        items=[
            {"heading": str(it.get("heading") or ""), "text": str(it.get("text") or "")}
            for it in (notice.get("items") or [])
            if isinstance(it, dict)
        ],
        rules_text=str(rules.get("text") or ""),
        rules_url=str(rules.get("url") or ""),
        button=str(notice.get("button") or "我已阅读，开始发帖"),
        note=str(notice.get("note") or ""),
        seconds=int(notice.get("seconds") or 30),
        remaining=int(rem) if isinstance(rem, (int, float)) else None,
    )


def parse_checkin_status(data: dict[str, Any]) -> CheckinStatus:
    return CheckinStatus(
        enabled=bool(data.get("enabled", True)),
        checked_today=bool(data.get("checked_today", False)),
        streak=int(data.get("streak") or 0),
        longest=int(data.get("longest") or 0),
        total_days=int(data.get("total_days") or 0),
        month_days=int(data.get("month_days") or 0),
        today_count=int(data.get("today_count") or 0),
        crit_pct=int(data.get("crit_pct") or 0),
        crit_cards=int(data.get("crit_cards") or 0),
        result=data.get("result") if isinstance(data.get("result"), dict) else None,
        message=str(data.get("message") or ""),
    )


def parse_rss_feed(xml_text: str, *, base_url: str = "https://sb.sb") -> list[TopicSummary]:
    """Parse sb.sb RSS 2.0 XML feed into TopicSummary items."""
    root = ET.fromstring(xml_text)
    dc_ns = "{http://purl.org/dc/elements/1.1/}"
    items: list[TopicSummary] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        tid, _ = extract_topic_id(link)
        desc = html_to_plain_text(item.findtext("description") or "")
        creator = (item.findtext(f"{dc_ns}creator") or item.findtext("author") or "未知用户").strip()
        cat_name = (item.findtext("category") or "").strip()
        cat_slug = normalize_forum(cat_name) if cat_name else ""
        pub_date = (item.findtext("pubDate") or "").strip()
        ts = parse_iso_timestamp(pub_date)
        items.append(
            TopicSummary(
                topic_id=tid or 0,
                title=title,
                url=abs_url(link, base_url),
                forum_slug=cat_slug,
                forum_name=cat_name or forum_short(cat_slug),
                author=UserBrief(username=creator),
                created_at=pub_date,
                created_ts=ts,
                last_reply_at=pub_date,
                last_reply_ts=ts,
                description=desc,
            )
        )
    return items
