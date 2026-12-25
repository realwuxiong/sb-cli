"""Cookie-based web session client and HTML parsers for sb.sb (烧饼论坛).

Allows full authenticated browsing, posting, replying, voting, lighting,
bookmarking, searching, notifications, DMs, and points lookup using a
browser Cookie / Copy-as-cURL session (no OIDC app registration required).
"""

from __future__ import annotations

import gzip
import hashlib
import html as html_mod
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from sb_cli.config import Config, merge_cookie_header
from sb_cli.parsers import (
    CheckinStatus,
    FloorBox,
    MeProfile,
    MessageConversation,
    MessageItem,
    MessageThread,
    NotificationItem,
    NotificationPage,
    PointEntry,
    PointsPage,
    PostImage,
    ReplyItem,
    TopicDetail,
    TopicListPage,
    TopicSummary,
    UserBrief,
    UserProfile,
    abs_url,
    extract_topic_id,
    extract_topic_target,
    forum_short,
    html_to_markdown,
    html_to_plain_text,
    normalize_forum,
    parse_iso_timestamp,
)


class WebSessionError(Exception):
    """Raised when a Cookie web-session request fails."""


class WebAuthExpiredError(WebSessionError):
    """Raised when the imported Cookie session is missing or expired."""


@dataclass
class ParsedForm:
    action: str = ""
    method: str = "POST"
    form_id: str = ""
    css_class: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    textareas: list[str] = field(default_factory=list)
    selects: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    buttons: list[tuple[str, str, str]] = field(default_factory=list)  # (name, value, label)
    raw_text: str = ""


class _FormExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[ParsedForm] = []
        self._cur: ParsedForm | None = None
        self._cur_select: str | None = None
        self._cur_opt_val: str | None = None
        self._cur_opt_txt: list[str] = []
        self._cur_btn: tuple[str, str] | None = None
        self._cur_btn_txt: list[str] = []
        self._cur_textarea: str | None = None
        self._cur_ta_txt: list[str] = []
        self._text_parts: list[str] = []

    def _flush_option(self) -> None:
        if self._cur is not None and self._cur_select is not None and self._cur_opt_val is not None:
            lbl = " ".join("".join(self._cur_opt_txt).split())
            val = self._cur_opt_val if self._cur_opt_val != "" else lbl
            self._cur.selects[self._cur_select].append((val, lbl))
        self._cur_opt_val = None
        self._cur_opt_txt = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if t == "form":
            self._cur = ParsedForm(
                action=amap.get("action", ""),
                method=(amap.get("method") or "GET").upper(),
                form_id=amap.get("id", ""),
                css_class=amap.get("class", ""),
                attrs=amap,
            )
            self._text_parts = []
            return
        if self._cur is None:
            return
        if t == "input":
            name = amap.get("name", "")
            itype = amap.get("type", "text").lower()
            if name:
                if itype in ("checkbox", "radio"):
                    if "checked" in amap:
                        self._cur.fields[name] = amap.get("value", "1")
                elif itype not in ("submit", "button", "file"):
                    self._cur.fields[name] = amap.get("value", "")
                elif itype == "submit":
                    self._cur.buttons.append((name, amap.get("value", ""), amap.get("value", "")))
        elif t == "textarea":
            name = amap.get("name", "")
            if name:
                self._cur.textareas.append(name)
                self._cur_textarea = name
                self._cur_ta_txt = []
        elif t == "select":
            name = amap.get("name", "")
            if name:
                self._cur_select = name
                self._cur.selects.setdefault(name, [])
        elif t == "option" and self._cur_select is not None:
            self._flush_option()
            self._cur_opt_val = amap.get("value", "")
            self._cur_opt_txt = []
            if "selected" in amap:
                self._cur.fields[self._cur_select] = self._cur_opt_val
        elif t == "optgroup" and self._cur_select is not None:
            self._flush_option()
        elif t == "button":
            self._cur_btn = (amap.get("name", ""), amap.get("value", ""))
            self._cur_btn_txt = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._cur is None:
            return
        if t == "textarea" and self._cur_textarea is not None:
            self._cur.fields[self._cur_textarea] = "".join(self._cur_ta_txt)
            self._cur_textarea = None
            self._cur_ta_txt = []
        elif t == "option" and self._cur_select is not None and self._cur_opt_val is not None:
            self._flush_option()
        elif t == "optgroup" and self._cur_select is not None:
            self._flush_option()
        elif t == "select":
            self._flush_option()
            self._cur_select = None
        elif t == "button" and self._cur_btn is not None:
            lbl = " ".join("".join(self._cur_btn_txt).split())
            self._cur.buttons.append((self._cur_btn[0], self._cur_btn[1], lbl))
            self._cur_btn = None
            self._cur_btn_txt = []
        elif t == "form":
            self._cur.raw_text = " ".join("".join(self._text_parts).split())
            self.forms.append(self._cur)
            self._cur = None
            self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._cur is None:
            return
        if self._cur_textarea is not None:
            self._cur_ta_txt.append(data)
        elif self._cur_opt_val is not None:
            self._cur_opt_txt.append(data)
        elif self._cur_btn is not None:
            self._cur_btn_txt.append(data)
        self._text_parts.append(data)


def extract_forms_from_html(html_text: str) -> list[ParsedForm]:
    parser = _FormExtractor()
    parser.feed(html_text or "")
    parser.close()
    return parser.forms


def _div_contents(source: str, css_class: str) -> str:
    """Extract the div body even with nested divs and omitted </li> tags."""
    opening = re.search(rf'<div\s+class="{re.escape(css_class)}"[^>]*>', source)
    if not opening:
        return ""
    depth = 1
    for tag in re.compile(r'</?div\b[^>]*>', re.I).finditer(source, opening.end()):
        depth += -1 if tag[0].startswith("</") else 1
        if not depth:
            return source[opening.end():tag.start()]
    return ""


class _TopicActions(_FormExtractor):
    """sb.sb replaces both vote forms with read-only spans after a vote."""

    def __init__(self, source: str) -> None:
        super().__init__()
        self.my_vote = 0
        self.bookmarked: bool | None = None
        self.disabled: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        self._action = ""
        self._in_label = False
        self.feed(_div_contents(source, "topic-actions") or source)
        self.close()
        for form in self.forms:
            if re.search(r"/t/\d+/bookmark/$", form.action) and form.fields.get("bookmark") in ("0", "1"):
                self.bookmarked = form.fields["bookmark"] == "0"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if tag not in ("span", "button"):
            return
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if "topic-action-label" in classes and self._action:
            self._in_label = True
            self.counts[self._action] = 0
            return
        for action in ("up", "down", "save"):
            if f"topic-action--{action}" not in classes:
                continue
            self._action = action
            active = "is-on" in classes or attr.get("aria-pressed") == "true"
            if action == "save":
                self.bookmarked = active
            elif active:
                self.my_vote = 1 if action == "up" else -1
            if "is-off" in classes or "disabled" in attr:
                self.disabled[action] = attr.get("title") or "当前无法执行该操作"
            break

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self._in_label:
            number = re.search(r"\d[\d,.]*[KkWwMm]?", data)
            if number:
                self.counts[self._action] = _parse_int_abbrev(number[0]) or 0

    def handle_endtag(self, tag: str) -> None:
        super().handle_endtag(tag)
        if tag == "span" and self._in_label:
            self._in_label = False
            self._action = ""

    def apply_to(self, detail: TopicDetail) -> None:
        detail.my_vote = self.my_vote
        if self.bookmarked is not None:
            detail.bookmarked = self.bookmarked
        if detail.source == "web":
            detail.like_count = self.counts.get("up", 0)
            detail.dislike_count = self.counts.get("down", 0)
            detail.bookmark_count = self.counts.get("save", 0)


def _decode_body(raw_bytes: bytes, content_encoding: str | None) -> str:
    data = raw_bytes
    if content_encoding and "gzip" in content_encoding.lower():
        try:
            data = gzip.decompress(raw_bytes)
        except OSError:
            pass
    return data.decode("utf-8", errors="replace")


def _is_cf_challenge(status: int, headers: Any, body: str) -> bool:
    if headers is not None and "challenge" in (headers.get("cf-mitigated", "") or "").lower():
        return True
    if status in (403, 503):
        low = body.lower()
        return any(m in low for m in ("challenges.cloudflare.com", "cf-challenge", "_cf_chl_opt", "<title>just a moment...</title>"))
    return False


def _parse_int_abbrev(raw: str) -> int | None:
    s = (raw or "").strip().replace(",", "").upper()
    if not s:
        return None
    try:
        if s.endswith("K"):
            return int(float(s[:-1]) * 1000)
        if s.endswith("W"):
            return int(float(s[:-1]) * 10000)
        if s.endswith("M"):
            return int(float(s[:-1]) * 1000000)
        return int(float(s))
    except ValueError:
        return None


# ── HTML Parsers for Logged-In Web Pages ─────────────────────────


def parse_logged_in_user_html(html_text: str, *, base_url: str = "https://sb.sb") -> MeProfile | None:
    """Extract logged-in user info (with public_uid, points, growth, wallets, unread) from sb.sb HTML."""
    if not html_text:
        return None

    # Capture entire sidebar user-card (up to the next card or </aside>)
    side_card = ""
    m_card = re.search(
        r'<div class="card sidebar-card user-card">.*?(?=<div class="card\b|</aside>|$)',
        html_text,
        re.S,
    )
    if m_card:
        side_card = m_card.group(0)

    nav_block = ""
    m_nav = re.search(r'class="[^"]*nav-user[^"]*"[^>]*>.*?(?=</nav>|</header>|<main)', html_text, re.S)
    if m_nav:
        nav_block = m_nav.group(0)

    # Prefer public_uid from sidebar user-card (/u/<public_uid>/) over internal window.BBS_UID
    uid = 0
    for block in (side_card, nav_block):
        m_u = re.search(r'href="/u/(\d+)/"', block)
        if m_u:
            uid = int(m_u.group(1))
            break
    if not uid:
        m_uid = re.search(r"window\.BBS_UID\s*=\s*(\d+)", html_text)
        if m_uid:
            uid = int(m_uid.group(1))
    if uid <= 0:
        return None

    username = ""
    for pat, src in (
        (r'class="user-name"[^>]*>(?:<[^>]+>)*([^<]+)', side_card or html_text),
        (r'class="[^"]*nav-user-name[^"]*"[^>]*>(?:<[^>]+>)*([^<]+)', nav_block or html_text),
        (rf'href="/u/{uid}/"[^>]*>(?:<[^>]+>)*([^<]+)', side_card or nav_block or html_text),
    ):
        m = re.search(pat, src)
        if m and m.group(1).strip() and m.group(1).strip() != "访客":
            username = html_mod.unescape(m.group(1).strip())
            break
    if not username:
        username = f"UID {uid}"

    level: int | None = None
    m_lv = re.search(r'class="level-badge-n"[^>]*>Lv\.(\d+)<', side_card or html_text)
    if m_lv:
        level = int(m_lv.group(1))
    level_name = ""
    m_lvn = re.search(r'title="Lv\.\d+\s+([^·"]+)', side_card or html_text)
    if m_lvn:
        level_name = m_lvn.group(1).strip()

    points: int | None = None
    growth: int | None = None
    topic_count = 0
    wallets: dict[str, Any] = {}
    search_stats = side_card or html_text
    for lbl, val_html in re.findall(
        r'<span class="user-stat-label">([^<]+)</span>\s*<span class="user-stat-value">(.*?)</span>',
        search_stats,
        re.S,
    ):
        lbl_s = lbl.strip()
        val_txt = re.sub(r"<small\b.*?</small>", "", val_html, flags=re.S)
        val_txt = html_to_plain_text(val_txt)
        num = _parse_int_abbrev(val_txt)
        if num is None:
            continue
        if lbl_s == "烧饼" or "财富" in lbl_s:
            points = num
        elif "成长" in lbl_s:
            growth = num
        elif "帖子" in lbl_s or "主题" in lbl_s:
            topic_count = num
        elif "游戏币" in lbl_s:
            wallets["game_coins"] = num
        elif "大米" in lbl_s:
            wallets["dami"] = num
        elif "毛豆" in lbl_s:
            wallets["maodou"] = num
        elif "股票" in lbl_s:
            wallets["mantou"] = {"available": num, "frozen": 0}

    unread_notif = 0
    unread_dm: int | None = 0

    m_json_notif = re.search(
        r'"noticeURL"\s*:\s*"/u/\d+/notifications/[^"]*"\s*,\s*"notices"\s*:\s*(\d+)',
        html_text,
    )
    if m_json_notif:
        unread_notif = int(m_json_notif.group(1))
    else:
        for m_na in re.finditer(r'<a\b[^>]*href="/u/\d+/notifications/[^"]*"[^>]*>(.*?)</a>', html_text, re.S):
            m_nb = re.search(r'<(?![^>]*\bhidden\b)[^>]*class="[^"]*(?:badge|unread)[^"]*"[^>]*>\s*(\d+)\s*<', m_na.group(1))
            if m_nb:
                unread_notif = int(m_nb.group(1))
                break
        else:
            stripped_dm_links = re.sub(r'<a\b[^>]*href="/messages/"[^>]*>.*?</a>', "", html_text, flags=re.S)
            m_nb = re.search(r'class="[^"]*notify-badge[^"]*"[^>]*>\s*(\d+)\s*<', stripped_dm_links)
            if m_nb:
                unread_notif = int(m_nb.group(1))

    m_json_dm = re.search(r'"messageURL"\s*:\s*"/messages/"\s*,\s*"messages"\s*:\s*(\d+)', html_text)
    if m_json_dm:
        unread_dm = int(m_json_dm.group(1))
    else:
        for m_da in re.finditer(r'<a\b[^>]*href="/messages/"[^>]*>(.*?)</a>', html_text, re.S):
            m_dm = re.search(r'<(?![^>]*\bhidden\b)[^>]*class="[^"]*(?:badge|unread)[^"]*"[^>]*>\s*(\d+)\s*<', m_da.group(1))
            if m_dm:
                unread_dm = int(m_dm.group(1))
                break

    return MeProfile(
        uid=uid,
        username=username,
        url=f"{base_url.rstrip('/')}/u/{uid}/",
        level=level,
        level_name=level_name,
        points=points,
        growth=growth,
        online=True,
        topic_count=topic_count,
        unread_notifications=unread_notif,
        unread_messages=unread_dm,
        wallets=wallets,
    )


def parse_web_topic_list_html(
    html_text: str,
    *,
    base_url: str = "https://sb.sb",
    forum: str = "",
    source: str = "web",
    keyword: str = "",
) -> TopicListPage:
    """Parse <li class='post-item'> items from sb.sb HTML pages (/search/, /bookmarks/, /following/, etc.)."""
    topics: list[TopicSummary] = []
    # Split on <li class="post-item
    chunks = re.split(r'(?=<li\s+class="post-item\b)', html_text or "")
    for chunk in chunks[1:]:
        # Skip topic detail entries (post-entry)
        head = chunk[:160]
        if "post-entry" in head:
            continue
        m_title = re.search(r'<a[^>]*class="[^"]*post-title[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
        if not m_title:
            continue
        href = m_title.group(1)
        tid, _ = extract_topic_id(href)
        if not tid:
            continue
        title = html_to_plain_text(m_title.group(2))

        f_slug = forum
        f_name = ""
        m_forum = re.search(r'href="/go/([^/"]+)/"[^>]*>([^<]+)<', chunk)
        if m_forum:
            f_slug = m_forum.group(1).strip()
            f_name = html_mod.unescape(m_forum.group(2).strip())

        author_uid = 0
        author_name = "火星人"
        m_auth = re.search(r'class="post-meta-author"[^>]*>.*?href="/u/(\d+)/"[^>]*>(?:.*?<svg.*?</svg>)?(.*?)</a>', chunk, re.S)
        if m_auth:
            author_uid = int(m_auth.group(1))
            author_name = html_to_plain_text(m_auth.group(2)) or f"UID {author_uid}"

        views = 0
        replies = 0
        m_v = re.search(r'class="post-meta-views"[^>]*>(?:.*?</svg>)?\s*([0-9.,KkWw]+)', chunk, re.S)
        if m_v:
            views = _parse_int_abbrev(m_v.group(1)) or 0
        m_r = re.search(r'class="post-meta-replies"[^>]*>(?:.*?</svg>)?\s*([0-9.,KkWw]+)', chunk, re.S)
        if m_r:
            replies = _parse_int_abbrev(m_r.group(1)) or 0

        times = re.findall(r'<time[^>]*datetime="([^"]+)"', chunk)
        last_at = times[-1] if times else ""
        created_at = times[0] if times else ""

        pinned = "topic-pinned" in head or "置顶" in chunk[:600]
        featured = "featured" in head or "精华" in chunk[:600]
        kind = ""
        for k_tok in ("redpacket", "bounty", "poll", "prize"):
            if k_tok in head:
                kind = k_tok
                break

        topics.append(
            TopicSummary(
                topic_id=tid,
                title=title,
                url=abs_url(href, base_url),
                forum_slug=f_slug,
                forum_name=f_name or forum_short(f_slug),
                author=UserBrief(uid=author_uid, username=author_name, url=abs_url(f"/u/{author_uid}/", base_url) if author_uid else ""),
                created_at=created_at,
                created_ts=parse_iso_timestamp(created_at),
                last_reply_at=last_at,
                last_reply_ts=parse_iso_timestamp(last_at),
                reply_count=replies,
                view_count=views,
                pinned=pinned,
                featured=featured,
                kind=kind,
            )
        )

    # Next page link in pagination
    next_cursor = ""
    m_next = re.search(r'class="[^"]*is-next[^"]*"[^>]*>\s*<a[^>]*href="([^"]+)"', html_text or "")
    if m_next:
        next_cursor = m_next.group(1)

    return TopicListPage(
        topics=topics,
        sort="comment",
        forum=forum,
        total=len(topics),
        next_cursor=next_cursor,
        source=source,
        keyword=keyword,
    )


def parse_web_topic_html(html_text: str, topic_id: int, *, base_url: str = "https://sb.sb") -> TopicDetail:
    """Parse a full topic HTML page (used when a topic is login-locked on /api/v1/)."""
    title = ""
    m_t = re.search(r'<h1[^>]*class="[^"]*post-content-title[^"]*"[^>]*>(.*?)</h1>', html_text, re.S)
    if m_t:
        title = html_to_plain_text(m_t.group(1))

    f_slug = ""
    f_name = ""
    m_bc = re.search(r'class="breadcrumb".*?href="/go/([^/"]+)/"[^>]*>([^<]+)<', html_text, re.S)
    if m_bc:
        f_slug = m_bc.group(1).strip()
        f_name = html_mod.unescape(m_bc.group(2).strip())

    views = 0
    replies_cnt = 0
    m_st = re.search(r'class="post-content-stats">(.*?)</div>', html_text, re.S)
    if m_st:
        nums = re.findall(r"</svg>\s*([0-9.,KkWw]+)", m_st.group(1))
        if len(nums) >= 1:
            views = _parse_int_abbrev(nums[0]) or 0
        if len(nums) >= 2:
            replies_cnt = _parse_int_abbrev(nums[1]) or 0

    img_counter = [1]
    entries = re.split(r'(?=<li\s+class="post-item post-entry\b)', html_text or "")[1:]
    op_author = UserBrief()
    op_body_html = ""
    op_body_md = ""
    op_created = ""
    all_images: list[PostImage] = []
    replies: list[ReplyItem] = []

    for idx, chunk in enumerate(entries):
        m_id = re.search(r'id="post-(\d+)"', chunk[:160])
        pid = int(m_id.group(1)) if m_id else 0
        m_rno = re.search(r'data-reply-no="(\d+)"', chunk[:160])
        rno = int(m_rno.group(1)) if m_rno else 0

        u_uid = 0
        u_name = "火星人"
        m_u = re.search(r'class="[^"]*post-author[^"]*"[^>]*href="/u/(\d+)/"[^>]*>(.*?)</a>', chunk, re.S)
        if not m_u:
            m_u = re.search(r'href="/u/(\d+)/"[^>]*class="[^"]*post-author[^"]*"[^>]*>(.*?)</a>', chunk, re.S)
        if m_u:
            u_uid = int(m_u.group(1))
            u_name = html_to_plain_text(m_u.group(2)) or f"UID {u_uid}"
        u_lv: int | None = None
        m_lv = re.search(r'class="level-badge-n"[^>]*>Lv\.(\d+)<', chunk)
        if m_lv:
            u_lv = int(m_lv.group(1))
        author = UserBrief(uid=u_uid, username=u_name, level=u_lv, url=abs_url(f"/u/{u_uid}/", base_url) if u_uid else "")

        m_tm = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        created_at = m_tm.group(1) if m_tm else ""

        b_html = _div_contents(chunk, "post-content")

        if idx == 0 and rno == 0:
            op_author = author
            op_created = created_at
            op_body_html = b_html
            op_body_md, b_imgs = html_to_markdown(b_html, base_url=base_url, image_start_idx=img_counter[0], floor_label="#0 楼主")
            img_counter[0] += len(b_imgs)
            all_images.extend(b_imgs)
            continue

        b_md, b_imgs = html_to_markdown(b_html, base_url=base_url, image_start_idx=img_counter[0], floor_label=f"#{rno}")
        img_counter[0] += len(b_imgs)
        all_images.extend(b_imgs)

        # Parse nested floor-box items if present
        box_obj: FloorBox | None = None
        if 'class="floor-box"' in chunk:
            sub_items: list[ReplyItem] = []
            for sb in re.split(r'(?=<div class="floor-box-item")', chunk)[1:]:
                sm_id = re.search(r'id="post-(\d+)"', sb[:140])
                sm_no = re.search(r'data-reply-no="(\d+)"', sb[:140])
                sm_u = re.search(r'class="post-author"[^>]*href="/u/(\d+)/"[^>]*>(.*?)</a>', sb, re.S)
                if not sm_u:
                    sm_u = re.search(r'href="/u/(\d+)/"[^>]*>(.*?)</a>', sb, re.S)
                sm_b = re.search(r'class="floor-box-body"[^>]*>(.*?)</span>', sb, re.S)
                sm_t = re.search(r'<time[^>]*datetime="([^"]+)"', sb)
                s_md, _ = html_to_markdown(sm_b.group(1) if sm_b else "", base_url=base_url)
                su_uid = int(sm_u.group(1)) if sm_u else 0
                su_name = html_to_plain_text(sm_u.group(2)) if sm_u else "火星人"
                sub_items.append(
                    ReplyItem(
                        id=int(sm_id.group(1)) if sm_id else 0,
                        no=int(sm_no.group(1)) if sm_no else 0,
                        parent_no=rno,
                        root_no=rno,
                        author=UserBrief(uid=su_uid, username=su_name),
                        body_md=s_md,
                        created_at=sm_t.group(1) if sm_t else "",
                        created_ts=parse_iso_timestamp(sm_t.group(1) if sm_t else ""),
                        is_op=(su_uid == op_author.uid and su_uid > 0),
                    )
                )
            if sub_items:
                box_obj = FloorBox(replies=sub_items, total=len(sub_items))

        replies.append(
            ReplyItem(
                id=pid,
                no=rno or len(replies) + 1,
                author=author,
                body_html=b_html,
                body_md=b_md,
                created_at=created_at,
                created_ts=parse_iso_timestamp(created_at),
                is_op=(u_uid == op_author.uid and u_uid > 0) or ("post-user-group--op" in chunk[:1400]),
                images=b_imgs,
                box=box_obj,
            )
        )

    detail = TopicDetail(
        topic_id=topic_id,
        title=title or f"主题 #{topic_id}",
        url=f"{base_url.rstrip('/')}/t/{topic_id}/",
        forum_slug=f_slug,
        forum_name=f_name or forum_short(f_slug),
        author=op_author,
        body_html=op_body_html,
        body_md=op_body_md,
        created_at=op_created,
        created_ts=parse_iso_timestamp(op_created),
        reply_count=replies_cnt or len(replies),
        floor_count=len(replies),
        view_count=views,
        can_reply=('name="body"' in html_text),
        replies=replies,
        images=all_images,
        source="web",
    )
    _TopicActions(html_text).apply_to(detail)
    return detail


def parse_web_notifications_html(html_text: str, *, base_url: str = "https://sb.sb") -> NotificationPage:
    items: list[NotificationItem] = []
    # Split HTML5 <li class="post-item notification-item ..."> (closing </li> is omitted by sb.sb)
    chunks = re.split(r'(?=<li\s+class="[^"]*notification-item\b)', html_text or "")[1:]
    for li in chunks:
        # Stop at closing </ul> if last item
        ul_end = li.find("</ul>")
        if ul_end != -1:
            li = li[:ul_end]
        opening = re.match(r'<li\s+class="([^"]*)"', li)
        is_unread = bool(opening and any(cls == "unread" or cls.endswith("-unread") for cls in opening[1].split()))

        kind_lbl = "通知"
        m_k = re.search(r'class="[^"]*notification-kind[^"]*"[^>]*>(.*?)</span>', li, re.S)
        if m_k:
            kind_lbl = html_to_plain_text(m_k.group(1)) or "通知"
        kind_map = {"回复": "reply", "提及": "mention", "支持": "like", "点亮": "light", "奖励": "points", "邀请": "invite", "通知": "system"}
        kind_key = kind_map.get(kind_lbl, "system")

        sender: UserBrief | None = None
        m_u = re.search(r'class="post-title"[^>]*href="/u/(\d+)/"[^>]*>(.*?)</a>', li, re.S)
        if not m_u:
            m_u = re.search(r'href="/u/(\d+)/"[^>]*class="post-title"[^>]*>(.*?)</a>', li, re.S)
        if m_u:
            sender = UserBrief(uid=int(m_u.group(1)), username=html_to_plain_text(m_u.group(2)))
        else:
            m_sys = re.search(r'<span class="post-title"[^>]*>(.*?)</span>', li, re.S)
            if m_sys:
                sender = UserBrief(uid=0, username=html_to_plain_text(m_sys.group(1)) or "系统")

        m_t = re.search(r'href="(/t/(\d+)/[^"]*)"[^>]*>(.*?)</a>', li, re.S)
        t_url = abs_url(html_mod.unescape(m_t.group(1)), base_url) if m_t else ""
        tid, rno, rid = extract_topic_target(t_url)
        t_title = html_to_plain_text(m_t.group(3)) if m_t else ""

        m_tm = re.search(r'<time[^>]*datetime="([^"]+)"', li)
        cat = m_tm.group(1) if m_tm else ""

        m_body = re.search(r'class="[^"]*notification-content[^"]*"[^>]*>(.*?)</div>\s*</div>', li, re.S)
        if m_body:
            content_md, _ = html_to_markdown(m_body.group(1), base_url=base_url)
            content_plain = html_to_plain_text(m_body.group(1))
        else:
            content_plain = html_to_plain_text(li)
            content_md = content_plain

        # The site supplies no notification ID in the page. A row number shifts with every new notification.
        key = json.dumps([kind_key, sender.uid if sender else None, cat, t_url, content_plain])
        notification_id = int.from_bytes(hashlib.sha256(key.encode()).digest()[:6], "big")
        items.append(
            NotificationItem(
                id=notification_id,
                kind=kind_key,
                kind_label=kind_lbl,
                content=content_plain,
                content_md=content_md or content_plain,
                sender=sender,
                read=not is_unread,
                created_at=cat,
                created_ts=parse_iso_timestamp(cat),
                topic_id=tid,
                topic_title=t_title,
                topic_url=t_url,
                reply_id=rid,
                reply_no=rno,
            )
        )
    unread_cnt = sum(1 for x in items if not x.read)
    return NotificationPage(notifications=items, unread=unread_cnt, total=len(items))


def parse_web_conversations_html(html_text: str, *, base_url: str = "https://sb.sb") -> list[MessageConversation]:
    convs: list[MessageConversation] = []
    for m in re.finditer(r'<(?:a|div|li)[^>]*class="[^"]*\bdm-conv\b[^"]*"[^>]*>.*?(?=</(?:a|li)>|<div class="dm-conv\b|$)', html_text or "", re.S):
        blk = m.group(0)
        m_href = re.search(r'href="/messages/([^/"]+)/"', blk)
        if not m_href:
            continue
        tok = m_href.group(1)
        m_name = re.search(r'class="[^"]*dm-conv-name[^"]*"[^>]*>(.*?)<', blk, re.S)
        name = html_to_plain_text(m_name.group(1)) if m_name else ""
        if not name:
            m_dn = re.search(r'data-dm-name="([^"]+)"', blk)
            name = html_mod.unescape(m_dn.group(1)) if m_dn else tok
        m_prev = re.search(r'class="[^"]*dm-conv-preview[^"]*"[^>]*>(.*?)<', blk, re.S)
        prev = html_to_plain_text(m_prev.group(1)) if m_prev else ""
        m_tm = re.search(r'<time[^>]*datetime="([^"]+)"', blk)
        last_at = m_tm.group(1) if m_tm else ""
        unread = 0
        m_u = re.search(r'class="[^"]*dm-unread[^"]*"[^>]*>\s*(\d+)\s*<', blk)
        if m_u:
            unread = int(m_u.group(1))
        convs.append(
            MessageConversation(
                token=tok,
                other=UserBrief(username=name),
                preview=prev,
                last_at=last_at,
                last_ts=parse_iso_timestamp(last_at),
                unread=unread,
                pinned=("dm-conv-pin" in blk),
            )
        )
    return convs


def parse_web_dm_thread_html(token: str, html_text: str, *, base_url: str = "https://sb.sb") -> MessageThread:
    msgs: list[MessageItem] = []
    other_name = ""
    other_uid = 0

    # Active conversation item carries data-dm-name="<username>"
    m_act = re.search(rf'href="/messages/{re.escape(token)}/"[^>]*data-dm-name="([^"]+)"', html_text or "")
    if not m_act:
        m_act = re.search(r'class="[^"]*dm-conv[^"]*is-active[^"]*"[^>]*data-dm-name="([^"]+)"', html_text or "")
    if m_act:
        other_name = html_mod.unescape(m_act.group(1).strip())
    if not other_name:
        m_hdr = re.search(r'class="[^"]*dm-head[^"]*"[^>]*>.*?<a[^>]*href="/u/(\d+)/"[^>]*>(.*?)</a>', html_text or "", re.S)
        if m_hdr:
            other_uid = int(m_hdr.group(1))
            other_name = html_to_plain_text(m_hdr.group(2))

    for m in re.finditer(r'<div[^>]*class="[^"]*\bdm-row\b[^"]*"[^>]*>.*?(?=<div[^>]*class="[^"]*\bdm-row\b|</section>|<form|$)', html_text or "", re.S):
        blk = m.group(0)
        head = blk[:260]
        m_id = re.search(r'data-id="(\d+)"', head)
        mid = int(m_id.group(1)) if m_id else len(msgs) + 1
        from_me = ("dm-out" in head or "is-me" in head or "dm-row-me" in head or "mine" in head)
        if not other_name and not from_me:
            m_qn = re.search(r'data-quote-name="([^"]+)"', head)
            if m_qn and m_qn.group(1).strip() != "我":
                other_name = html_mod.unescape(m_qn.group(1).strip())
        m_q = re.search(r'data-quote="([^"]*)"', head)
        m_body = re.search(r'class="[^"]*dm-bubble[^"]*"[^>]*>(.*?)</div>', blk, re.S)
        if m_body:
            md, _ = html_to_markdown(m_body.group(1), base_url=base_url)
        elif m_q:
            md = html_mod.unescape(m_q.group(1))
        else:
            md = html_to_plain_text(blk)
        m_tm = re.search(r'<time[^>]*datetime="([^"]+)"', blk)
        cat = m_tm.group(1) if m_tm else ""
        is_read = ('data-dm-status="read"' in blk)
        msgs.append(
            MessageItem(
                id=mid,
                from_me=from_me,
                content=md,
                content_md=md,
                created_at=cat,
                created_ts=parse_iso_timestamp(cat),
                read=is_read,
            )
        )
    return MessageThread(
        token=token,
        other=UserBrief(uid=other_uid, username=other_name or token),
        messages=msgs,
        total=len(msgs),
        can_send=("data-chat-form" in (html_text or "")),
    )


def parse_web_points_html(html_text: str) -> PointsPage:
    pts = 0
    grw = 0
    for lbl, val in re.findall(
        r'class="points-counter-label"[^>]*>([^<]+)<.*?class="points-counter-value"[^>]*>([^<]+)<',
        html_text or "",
        re.S,
    ):
        n = _parse_int_abbrev(val)
        if n is None:
            continue
        if "烧饼" in lbl:
            pts = n
        elif "成长" in lbl:
            grw = n

    entries: list[PointEntry] = []
    m_tbl = re.search(r'<table[^>]*class="[^"]*points-ledger[^"]*"[^>]*>(.*?)</table>', html_text or "", re.S)
    tbl = m_tbl.group(1) if m_tbl else ""
    # HTML5 omits </tr> and </td>
    for row in re.split(r"(?=<tr\b)", tbl)[1:]:
        if "<th" in row[:40]:
            continue
        tds = re.split(r"(?=<td\b)", row)[1:]
        if len(tds) < 4:
            continue
        m_tm = re.search(r'<time[^>]*datetime="([^"]+)"', tds[0])
        cat = m_tm.group(1) if m_tm else html_to_plain_text(tds[0])
        m_note = re.search(r'class="points-note"[^>]*>(.*?)</span>', tds[1], re.S)
        note = html_to_plain_text(m_note.group(1)) if m_note else ""
        reason_raw = re.sub(r'<span class="points-note".*?</span>', "", tds[1], flags=re.S)
        reason_lbl = html_to_plain_text(reason_raw)

        def _signed(s: str) -> int:
            m = re.search(r"([+-]?\d+)", html_to_plain_text(s).replace(",", ""))
            return int(m.group(1)) if m else 0

        delta_p = _signed(tds[2])
        delta_g = _signed(tds[3]) if len(tds) > 3 else 0
        bal = _signed(tds[4]) if len(tds) > 4 else 0
        entries.append(
            PointEntry(
                points=delta_p,
                growth=delta_g,
                reason="",
                reason_label=reason_lbl,
                note=note,
                balance_points=bal,
                created_at=cat,
                created_ts=parse_iso_timestamp(cat),
            )
        )
    level_progress_pct: int | None = None
    level_progress_note = ""
    m_lvl = re.search(r'<div[^>]*class="[^"]*points-level-block[^"]*"[^>]*>(.*?)</div>\s*<div[^>]*class="[^"]*points-daily', html_text or "", re.S)
    if not m_lvl:
        m_lvl = re.search(r'<div[^>]*class="[^"]*points-level-block[^"]*"[^>]*>(.*?)(?=<div[^>]*class="[^"]*points-daily|<table|$)', html_text or "", re.S)
    if m_lvl:
        lvl_blk = m_lvl.group(1)
        m_pct = re.search(r'class="points-progress-pct"[^>]*>\s*(\d+)\s*%', lvl_blk)
        if not m_pct:
            m_pct = re.search(r'aria-valuenow="(\d+)"', lvl_blk)
        if m_pct:
            level_progress_pct = int(m_pct.group(1))
        m_note = re.search(r'<p[^>]*class="points-progress-note"[^>]*>(.*?)(?:</p>|</div>|$)', lvl_blk, re.S)
        if m_note:
            level_progress_note = html_to_plain_text(m_note.group(1))

    daily_growth_total = ""
    daily_growth_items: list[dict[str, Any]] = []
    m_daily = re.search(r'<div[^>]*class="[^"]*points-daily[^"]*"[^>]*>(.*?)</ul>', html_text or "", re.S)
    if m_daily:
        d_blk = m_daily.group(1)
        m_tot = re.search(r'class="points-daily-total"[^>]*>(.*?)</span>', d_blk, re.S)
        if m_tot:
            daily_growth_total = html_to_plain_text(m_tot.group(1))
        for li in re.split(r'(?=<li[^>]*class="[^"]*points-daily-item)', d_blk)[1:]:
            m_lbl = re.search(r'class="points-daily-label"[^>]*>(.*?)</span>', li, re.S)
            m_num = re.search(r'class="points-daily-num"[^>]*>(.*?)</span>', li, re.S)
            m_val = re.search(r'aria-valuenow="(\d+)"', li)
            lbl_txt = html_to_plain_text(m_lbl.group(1)) if m_lbl else ""
            num_txt = html_to_plain_text(m_num.group(1)) if m_num else ""
            pct_val = int(m_val.group(1)) if m_val else 0
            if lbl_txt:
                daily_growth_items.append({"label": lbl_txt, "num": num_txt, "pct": pct_val})

    return PointsPage(
        entries=entries,
        points=pts,
        growth=grw,
        total=len(entries),
        level_progress_pct=level_progress_pct,
        level_progress_note=level_progress_note,
        daily_growth_total=daily_growth_total,
        daily_growth_items=daily_growth_items,
    )


# ── Cookie Web Session Client ────────────────────────────────────


class SBWebSession:
    """HTTP client executing authenticated web actions on sb.sb using a browser Cookie."""

    def __init__(self, config: Config, *, timeout: int = 15) -> None:
        self.config = config
        self.timeout = timeout
        self._cookie_jar_str: str = config.effective_cookie()
        self._opener = self._build_opener()
        self._cached_me: MeProfile | None = None

    @property
    def base_url(self) -> str:
        return self.config.effective_base_url()

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = []
        proxy = self.config.effective_proxy()
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return urllib.request.build_opener(*handlers)

    def _current_cookie(self) -> str:
        if not self._cookie_jar_str:
            self._cookie_jar_str = self.config.effective_cookie()
        return self._cookie_jar_str

    def _update_cookies(self, resp_headers: Any) -> None:
        if resp_headers is None:
            return
        set_cookies = resp_headers.get_all("Set-Cookie") if hasattr(resp_headers, "get_all") else []
        if set_cookies:
            self._cookie_jar_str = merge_cookie_header(self._current_cookie(), list(set_cookies))

    def _request(
        self,
        path_or_url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        referer: str = "",
        ajax: bool = False,
        content_type: str = "",
    ) -> tuple[int, str, Any, str]:
        cookie = self._current_cookie()
        if not cookie:
            raise WebAuthExpiredError("未配置烧饼论坛 Cookie，请先运行 `sb config import-curl` 或在 TUI 输入 `/login` 导入。")
        url = abs_url(path_or_url, self.base_url)
        headers = {
            "User-Agent": self.config.effective_user_agent(),
            "Accept": "application/json, text/html, */*" if ajax else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "Cookie": cookie,
            "Referer": referer or f"{self.base_url}/",
        }
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
            headers["Origin"] = self.base_url
        if content_type:
            headers["Content-Type"] = content_type
        elif data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Origin"] = self.base_url

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                self._update_cookies(resp.headers)
                body = _decode_body(resp.read(), resp.headers.get("Content-Encoding"))
                final_url = resp.geturl()
                if _is_cf_challenge(resp.status, resp.headers, body):
                    raise WebSessionError("请求触发了 Cloudflare 验证，请在浏览器刷新 sb.sb 后重新导入最新 cURL。")
                return resp.status, final_url, resp.headers, body
        except urllib.error.HTTPError as exc:
            self._update_cookies(exc.headers)
            body = _decode_body(exc.read(), exc.headers.get("Content-Encoding") if exc.headers else None)
            if _is_cf_challenge(exc.code, exc.headers, body):
                raise WebSessionError("请求触发了 Cloudflare 验证，请在浏览器刷新 sb.sb 后重新导入最新 cURL。") from exc
            return exc.code, url, exc.headers, body
        except urllib.error.URLError as exc:
            raise WebSessionError(f"网络请求失败: {exc.reason}") from exc
        except TimeoutError as exc:
            raise WebSessionError("网络请求超时，请检查网络连接或代理设置。") from exc

    def _submit_form(
        self,
        form: ParsedForm,
        *,
        overrides: dict[str, str],
        page_url: str,
        ajax: bool = True,
    ) -> tuple[int, str, dict[str, Any] | None, str]:
        fields = dict(form.fields)
        fields.update(overrides)
        action = form.action or page_url
        encoded = urllib.parse.urlencode(fields).encode("utf-8")
        status, final_url, _, body = self._request(
            action,
            method="POST",
            data=encoded,
            referer=abs_url(page_url, self.base_url),
            ajax=ajax,
        )
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 登录态已失效，请重新使用 `/login` 或 `sb config import-curl` 导入最新 Cookie。")
        parsed_json: dict[str, Any] | None = None
        if body.strip().startswith("{"):
            try:
                obj = json.loads(body)
                if isinstance(obj, dict):
                    parsed_json = obj
            except json.JSONDecodeError:
                pass
        return status, final_url, parsed_json, body

    def fetch_me(self) -> MeProfile:
        status, final_url, _, body = self._request("/")
        if status != 200 or "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 无效或已过期，请重新导入。")
        me = parse_logged_in_user_html(body, base_url=self.base_url)
        if me is None:
            raise WebAuthExpiredError("Cookie 未登录或已失效（页面仍为访客状态），请重新复制登录后请求的 cURL。")
        self._cached_me = me
        return me

    def _ensure_uid(self) -> int:
        if self._cached_me and self._cached_me.uid:
            return self._cached_me.uid
        return self.fetch_me().uid

    def fetch_locked_topic(
        self, topic_id: int, *, reply: int | None = None, reply_id: int | None = None,
    ) -> TopicDetail:
        path = f"/t/{int(topic_id)}/"
        if reply_id is not None:
            path += f"?reply_id={reply_id}"
        elif reply is not None:
            path += f"?reply={reply}"
        status, final_url, _, body = self._request(path)
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，无法查看该登录可见主题。")
        if status != 200:
            raise WebSessionError(f"获取主题 #{topic_id} 失败（HTTP {status}）。")
        return parse_web_topic_html(body, topic_id, base_url=self.base_url)

    def fetch_list_page(self, path: str, *, source: str = "web") -> TopicListPage:
        status, final_url, _, body = self._request(path)
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，无法访问该页面。")
        if status != 200:
            raise WebSessionError(f"获取页面 {path} 失败（HTTP {status}）。")
        return parse_web_topic_list_html(body, base_url=self.base_url, source=source)

    def search_web(self, query: str) -> TopicListPage:
        _, _, _, home_html = self._request("/")
        forms = extract_forms_from_html(home_html)
        search_form = next((f for f in forms if "/search" in f.action), None)
        if not search_form:
            raise WebSessionError("未在首页找到搜索表单。")
        status, final_url, _, body = self._submit_form(
            search_form,
            overrides={"q": query.strip()},
            page_url="/",
            ajax=False,
        )
        if "请登录后操作" in body or "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，搜索需要登录。")
        if status >= 400:
            raise WebSessionError(f"搜索失败（HTTP {status}）。")
        return parse_web_topic_list_html(body, base_url=self.base_url, source="search", keyword=query.strip())

    def post_reply(self, topic_id: int, body_text: str) -> dict[str, Any]:
        page_path = f"/t/{int(topic_id)}/"
        status, final_url, _, html_text = self._request(page_path)
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，无法发表回复。")
        if status != 200:
            raise WebSessionError(f"无法打开主题 #{topic_id}（HTTP {status}）。")
        forms = extract_forms_from_html(html_text)
        reply_form = next((f for f in forms if "body" in f.textareas), None)
        if not reply_form:
            raise WebSessionError("该主题当前不可回复（可能已关闭、无权限或 Cookie 已失效）。")
        st, _, jdata, raw = self._submit_form(reply_form, overrides={"body": body_text.strip()}, page_url=page_path, ajax=True)
        if jdata is not None:
            if jdata.get("ok"):
                return {"ok": True, "message": str(jdata.get("message") or "回复成功"), "url": str(jdata.get("redirect") or "")}
            raise WebSessionError(str(jdata.get("message") or jdata.get("error_description") or "回复失败"))
        if st < 400:
            return {"ok": True, "message": "回复已提交", "url": page_path}
        raise WebSessionError(f"回复失败（HTTP {st}）")

    def create_topic(self, *, forum: str, title: str, body_text: str) -> dict[str, Any]:
        slug = normalize_forum(forum)
        page_path = f"/t/new/?forum={urllib.parse.quote(slug)}" if slug else "/t/new/"
        status, final_url, _, html_text = self._request(page_path)
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，无法发帖。")
        if status != 200:
            raise WebSessionError(f"打开发帖页失败（HTTP {status}）。")
        forms = extract_forms_from_html(html_text)
        new_form = next((f for f in forms if "title" in f.fields and "body" in f.textareas), None)
        if not new_form:
            raise WebSessionError("未找到发帖表单（请检查账号权限或 Cookie 状态）。")
        overrides: dict[str, str] = {"title": title.strip(), "body": body_text.strip()}
        # Match forum selector option if present
        target_label = forum_short(slug)
        matched_forum = False
        for sel_name, opts in new_form.selects.items():
            if "forum" in sel_name.lower() or "node" in sel_name.lower() or "board" in sel_name.lower():
                for val, lbl in opts:
                    if val.lower() == slug.lower() or lbl == target_label or target_label in lbl:
                        overrides[sel_name] = val
                        matched_forum = True
                        break
        if slug and not matched_forum:
            raise WebSessionError(f"未在发帖表单中匹配到目标版块「{target_label} ({slug})」，已取消发帖以避免发错版块。")
        st, final_url2, jdata, _ = self._submit_form(new_form, overrides=overrides, page_url=page_path, ajax=True)
        if jdata is not None:
            if jdata.get("ok"):
                redir = str(jdata.get("redirect") or "")
                tid, _ = extract_topic_id(redir)
                return {"ok": True, "id": tid, "url": redir, "message": str(jdata.get("message") or "发帖成功")}
            raise WebSessionError(str(jdata.get("message") or jdata.get("error_description") or "发帖失败"))
        tid, _ = extract_topic_id(final_url2)
        if st < 400:
            return {"ok": True, "id": tid, "url": final_url2, "message": "发帖成功"}
        raise WebSessionError(f"发帖失败（HTTP {st}）")

    def _action_page(self, path: str) -> str:
        status, final_url, _, body = self._request(path)
        uid = re.search(r"window\.BBS_UID\s*=\s*(\d+)", body)
        if status == 401 or "/login/" in final_url or (uid and uid[1] == "0"):
            raise WebAuthExpiredError("Cookie 已失效，请使用 /login 重新登录。")
        if status != 200:
            raise WebSessionError(f"无法打开主题（HTTP {status}）。")
        return body

    def fetch_topic_actions(self, topic_id: int) -> _TopicActions:
        return _TopicActions(self._action_page(f"/t/{int(topic_id)}/"))

    def _action_form(
        self, forms: list[ParsedForm], path: str, action: str = "", label: str = "",
    ) -> ParsedForm | None:
        for form in forms:
            if form.method != "POST" or form.action not in (path, self.base_url + path):
                continue
            if not action:
                return form
            # A submit button may carry the action instead of a hidden input.
            choices = [value for name, value, _ in form.buttons if name == "action"]
            if "action" in form.fields:
                choices = [form.fields["action"]]
            if action in choices or (not choices and label and form.raw_text.startswith(label)):
                return form
        return None

    def _submit_action(
        self, form: ParsedForm, page_path: str, fields: dict[str, str], label: str,
    ) -> dict[str, Any]:
        status, _, data, _ = self._submit_form(form, overrides=fields, page_url=page_path, ajax=True)
        if status == 401:
            raise WebAuthExpiredError("Cookie 已失效，请使用 /login 重新登录。")
        if not data or not 200 <= status < 300 or data.get("ok") != 1:
            error = (data or {}).get("message") or (data or {}).get("error_description")
            raise WebSessionError(str(error or f"服务器未确认{label}（HTTP {status}），请刷新查看。"))
        return {**data, "message": str(data.get("message") or f"已{label}")}

    def vote_topic(self, topic_id: int, action: str = "up") -> dict[str, Any]:
        if action not in ("up", "down"):
            raise WebSessionError("投票动作仅支持 up（支持）或 down（反对）。")
        page_path = f"/t/{int(topic_id)}/"
        label = "支持" if action == "up" else "反对"
        vote = 1 if action == "up" else -1
        actions = self.fetch_topic_actions(topic_id)
        if actions.my_vote == vote:
            data = {"ok": True, "message": actions.disabled.get(action) or f"已{label}，无需重复投票"}
        else:
            if actions.my_vote or action in actions.disabled:
                raise WebSessionError(actions.disabled.get(action) or "已投票，不能更改。")
            form = self._action_form(actions.forms, page_path + "like/", action, label)
            if not form:
                raise WebSessionError(f"此帖当前无法{label}，请检查账号权限或帖子状态。")
            data = self._submit_action(form, page_path, {"action": action}, label)
            actions = _TopicActions(data.get("html") or "")
        data["my_vote"] = actions.my_vote or vote
        for key, name in (("up", "like_count"), ("down", "dislike_count")):
            if key in actions.counts:
                data.setdefault(name, actions.counts[key])
        return data

    def bookmark_topic(self, topic_id: int, *, on: bool = True) -> dict[str, Any]:
        page_path = f"/t/{int(topic_id)}/"
        actions = self.fetch_topic_actions(topic_id)
        label = "收藏" if on else "取消收藏"
        if actions.bookmarked is on:
            return {"ok": True, "bookmarked": on, "message": "已收藏" if on else "该主题尚未收藏"}
        form = self._action_form(actions.forms, page_path + "bookmark/")
        if not form or "save" in actions.disabled:
            raise WebSessionError(actions.disabled.get("save") or f"此帖当前无法{label}。")
        data = self._submit_action(form, page_path, {"bookmark": "1" if on else "0"}, label)
        data.setdefault("bookmarked", on)
        return data

    def light_reply(self, reply_id: int, topic_id: int | None = None, action: str = "light") -> dict[str, Any]:
        if topic_id is None:
            raise WebSessionError("Cookie 模式请用 --topic-id 指定主题 ID，或在帖子中输入 /light <#楼层>。")
        page_path = f"/t/{int(topic_id)}/?reply_id={int(reply_id)}"
        forms = extract_forms_from_html(self._action_page(page_path))
        label = "点亮" if action == "light" else "点灭"
        form = self._action_form(forms, f"/reply/{int(reply_id)}/light/", action, label)
        if not form:
            raise WebSessionError(f"回帖 #{reply_id} 当前无法{label}。")
        data = self._submit_action(form, page_path, {"action": action}, label)
        count = re.search(r'class="reply-light-count"[^>]*>\s*([\d,]+)', data.get("html") or "")
        if count:
            data.setdefault("light_count", _parse_int_abbrev(count[1]))
        return data

    def fetch_user_message_token(self, uid: int) -> str:
        status, final_url, _, body = self._request(f"/u/{int(uid)}/")
        if "/login/" in final_url or status != 200:
            return ""
        m = re.search(r'href="/messages/([a-zA-Z0-9_-]{8,})/"', body)
        return m.group(1) if m else ""

    def fetch_notifications(self, *, kinds: list[str] | None = None) -> NotificationPage:
        uid = self._ensure_uid()
        status, final_url, _, body = self._request(f"/u/{uid}/notifications/")
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，无法查看通知。")
        if status != 200:
            raise WebSessionError(f"获取通知失败（HTTP {status}）。")
        page = parse_web_notifications_html(body, base_url=self.base_url)
        if kinds:
            wanted = {k.strip().lower() for k in kinds if k.strip()}
            page.notifications = [n for n in page.notifications if n.kind in wanted]
            page.total = len(page.notifications)
        return page

    def mark_notifications_read(self) -> dict[str, Any]:
        uid = self._ensure_uid()
        page_path = f"/u/{uid}/notifications/"
        _, final_url, _, body = self._request(page_path)
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效。")
        # 1. sb.sb uses <body data-seen="/.../read/" data-seen-csrf="..."> + X-CSRF-Token POST
        m_seen = re.search(r'data-seen="([^"]+)"', body)
        if m_seen:
            seen_url = html_mod.unescape(m_seen.group(1))
            m_csrf = re.search(r'data-seen-csrf="([^"]*)"', body)
            csrf_tok = html_mod.unescape(m_csrf.group(1)) if m_csrf else ""
            headers = {
                "User-Agent": self.config.effective_user_agent(),
                "Accept": "application/json, */*",
                "Cookie": self._current_cookie(),
                "Referer": abs_url(page_path, self.base_url),
                "Origin": self.base_url,
                "X-Requested-With": "XMLHttpRequest",
            }
            if csrf_tok:
                headers["X-CSRF-Token"] = csrf_tok
            req = urllib.request.Request(abs_url(seen_url, self.base_url), data=b"", headers=headers, method="POST")
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    self._update_cookies(resp.headers)
            except urllib.error.HTTPError as exc:
                if exc.code >= 400:
                    raise WebSessionError(f"标记已读失败（HTTP {exc.code}）") from exc
            return {"ok": True, "message": "已将全部通知标记为已读"}

        # 2. Fallback: explicit mark-read form (never match /notifications/clear/)
        forms = extract_forms_from_html(body)
        read_form = next(
            (f for f in forms if "clear" not in f.action.lower() and ("read" in f.action.lower() or "已读" in f.raw_text)),
            None,
        )
        if not read_form:
            return {"ok": True, "message": "全部通知已为已读状态"}
        st, _, jdata, _ = self._submit_form(read_form, overrides={}, page_url=page_path, ajax=True)
        if jdata is not None and not jdata.get("ok"):
            raise WebSessionError(str(jdata.get("message") or "标记已读失败"))
        if st >= 400:
            raise WebSessionError(f"标记已读失败（HTTP {st}）")
        return {"ok": True, "message": str((jdata or {}).get("message") or "已将全部通知标记为已读")}

    def fetch_conversations(self) -> list[MessageConversation]:
        status, final_url, _, body = self._request("/messages/")
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效，无法查看私信。")
        if status != 200:
            raise WebSessionError(f"获取私信列表失败（HTTP {status}）。")
        return parse_web_conversations_html(body, base_url=self.base_url)

    def fetch_message_thread(self, token: str) -> MessageThread:
        status, final_url, _, body = self._request(f"/messages/{urllib.parse.quote(token, safe='')}/")
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效。")
        if status != 200:
            raise WebSessionError(f"打开私信对话失败（HTTP {status}）。")
        return parse_web_dm_thread_html(token, body, base_url=self.base_url)

    def send_message(self, token: str, content: str) -> tuple[MessageItem, str]:
        page_path = f"/messages/{urllib.parse.quote(token, safe='')}/"
        status, final_url, _, body = self._request(page_path)
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效。")
        if status != 200:
            raise WebSessionError(f"打开私信对话失败（HTTP {status}）。")
        forms = extract_forms_from_html(body)
        dm_form = next((f for f in forms if "data-chat-form" in f.attrs or f.textareas), None)
        if not dm_form:
            raise WebSessionError("未找到私信发送表单（可能双方已拉黑或无权限）。")
        ta_name = dm_form.textareas[0] if dm_form.textareas else "content"
        st, _, jdata, _ = self._submit_form(dm_form, overrides={ta_name: content.strip()}, page_url=page_path, ajax=True)
        if jdata is not None and not jdata.get("ok"):
            raise WebSessionError(str(jdata.get("message") or "发送私信失败"))
        if st >= 400:
            raise WebSessionError(f"发送私信失败（HTTP {st}）")
        msg = MessageItem(id=int((jdata or {}).get("id") or 0), from_me=True, content=content.strip(), content_md=content.strip())
        return msg, str((jdata or {}).get("message") or "私信已发送")

    def fetch_my_points(self) -> PointsPage:
        status, final_url, _, body = self._request("/points/")
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效。")
        if status != 200:
            raise WebSessionError(f"获取烧饼明细失败（HTTP {status}）。")
        return parse_web_points_html(body)

    def fetch_checkin_status(self) -> CheckinStatus:
        status, final_url, _, body = self._request("/checkin/")
        if "/login/" in final_url:
            raise WebAuthExpiredError("Cookie 已失效。")
        if status != 200:
            raise WebSessionError(f"获取签到页失败（HTTP {status}）。")
        checked = ("今日已签到" in body or "已签到" in body) and ("data-signin-cap" not in body)
        streak = 0
        m_st = re.search(r"连续签到[^0-9]*(\d+)", body)
        if m_st:
            streak = int(m_st.group(1))
        needs_cap = "data-signin-cap" in body or "cap-widget" in body
        msg = "今日已签到" if checked else ("网页签到包含 Cap.js 人机验证，请在浏览器打开 https://sb.sb/checkin/ 完成签到。" if needs_cap else "今日尚未签到")
        return CheckinStatus(checked_today=checked, streak=streak, message=msg)
