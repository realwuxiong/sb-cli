"""Full-screen interactive TUI for sb.sb (烧饼论坛)."""

from __future__ import annotations

import base64
import codecs
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sb_cli import __version__
from sb_cli.auth import revoke_token
from sb_cli.client import (
    AuthRequiredError,
    LoginStatus,
    PostingNoticeRequiredError,
    SBClient,
    SBError,
    ScopeError,
)
from sb_cli.config import (
    Config,
    extract_headers_from_curl,
    load_config,
    mask_cookie,
    save_config,
    save_list_cache,
)
from sb_cli.images import (
    EncodedImage,
    ImageRenderError,
    SUPPORTED_PROTOCOLS,
    clear_kitty_images,
    detect_image_protocol,
    encode_image_for_protocol,
    encode_image_with_metrics,
    fetch_image,
    has_pillow,
    parse_image_probe_reply,
    protocol_display_name,
    terminal_probe_sequences,
)
from sb_cli.markdown_render import (
    MarkdownPalette,
    RenderedLine,
    render_markdown_lines,
    visible_width,
)
from sb_cli.parsers import (
    FORUM_LABELS,
    MARKET_FORUMS,
    POSTABLE_FORUMS,
    CheckinStatus,
    DISPLAY_TZ,
    FloorBox,
    MessageConversation,
    MessageThread,
    NotificationItem,
    NotificationPage,
    PointsPage,
    PostImage,
    ReplyItem,
    TopicDetail,
    TopicSummary,
    UserProfile,
    UserReplySummary,
    extract_topic_target,
    format_abs_time,
    format_count,
    format_relative_time,
    forum_short,
    kind_label,
    normalize_forum,
    normalize_kind,
    normalize_sort,
    sort_label,
)
from sb_cli.ui import (
    char_width,
    display_width,
    pad_display,
    truncate_display,
)
from sb_cli.updater import (
    UpdateError,
    UpdateInfo,
    check_for_updates,
    perform_update,
)

ESC = "\x1b"
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
REVERSE = "\x1b[7m"


@dataclass(frozen=True)
class ThemePalette:
    name: str
    text: str
    muted: str
    divider: str
    accent: str
    blue: str
    green: str
    yellow: str
    magenta: str
    red: str
    sel_bg: str
    tab_active: str
    popup_bg: str
    popup_sel: str
    sel_uses_reverse: bool = False

    def forum_color(self, slug: str) -> str:
        mapping = {
            "general": self.accent,
            "ai": self.magenta,
            "hosting": self.blue,
            "domains": self.accent,
            "email": self.blue,
            "promotion": self.yellow,
            "discounts": self.green,
            "trade": self.yellow,
            "cosub": self.yellow,
            "share": self.green,
            "tech": self.blue,
            "hardware": self.magenta,
            "games": self.magenta,
            "off-topic": self.muted,
            "jobs": self.green,
            "invest": self.yellow,
            "announcement": self.red,
        }
        return mapping.get(slug.lower(), self.accent)


LIGHT_THEME = ThemePalette(
    name="light",
    text="",
    muted="\x1b[38;5;241m",
    divider="\x1b[38;5;249m",
    accent="\x1b[38;5;24m",
    blue="\x1b[38;5;25m",
    green="\x1b[38;5;28m",
    yellow="\x1b[38;5;130m",
    magenta="\x1b[38;5;90m",
    red="\x1b[38;5;160m",
    sel_bg="\x1b[48;5;254m",
    tab_active="\x1b[48;5;25m\x1b[97m\x1b[1m",
    popup_bg="\x1b[48;5;255m",
    popup_sel="\x1b[48;5;25m\x1b[97m",
)

DARK_THEME = ThemePalette(
    name="dark",
    text="",
    muted="\x1b[38;5;245m",
    divider="\x1b[38;5;239m",
    accent="\x1b[38;5;81m",
    blue="\x1b[38;5;75m",
    green="\x1b[38;5;114m",
    yellow="\x1b[38;5;221m",
    magenta="\x1b[38;5;176m",
    red="\x1b[38;5;203m",
    sel_bg="\x1b[48;5;237m",
    tab_active="\x1b[48;5;31m\x1b[97m\x1b[1m",
    popup_bg="\x1b[48;5;235m",
    popup_sel="\x1b[48;5;24m\x1b[97m",
)

ADAPTIVE_THEME = ThemePalette(
    name="adaptive",
    text="",
    muted="\x1b[2m",
    divider="\x1b[2m",
    accent="\x1b[36m",
    blue="\x1b[34m",
    green="\x1b[32m",
    yellow="\x1b[33m",
    magenta="\x1b[35m",
    red="\x1b[31m",
    sel_bg=REVERSE,
    tab_active=f"{REVERSE}{BOLD}",
    popup_bg="",
    popup_sel=f"{REVERSE}{BOLD}",
    sel_uses_reverse=True,
)


def parse_osc11_theme(response: str) -> str | None:
    m = re.search(r"rgb:([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})", response)
    if not m:
        return None
    vals = [int(c, 16) / float((1 << (4 * len(c))) - 1) for c in m.groups()]
    lum = 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
    return "light" if lum >= 0.5 else "dark"


def detect_env_theme(env: dict[str, str] | None = None) -> str | None:
    environ = env if env is not None else os.environ
    colorfgbg = environ.get("COLORFGBG", "").strip()
    if not colorfgbg or ";" not in colorfgbg:
        return None
    try:
        bg_idx = int(colorfgbg.split(";")[-1])
    except ValueError:
        return None
    if bg_idx in (7, 15) or (9 <= bg_idx <= 14):
        return "light"
    if 0 <= bg_idx <= 8:
        return "dark"
    return None


@dataclass(frozen=True)
class TabItem:
    key: str       # e.g. "" | "kind:hot" | "forum:ai" | "kind:featured" | "kind:redpacket"
    label: str


TUI_TABS: tuple[TabItem, ...] = (
    TabItem("", "全部"),
    TabItem("kind:hot", "热议"),
    TabItem("forum:general", "综合"),
    TabItem("forum:ai", "AI"),
    TabItem("forum:hosting", "主机"),
    TabItem("forum:domains", "域名"),
    TabItem("forum:discounts", "优惠"),
    TabItem("forum:trade", "交易"),
    TabItem("forum:cosub", "拼车"),
    TabItem("forum:share", "分享"),
    TabItem("forum:tech", "技术"),
    TabItem("forum:hardware", "硬件"),
    TabItem("forum:games", "游戏"),
    TabItem("forum:invest", "投资"),
    TabItem("forum:off-topic", "水区"),
    TabItem("forum:announcement", "公告"),
    TabItem("kind:featured", "精华"),
    TabItem("kind:redpacket", "红包"),
)


@dataclass(frozen=True)
class SlashCommand:
    cmd: str
    usage: str
    desc: str


SLASH_COMMANDS: tuple[SlashCommand, ...] = (
    SlashCommand("/open", "/open <ID或编号>[#楼层]", "打开指定主题（支持 #楼层 定位）"),
    SlashCommand("/new", "/new [版块]", "发新主题（支持外部编辑器 $EDITOR）"),
    SlashCommand("/reply", "/reply [#楼层] <内容>", "发表回复（帖子页也可直接输入回车）"),
    SlashCommand("/edit", "/edit [#楼层]", "编辑自己的主题或指定楼层回复"),
    SlashCommand("/vote", "/vote [up|down]", "支持/反对当前主题"),
    SlashCommand("/light", "/light <#楼层> [unlight]", "点亮或点灭指定楼层回复"),
    SlashCommand("/bookmark", "/bookmark [off]", "收藏/取消收藏当前主题"),
    SlashCommand("/floor", "/floor <#楼层>", "展开指定楼层的全部楼中楼"),
    SlashCommand("/layout", "/layout [tree|flat]", "切换楼中楼 / 简洁版布局"),
    SlashCommand("/order", "/order [asc|desc]", "切换回复正序 / 倒序"),
    SlashCommand("/op", "/op [on|off]", "只看楼主开关"),
    SlashCommand("/forum", "/forum <版块|all>", "切换版块（如 /forum ai、/forum 水区）"),
    SlashCommand("/kind", "/kind <hot|featured|redpacket|...>", "切换专题流（热议/精华/红包/悬赏等）"),
    SlashCommand("/sort", "/sort [comment|post]", "切换排序（最新回复 / 最新发布）"),
    SlashCommand("/search", "/search [关键词]", "全站搜索（未登录时筛选当前页）"),
    SlashCommand("/user", "/user <UID>", "查看用户主页、主题与回帖"),
    SlashCommand("/notify", "/notify [read|bell]", "打开通知中心（查看未读 / 全部已读 / 响铃）"),
    SlashCommand("/dm", "/dm [token|UID]", "打开私信列表或指定对话"),
    SlashCommand("/points", "/points", "查看我的烧饼明细与钱包余额"),
    SlashCommand("/bookmarks", "/bookmarks", "查看我收藏的主题"),
    SlashCommand("/following", "/following", "查看我关注的人的主题"),
    SlashCommand("/checkin", "/checkin", "每日签到（查看说明或官方端签到）"),
    SlashCommand("/image", "/image [编号|协议]", "原生协议高清预览图片或切换协议"),
    SlashCommand("/page", "/page <页码|last>", "跳转到指定页（首页列表 / 帖子回复翻页，同 /p）"),
    SlashCommand("/next", "/next", "下一页（同 /n）"),
    SlashCommand("/prev", "/prev", "上一页（同 /pr）"),
    SlashCommand("/last", "/last", "跳到最后一页（首页列表 / 帖子回复）"),
    SlashCommand("/refresh", "/refresh", "刷新当前页面"),
    SlashCommand("/login", "/login [Cookie或cURL]", "粘贴浏览器 Copy as cURL 或 Cookie 立即登录"),
    SlashCommand("/logout", "/logout", "登出并清除本地 Cookie 与令牌"),
    SlashCommand("/status", "/status", "查看个人账号详情、升级进度、钱包与今日成长值"),
    SlashCommand("/theme", "/theme [light|dark|auto]", "切换白底 / 黑底 / 自动主题"),
    SlashCommand("/version", "/version", "查看当前 sb-cli 版本（同 /v）"),
    SlashCommand("/update", "/update [now]", "检查版本更新（now 立即更新）"),
    SlashCommand("/back", "/back", "返回上一级页面"),
    SlashCommand("/home", "/home", "返回首页全部列表"),
    SlashCommand("/help", "/help", "显示快捷键与斜杠命令帮助"),
    SlashCommand("/exit", "/exit", "退出 sb-cli"),
)


def _encode_offset_cursor(offset: int) -> str:
    if offset <= 0:
        return ""
    return base64.urlsafe_b64encode(f"o{offset}".encode("ascii")).decode("ascii").rstrip("=")


def _is_offset_cursor(cursor: str) -> bool:
    if not cursor:
        return False
    try:
        pad = cursor + "=" * (-len(cursor) % 4)
        dec = base64.urlsafe_b64decode(pad).decode("ascii")
        return len(dec) >= 2 and dec[0] == "o" and dec[1:].isdigit()
    except Exception:
        return False


def filter_slash_commands(prefix: str) -> list[SlashCommand]:
    q = (prefix or "").strip().lower()
    if not q.startswith("/"):
        return []
    head = q.split()[0]
    exact = [c for c in SLASH_COMMANDS if c.cmd == head]
    starts = [c for c in SLASH_COMMANDS if c.cmd.startswith(head) and c not in exact]
    contains = [c for c in SLASH_COMMANDS if head[1:] and head[1:] in (c.cmd + " " + c.desc).lower() and c not in exact and c not in starts]
    return exact + starts + contains


class _TerminalInput:
    """Buffered raw-mode terminal input parser (UTF-8, CSI/SS3, SGR mouse, OSC, bracketed paste)."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._buf = bytearray()
        self._in_paste = False
        self._paste_buf = bytearray()
        self._in_osc = False
        self._osc_buf = bytearray()
        self._osc_started_at = 0.0

    def feed_bytes(self, data: bytes) -> list[tuple[str, Any]]:
        if data:
            self._buf.extend(data)
        return self._drain()

    def read_events(self, timeout: float = 0.1) -> list[tuple[str, Any]]:
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if ready:
            try:
                chunk = os.read(self.fd, 4096)
                if chunk:
                    self._buf.extend(chunk)
            except OSError:
                pass
        return self._drain()

    def _drain(self) -> list[tuple[str, Any]]:
        events: list[tuple[str, Any]] = []
        while self._buf:
            if self._in_osc:
                term_idx = -1
                term_len = 0
                for i in range(len(self._buf)):
                    if self._buf[i] == 0x07:
                        term_idx = i
                        term_len = 1
                        break
                    if self._buf[i] == 0x1B and i + 1 < len(self._buf) and self._buf[i + 1] == ord("\\"):
                        term_idx = i
                        term_len = 2
                        break
                if term_idx != -1:
                    self._osc_buf.extend(self._buf[:term_idx])
                    del self._buf[: term_idx + term_len]
                    body = self._osc_buf.decode("ascii", errors="ignore")
                    self._osc_buf.clear()
                    self._in_osc = False
                    events.append(("osc", body))
                    continue
                if self._buf.endswith(b"\x1b"):
                    if len(self._buf) > 1:
                        self._osc_buf.extend(self._buf[:-1])
                        del self._buf[:-1]
                else:
                    self._osc_buf.extend(self._buf)
                    self._buf.clear()
                if len(self._osc_buf) > 512 or (time.monotonic() - self._osc_started_at) > 1.0:
                    self._osc_buf.clear()
                    self._in_osc = False
                break

            if self._in_paste:
                end_idx = self._buf.find(b"\x1b[201~")
                if end_idx != -1:
                    self._paste_buf.extend(self._buf[:end_idx])
                    del self._buf[: end_idx + 6]
                    # UTF-8 characters can span terminal reads.
                    pasted = self._paste_buf.decode("utf-8", errors="replace")
                    self._paste_buf.clear()
                    self._in_paste = False
                    events.append(("paste", pasted))
                    continue
                if len(self._buf) > 6:
                    self._paste_buf.extend(self._buf[:-6])
                    del self._buf[:-6]
                break

            b0 = self._buf[0]
            if b0 == 0x1B:
                if len(self._buf) == 1:
                    if self.fd >= 0:
                        r, _, _ = select.select([self.fd], [], [], 0.02)
                        if r:
                            try:
                                more = os.read(self.fd, 4096)
                                if more:
                                    self._buf.extend(more)
                                    continue
                            except OSError:
                                pass
                    del self._buf[0]
                    events.append(("key", "ESC"))
                    continue

                if self._buf.startswith(b"\x1b[200~"):
                    del self._buf[:6]
                    self._in_paste = True
                    self._paste_buf.clear()
                    continue

                if len(self._buf) >= 2 and self._buf[1] in (ord("]"), ord("P"), ord("_"), ord("^"), ord("X")):
                    del self._buf[:2]
                    self._in_osc = True
                    self._osc_buf.clear()
                    self._osc_started_at = time.monotonic()
                    continue

                if len(self._buf) >= 2 and self._buf[1] in (ord("["), ord("O")):
                    seq = self._consume_escape_seq()
                    if seq is None:
                        break
                    evt = self._map_escape_seq(seq)
                    if evt is not None:
                        events.append(evt)
                    continue

                del self._buf[:2]
                continue

            if b0 == 0x03:
                del self._buf[0]
                events.append(("key", "CTRL_C"))
            elif b0 == 0x04:
                del self._buf[0]
                events.append(("key", "CTRL_D"))
            elif b0 == 0x15:
                del self._buf[0]
                events.append(("key", "CTRL_U"))
            elif b0 == 0x12:
                del self._buf[0]
                events.append(("key", "CTRL_R"))
            elif b0 == 0x01:
                del self._buf[0]
                events.append(("key", "HOME"))
            elif b0 == 0x05:
                del self._buf[0]
                events.append(("key", "END"))
            elif b0 in (0x0D, 0x0A):
                del self._buf[0]
                events.append(("key", "ENTER"))
            elif b0 == 0x09:
                del self._buf[0]
                events.append(("key", "TAB"))
            elif b0 in (0x7F, 0x08):
                del self._buf[0]
                events.append(("key", "BACKSPACE"))
            elif b0 < 0x20:
                del self._buf[0]
            else:
                char_len = self._utf8_len(b0)
                if len(self._buf) < char_len:
                    break
                raw = bytes(self._buf[:char_len])
                del self._buf[:char_len]
                ch = raw.decode("utf-8", errors="replace")
                if ch:
                    events.append(("char", ch))
        return events

    @staticmethod
    def _utf8_len(first_byte: int) -> int:
        if first_byte < 0x80:
            return 1
        if (first_byte & 0xE0) == 0xC0:
            return 2
        if (first_byte & 0xF0) == 0xE0:
            return 3
        if (first_byte & 0xF8) == 0xF0:
            return 4
        return 1

    def _consume_escape_seq(self) -> bytes | None:
        if len(self._buf) < 3:
            return None
        if self._buf[1] == ord("O"):
            seq = bytes(self._buf[:3])
            del self._buf[:3]
            return seq
        for i in range(2, min(len(self._buf), 48)):
            if 0x40 <= self._buf[i] <= 0x7E:
                seq = bytes(self._buf[: i + 1])
                del self._buf[: i + 1]
                return seq
        if len(self._buf) >= 48:
            seq = bytes(self._buf[:48])
            del self._buf[:48]
            return seq
        return None

    @staticmethod
    def _map_escape_seq(seq: bytes) -> tuple[str, Any] | None:
        if seq.startswith(b"\x1b[?") and seq.endswith(b"c"):
            return ("da1", seq.decode("ascii", errors="ignore"))

        if seq.startswith(b"\x1b[<"):
            try:
                is_press = seq.endswith(b"M")
                inner = seq[3:-1].decode("ascii")
                parts = inner.split(";")
                btn = int(parts[0])
                col = int(parts[1]) if len(parts) > 1 else 1
                row = int(parts[2]) if len(parts) > 2 else 1
                # Wheel events (bit 64 set): low 2 bits encode up(0)/down(1)/left(2)/right(3)
                if btn & 64:
                    wheel_dir = btn & 3
                    if wheel_dir == 0:
                        return ("key", "WHEEL_UP")
                    if wheel_dir == 1:
                        return ("key", "WHEEL_DOWN")
                    if wheel_dir == 2:
                        return ("key", "WHEEL_LEFT")
                    if wheel_dir == 3:
                        return ("key", "WHEEL_RIGHT")
                if is_press and (btn & 0x63) == 0:
                    return ("mouse_click", (col, row))
                if is_press and (btn & 0x63) == 2:
                    return ("mouse_right_click", (col, row))
            except Exception:
                return None
            return None

        mapping = {
            b"\x1b[A": "UP",
            b"\x1bOA": "UP",
            b"\x1b[B": "DOWN",
            b"\x1bOB": "DOWN",
            b"\x1b[C": "RIGHT",
            b"\x1bOC": "RIGHT",
            b"\x1b[D": "LEFT",
            b"\x1bOD": "LEFT",
            b"\x1b[H": "HOME",
            b"\x1bOH": "HOME",
            b"\x1b[1~": "HOME",
            b"\x1b[F": "END",
            b"\x1bOF": "END",
            b"\x1b[4~": "END",
            b"\x1b[3~": "DELETE",
            b"\x1b[5~": "PGUP",
            b"\x1b[6~": "PGDN",
        }
        name = mapping.get(seq)
        return ("key", name) if name else None


@dataclass
class _ClickRegion:
    row: int
    col_start: int
    col_end: int
    action: str
    payload: Any = None


class SBApp:
    """Full-screen interactive TUI application for sb.sb."""

    def __init__(self, *, cfg: Config | None = None, initial_forum: str = "", initial_topic: int | None = None) -> None:
        self.cfg = cfg or load_config()
        self.client = SBClient(self.cfg)
        self.theme: ThemePalette = ADAPTIVE_THEME
        self._detected_bg: str | None = detect_env_theme()
        self._apply_theme(self.cfg.effective_theme())

        # Navigation & view state
        self.view: str = "list"  # "list" | "post" | "user" | "notify" | "dm" | "points" | "floor" | "help"
        self.view_stack: list[str] = []
        self.running: bool = True
        self.status_msg: str = "欢迎使用烧饼论坛 sb-cli（输入 / 查看全部命令）"
        self.status_level: str = "info"  # "info" | "ok" | "warn" | "err"

        # Account & background polling state
        self.login_status = LoginStatus(logged_in=False, state="unconfigured", message="访客")
        self.unread_notifications: int = 0
        self.unread_messages: int | None = None
        self.update_info: UpdateInfo | None = None
        self._bg_lock = threading.Lock()
        self._needs_redraw = threading.Event()
        self._stop_event = threading.Event()

        # Topic list state
        self.tab_idx: int = 0
        self.forum_filter: str = normalize_forum(initial_forum) if initial_forum else ""
        self.kind_filter: str = ""
        self.special_mode: str = ""  # "" | "following" | "bookmarked" | "search"
        self.search_keyword: str = ""
        self.sort_by: str = self.cfg.effective_sort_by()
        self.topics: list[TopicSummary] = []
        self.list_sel: int = 0
        self.list_scroll: int = 0
        self.list_cursor_stack: list[str] = [""]  # cursor for each page (index 0 = page 1)
        self.list_page_idx: int = 0
        self.list_next_cursor: str = ""
        self.list_total: int = 0
        self.list_page_size: int = 30
        self.list_source: str = "api"

        # Align initial tab index if initial_forum provided
        if self.forum_filter:
            for i, t in enumerate(TUI_TABS):
                if t.key == f"forum:{self.forum_filter}":
                    self.tab_idx = i
                    break

        # Topic detail state
        self.current_topic: TopicDetail | None = None
        self.post_scroll: int = 0
        self.post_layout: str = self.cfg.effective_layout()
        self.post_order: str = ""  # "" | "asc" | "desc"
        self.post_only_op: bool = False
        self.post_cursor_stack: list[str] = [""]
        self.post_page_idx: int = 0
        self.post_tab_floor_idx: int = -1
        self._post_lines_cache: list[RenderedLine] = []
        self._pending_post_scroll_bottom: bool = False
        self._pending_post_scroll_floor: int | None = None
        self.post_focus_reply_no: int | None = None

        # Floor box overlay state
        self.current_floor_no: int = 0
        self.current_floor_box: FloorBox | None = None
        self.floor_scroll: int = 0

        # User profile state
        self.current_user: UserProfile | None = None
        self.user_tab: str = "topics"  # "topics" | "replies"
        self.user_topics: list[TopicSummary] = []
        self.user_topics_cursor_stack: list[str] = [""]
        self.user_topics_page_idx: int = 0
        self.user_topics_next_cursor: str = ""
        self.user_replies: list[UserReplySummary] = []
        self.user_replies_cursor_stack: list[str] = [""]
        self.user_replies_page_idx: int = 0
        self.user_replies_next_cursor: str = ""
        self.user_scroll: int = 0

        # Notifications & DM state
        self.notify_tab: str = "all"  # "all" | "reply" | "mention" | "like" | "light" | "points" | "system" | "dm"
        self.notify_page: NotificationPage | None = None
        self.notify_sel: int = 0
        self.notify_scroll: int = 0
        self.conversations: list[MessageConversation] = []
        self.current_dm: MessageThread | None = None
        self.dm_scroll: int = 0

        # Points view state
        self.points_page: PointsPage | None = None
        self.points_scroll: int = 0

        # Account status dashboard state
        self.status_scroll: int = 0
        self.status_profile: UserProfile | None = None
        self.status_checkin: CheckinStatus | None = None
        self.status_points: PointsPage | None = None

        # Help scroll
        self.help_scroll: int = 0

        # Bottom input bar + slash popup
        self.input_buf: str = ""
        self.input_cursor: int = 0
        self.popup_sel: int = 0
        self.awaiting_login_paste: bool = False

        # Terminal & click state
        self._click_regions: list[_ClickRegion] = []
        self._last_click_topic: tuple[int, float] = (-1, 0.0)
        self._last_click_notify: tuple[int, float] = (-1, 0.0)
        self._post_line_actions: list[tuple[str, Any] | None] = []
        self._post_inline_slots: list[tuple[int, int, EncodedImage]] = []  # (line_idx, col, encoded)
        self._frame_graphics: list[tuple[int, int, str]] = []  # (screen_row, screen_col, payload)
        self._had_graphics_last_frame: bool = False
        self._clear_graphics_next_frame: bool = False
        self._probed_image_protocol: str | None = None
        self._inline_images: dict[tuple[str, str, int, int], EncodedImage] = {}
        self._inline_image_loading: set[tuple[str, str, int, int]] = set()
        self._inline_image_errors: dict[tuple[str, str], str] = {}
        self._inline_img_sem = threading.Semaphore(3)
        self._viewer_images: list[PostImage] = []
        self._viewer_idx: int = 0
        self._viewer_encoded: EncodedImage | None = None
        self._viewer_error: str = ""
        self._viewer_loading: bool = False
        self._orig_termios: Any = None
        self._initial_topic = initial_topic

    def _apply_theme(self, mode: str) -> None:
        m = (mode or "auto").lower()
        if m == "light":
            self.theme = LIGHT_THEME
        elif m == "dark":
            self.theme = DARK_THEME
        else:
            if self._detected_bg == "light":
                self.theme = LIGHT_THEME
            elif self._detected_bg == "dark":
                self.theme = DARK_THEME
            else:
                self.theme = ADAPTIVE_THEME

    def _md_palette(self) -> MarkdownPalette:
        t = self.theme
        return MarkdownPalette(
            enabled=True,
            text=t.text,
            muted=t.muted,
            divider=t.divider,
            heading1=f"{BOLD}{t.accent}",
            heading2=f"{BOLD}{t.accent}",
            heading3=f"{BOLD}{t.blue}",
            heading4=f"{BOLD}{t.magenta}",
            link=t.blue,
            code_inline=t.yellow,
            code_block=t.accent,
            code_border=t.divider,
            quote_bar=t.accent,
            quote_text=t.muted,
            list_bullet=t.accent,
            table_border=t.divider,
            table_header=f"{BOLD}{t.accent}",
            mention=t.green,
            sticker=t.yellow,
            image_badge=f"{BOLD}{t.magenta}",
            image_hint=t.accent,
        )

    def set_status(self, msg: str, level: str = "info") -> None:
        self.status_msg = msg
        self.status_level = level

    def _push_view(self, new_view: str) -> None:
        if self.view != new_view:
            self.view_stack.append(self.view)
            self.view = new_view
            self._clear_graphics_next_frame = True

    def _go_back(self) -> None:
        if self.view != "list":
            if self.view_stack:
                self.view = self.view_stack.pop()
            else:
                self.view = "list"
            self._clear_graphics_next_frame = True
            return
        if self.special_mode:
            self.special_mode = ""
            self.search_keyword = ""
            self.view_stack.clear()
            self._clear_graphics_next_frame = True
            self.load_topic_list(reset_pages=True)

    def _effective_image_protocol(self) -> str:
        return detect_image_protocol(
            self.cfg.effective_image_protocol(),
            probed=self._probed_image_protocol,
        )

    def _inline_image_box(self, cols: int | None = None, rows: int | None = None) -> tuple[int, int]:
        tc, tr = shutil.get_terminal_size((100, 30))
        w = max(60, cols if cols is not None else tc)
        h = max(16, rows if rows is not None else tr)
        max_cols = max(24, min(68, w - 8))
        max_rows = max(4, min(14, h - 10))
        return max_cols, max_rows

    def _prefetch_post_inline_images(self, detail: TopicDetail | None = None) -> None:
        target = detail or self.current_topic
        if not target or not target.images:
            return
        proto = self._effective_image_protocol()
        if proto == "none":
            return
        max_cols, max_rows = self._inline_image_box()
        for img in target.images[:12]:
            key = (img.url, proto, max_cols, max_rows)
            err_key = (img.url, proto)
            with self._bg_lock:
                if key in self._inline_images or key in self._inline_image_loading or err_key in self._inline_image_errors:
                    continue
                self._inline_image_loading.add(key)

            def _worker(
                im: PostImage = img,
                k: tuple[str, str, int, int] = key,
                ek: tuple[str, str] = err_key,
                pr: str = proto,
                mc: int = max_cols,
                mr: int = max_rows,
            ) -> None:
                with self._inline_img_sem:
                    try:
                        fetched = fetch_image(im.url, self.cfg, timeout=15)
                        enc = encode_image_with_metrics(
                            fetched,
                            pr,
                            max_cols=mc,
                            max_rows=mr,
                            filename=im.label(),
                        )
                        with self._bg_lock:
                            self._inline_images[k] = enc
                            self._inline_image_errors.pop(ek, None)
                        self._needs_redraw.set()
                    except ImageRenderError as exc:
                        with self._bg_lock:
                            self._inline_image_errors[ek] = str(exc)
                        self._needs_redraw.set()
                    finally:
                        with self._bg_lock:
                            self._inline_image_loading.discard(k)

            threading.Thread(target=_worker, daemon=True).start()

    # ── Data Loaders ─────────────────────────────────────────────

    def refresh_login_status(self, *, quiet: bool = False) -> None:
        st = self.client.check_login_status()
        with self._bg_lock:
            self.login_status = st
            if st.logged_in and st.me:
                self.unread_notifications = st.me.unread_notifications
                self.unread_messages = st.me.unread_messages
        if not quiet:
            if st.logged_in and st.me:
                pts = f"{st.me.points}饼" if st.me.points is not None else ""
                self.set_status(f"已登录: {st.me.username} (UID {st.me.uid}) {pts}", "ok")
            else:
                self.set_status(st.message or "访客模式", "warn")

    def _list_total_pages(self) -> int:
        if self.list_source == "api" and self.list_total > 0:
            pages = max(1, (self.list_total + self.list_page_size - 1) // self.list_page_size)
            return max(pages, self.list_page_idx + 1)
        if not self.list_next_cursor and self.topics:
            return self.list_page_idx + 1
        return 0

    def _list_page_label(self) -> str:
        tp = self._list_total_pages()
        return f"{self.list_page_idx + 1}/{tp}" if tp > 0 else f"{self.list_page_idx + 1}"

    def _supports_direct_list_offset(self) -> bool:
        if self.list_source != "api" or self.special_mode:
            return False
        cur = self.list_cursor_stack[self.list_page_idx] if 0 <= self.list_page_idx < len(self.list_cursor_stack) else ""
        return _is_offset_cursor(self.list_next_cursor) or _is_offset_cursor(cur)

    def _jump_list_to_page_offset(self, target_page: int) -> None:
        target_idx = max(0, target_page - 1)
        if target_idx >= len(self.list_cursor_stack):
            self.list_cursor_stack = [_encode_offset_cursor(i * self.list_page_size) for i in range(target_idx + 1)]
        else:
            self.list_cursor_stack[target_idx] = _encode_offset_cursor(target_idx * self.list_page_size)
        self.list_page_idx = target_idx
        self.load_topic_list(reset_pages=False)

    def load_topic_list(self, *, reset_pages: bool = True, refresh: bool = False) -> None:
        if reset_pages:
            self.list_cursor_stack = [""]
            self.list_page_idx = 0
            self.list_total = 0
        cur = self.list_cursor_stack[self.list_page_idx]
        if refresh and self._orig_termios is not None:
            if self.special_mode == "following":
                ref_lbl = "关注动态"
            elif self.special_mode == "bookmarked":
                ref_lbl = "我的收藏"
            elif self.special_mode == "search" and self.search_keyword:
                ref_lbl = f"搜索「{self.search_keyword}」"
            else:
                ref_lbl = kind_label(self.kind_filter) if self.kind_filter else (forum_short(self.forum_filter) if self.forum_filter else "全部")
            self.set_status(f"正在刷新 {ref_lbl}...", "info")
            self.render()
        now_ts = datetime.now(DISPLAY_TZ).strftime("%H:%M:%S")
        try:
            if self.special_mode == "search" and self.search_keyword:
                try:
                    page, _, _ = self.client.search(self.search_keyword, forum=self.forum_filter, cursor=cur)
                    if page:
                        self.topics = page.topics
                        self.list_next_cursor = page.next_cursor
                        self.list_total = 0
                        self.list_source = "search"
                        prefix = "已刷新 " if refresh else ""
                        tail = f" {now_ts}" if refresh else ""
                        self.set_status(f"{prefix}搜索「{self.search_keyword}」：本页 {len(self.topics)} 条{tail}", "ok")
                    else:
                        self.topics = []
                        self.list_next_cursor = ""
                except AuthRequiredError:
                    # Fallback to local filtering of public topics
                    page = self.client.fetch_topics(forum=self.forum_filter, sort=self.sort_by, cursor=cur)
                    kw = self.search_keyword.lower()
                    self.topics = [t for t in page.topics if kw in t.title.lower() or kw in t.author.username.lower()]
                    self.list_next_cursor = page.next_cursor
                    self.list_total = 0
                    self.list_source = "local-filter"
                    self.set_status(f"未登录，已筛选本页包含「{self.search_keyword}」的 {len(self.topics)} 条（登录可全站搜索）", "warn")
            elif self.special_mode == "following":
                page = self.client.fetch_topics(following=True, cursor=cur)
                self.topics = page.topics
                self.list_next_cursor = page.next_cursor
                self.list_total = 0
                self.list_source = "following"
                verb = "已刷新" if refresh else "已加载"
                tail = f" {now_ts}" if refresh else ""
                self.set_status(f"{verb}关注动态（第 {self.list_page_idx + 1} 页，{len(self.topics)} 条）{tail}", "ok")
            elif self.special_mode == "bookmarked":
                page = self.client.fetch_topics(bookmarked=True, cursor=cur)
                self.topics = page.topics
                self.list_next_cursor = page.next_cursor
                self.list_total = 0
                self.list_source = "bookmarked"
                verb = "已刷新" if refresh else "已加载"
                tail = f" {now_ts}" if refresh else ""
                self.set_status(f"{verb}我的收藏（第 {self.list_page_idx + 1} 页，{len(self.topics)} 条）{tail}", "ok")
            else:
                page = self.client.fetch_topics(
                    forum=self.forum_filter,
                    sort=self.sort_by,
                    kind=self.kind_filter,
                    cursor=cur,
                    limit=self.list_page_size,
                )
                self.topics = page.topics
                self.list_next_cursor = page.next_cursor
                self.list_total = max(0, int(page.total or 0))
                self.list_source = "api"
                label = kind_label(self.kind_filter) if self.kind_filter else (forum_short(self.forum_filter) if self.forum_filter else "全部")
                pg_lbl = self._list_page_label()
                if refresh:
                    self.set_status(f"已刷新 {label} · {sort_label(self.sort_by)} · 第 {pg_lbl} 页（{len(self.topics)} 帖） {now_ts}", "ok")
                else:
                    self.set_status(f"{label} · {sort_label(self.sort_by)} · 第 {pg_lbl} 页（{len(self.topics)} 帖）", "info")
        except SBError as exc:
            # Fallback to RSS when public API fails on home/forum
            if not self.special_mode and not self.kind_filter and not cur:
                try:
                    self.topics = self.client.fetch_rss(forum=self.forum_filter)
                    self.list_next_cursor = ""
                    self.list_total = 0
                    self.list_source = "rss"
                    self.set_status(f"API 暂不可用，已回退 RSS（{len(self.topics)} 帖）", "warn")
                except SBError:
                    self.set_status(f"加载列表失败: {exc}", "err")
                    return
            else:
                self.set_status(f"加载失败: {exc}", "err")
                return

        self.list_sel = 0
        self.list_scroll = 0
        try:
            save_list_cache([t.to_dict() for t in self.topics])
        except OSError:
            pass

    def open_topic(
        self,
        topic_id: int,
        *,
        reply_no: int | None = None,
        reply_id: int | None = None,
        reset_pages: bool = True,
        scroll_to_bottom: bool = False,
        refresh_actions: bool = False,
    ) -> None:
        if reset_pages:
            self.post_cursor_stack = [""]
            self.post_page_idx = 0
        cur = "" if (reply_no is not None or reply_id is not None) else self.post_cursor_stack[self.post_page_idx]
        try:
            detail = self.client.fetch_topic(
                topic_id,
                layout=self.post_layout,
                order=self.post_order,
                reply=reply_no,
                reply_id=reply_id,
                cursor=cur,
            )
            # When jumping to bottom after posting a reply without an explicit reply_no/reply_id,
            # walk forward to the last page so the newly posted reply is visible.
            if scroll_to_bottom and reply_no is None and reply_id is None and not detail.reply_order_desc:
                hops = 0
                while detail.next_cursor and hops < 12:
                    next_cur = detail.next_cursor
                    if self.post_page_idx + 1 >= len(self.post_cursor_stack):
                        self.post_cursor_stack.append(next_cur)
                    self.post_page_idx += 1
                    detail = self.client.fetch_topic(
                        topic_id,
                        layout=self.post_layout,
                        order=self.post_order,
                        cursor=next_cur,
                    )
                    hops += 1
        except SBError as exc:
            self.set_status(f"打开主题 #{topic_id} 失败: {exc}", "err")
            return
        previous = None if reset_pages or refresh_actions else self.current_topic
        self.client.sync_topic_actions(detail, previous)
        self.current_topic = detail
        self.post_scroll = 0
        self._pending_post_scroll_bottom = scroll_to_bottom
        reply = detail.find_reply(reply_no=reply_no, reply_id=reply_id)
        if reply is None and detail.focus_no is not None and (reply_no is None or reply_no == detail.focus_no):
            reply = detail.find_reply(reply_no=detail.focus_no)
        self.post_focus_reply_no = reply.no if reply else None
        self._pending_post_scroll_floor = self.post_focus_reply_no
        if reply is not None:
            self.post_only_op = False
        self.post_tab_floor_idx = -1
        self._push_view("post")
        self._prefetch_post_inline_images(detail)
        missing = reply is None and (reply_id is not None or reply_no not in (None, 0))
        fl_hint = f" · 定位 #{reply.no}" if reply else ""
        if missing:
            fl_hint = " · 目标回复不可见或已删除"
        img_hint = f" · {len(detail.images)} 图" if detail.images else ""
        self.set_status(f"#{detail.topic_id} · {detail.layout} · 回复 {detail.reply_count}{img_hint}{fl_hint}", "warn" if missing else "info")

    def open_floor_box(self, floor_no: int) -> None:
        if not self.current_topic:
            self.set_status("请先打开一个帖子。", "warn")
            return
        try:
            box = self.client.fetch_floor_box(self.current_topic.topic_id, floor_no)
        except SBError as exc:
            self.set_status(f"加载 #{floor_no} 楼中楼失败: {exc}", "err")
            return
        self.current_floor_no = floor_no
        self.current_floor_box = box
        self.floor_scroll = 0
        self._push_view("floor")
        self.set_status(f"主题 #{self.current_topic.topic_id} 第 #{floor_no} 楼（{box.total} 条楼中楼）", "ok")

    def _load_user_topics_page(self, *, announce: bool = True) -> None:
        u = self.current_user
        if not u or u.locked:
            return
        cur = self.user_topics_cursor_stack[self.user_topics_page_idx] if self.user_topics_page_idx < len(self.user_topics_cursor_stack) else ""
        try:
            page = self.client.fetch_user_topics(u.uid, cursor=cur, limit=50)
        except SBError as exc:
            if announce:
                self.set_status(f"加载用户主题第 {self.user_topics_page_idx + 1} 页失败: {exc}", "err")
            return
        self.user_topics = page.topics
        self.user_topics_next_cursor = page.next_cursor
        self.user_scroll = 0
        if announce:
            tail = "（/next 下一页）" if page.next_cursor else "（已是末页）"
            self.set_status(f"{u.username} 的主题 · 第 {self.user_topics_page_idx + 1} 页（{len(page.topics)} 条）{tail}", "ok")

    def _load_user_replies_page(self, *, announce: bool = True) -> None:
        u = self.current_user
        if not u or u.locked:
            return
        cur = self.user_replies_cursor_stack[self.user_replies_page_idx] if self.user_replies_page_idx < len(self.user_replies_cursor_stack) else ""
        try:
            replies, _, nxt = self.client.fetch_user_replies(u.uid, cursor=cur, limit=50)
        except SBError as exc:
            if announce:
                self.set_status(f"加载用户回帖第 {self.user_replies_page_idx + 1} 页失败: {exc}", "err")
            return
        self.user_replies = replies
        self.user_replies_next_cursor = nxt
        self.user_scroll = 0
        if announce:
            tail = "（/next 下一页）" if nxt else "（已是末页）"
            self.set_status(f"{u.username} 的回帖 · 第 {self.user_replies_page_idx + 1} 页（{len(replies)} 条）{tail}", "ok")

    def open_user(self, uid: int) -> None:
        try:
            prof = self.client.fetch_user(uid)
        except SBError as exc:
            self.set_status(f"加载用户 UID {uid} 失败: {exc}", "err")
            return
        self.current_user = prof
        self.user_tab = "topics"
        self.user_scroll = 0
        self.user_topics = []
        self.user_topics_cursor_stack = [""]
        self.user_topics_page_idx = 0
        self.user_topics_next_cursor = ""
        self.user_replies = []
        self.user_replies_cursor_stack = [""]
        self.user_replies_page_idx = 0
        self.user_replies_next_cursor = ""
        if not prof.locked:
            self._load_user_topics_page(announce=False)
            self._load_user_replies_page(announce=False)
        self._push_view("user")
        tail = " · /next 翻页" if self.user_topics_next_cursor else ""
        self.set_status(f"用户主页: {prof.username} (UID {prof.uid}) · 主题本页 {len(self.user_topics)} 条{tail}", "ok")

    def open_notifications(self, tab: str | None = None) -> None:
        target_tab = tab or self.notify_tab
        try:
            if target_tab == "dm":
                self.conversations = self.client.fetch_conversations()
                self.set_status(f"私信会话（共 {len(self.conversations)} 个）", "ok")
            else:
                kinds = None if target_tab == "all" else [target_tab]
                page = self.client.fetch_notifications(kinds=kinds)
                self.notify_page = page
                self.unread_notifications = page.unread
                self.set_status(f"通知中心：未读 {page.unread} 条 / 共 {page.total} 条", "ok")
        except SBError as exc:
            self.set_status(f"加载通知/私信失败: {exc}", "err")
            return
        self.notify_tab = target_tab
        self.notify_sel = 0
        self.notify_scroll = 0
        self._last_click_notify = (-1, 0.0)
        self._push_view("notify")

    def open_dm(self, token_or_uid: str) -> None:
        tok = token_or_uid.strip()
        if tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(self.conversations):
                tok = self.conversations[idx - 1].token
            else:
                try:
                    prof = self.client.fetch_user(idx)
                    if not prof.message_token:
                        self.set_status("无法获取该用户的私信地址（请确认已登录或对方未拉黑）。", "warn")
                        return
                    tok = prof.message_token
                except SBError as exc:
                    self.set_status(f"查找用户失败: {exc}", "err")
                    return
        try:
            thread = self.client.fetch_message_thread(tok)
        except SBError as exc:
            self.set_status(f"打开私信会话失败: {exc}", "err")
            return
        self.current_dm = thread
        self.dm_scroll = 999999
        self._push_view("dm")
        who = thread.other.username if thread.other else "已注销用户"
        self.set_status(f"私信对话：{who}（直接输入回车即可发送）", "ok")

    def open_points(self) -> None:
        try:
            page = self.client.fetch_my_points()
        except SBError as exc:
            self.set_status(f"获取烧饼明细失败: {exc}", "err")
            return
        self.points_page = page
        self.points_scroll = 0
        self._push_view("points")
        self.set_status(f"烧饼 {page.points} | 成长值 {page.growth}", "ok")

    def open_status(self) -> None:
        st = self.client.check_login_status()
        with self._bg_lock:
            self.login_status = st
            if st.logged_in and st.me:
                self.unread_notifications = st.me.unread_notifications
                self.unread_messages = st.me.unread_messages

        self.status_profile = None
        self.status_checkin = None
        self.status_points = None

        if st.logged_in and st.me:
            uid = st.me.uid
            if uid:
                try:
                    self.status_profile = self.client.fetch_user(uid)
                except SBError:
                    pass
            try:
                self.status_checkin = self.client.fetch_checkin_status()
            except SBError:
                pass
            try:
                self.status_points = self.client.fetch_my_points()
            except SBError:
                pass

        self.status_scroll = 0
        self._push_view("status")
        if st.logged_in and st.me:
            pts = f" {st.me.points}饼" if st.me.points is not None else ""
            lv = f" Lv.{st.me.level}" if st.me.level is not None else ""
            self.set_status(f"已登录: {st.me.username} (UID {st.me.uid}{lv}{pts})", "ok")
        else:
            self.set_status(st.message or "当前为访客模式，输入 /login 导入 Cookie 登录", "warn")

    # ── Background Workers ───────────────────────────────────────

    def _start_background_threads(self) -> None:
        def _startup_worker() -> None:
            self.refresh_login_status(quiet=True)
            self._needs_redraw.set()
            try:
                uinfo = check_for_updates(cfg=self.cfg, use_cache=True, timeout=6)
                with self._bg_lock:
                    self.update_info = uinfo
                if uinfo.has_update:
                    self._needs_redraw.set()
            except Exception:
                pass

        threading.Thread(target=_startup_worker, daemon=True).start()

        interval = self.cfg.effective_notify_interval()
        if interval > 0:
            def _poll_worker() -> None:
                while not self._stop_event.wait(interval):
                    if not self.cfg.has_auth():
                        continue
                    try:
                        me = self.client.fetch_me()
                        ring = False
                        with self._bg_lock:
                            prev_n = self.unread_notifications
                            prev_m = self.unread_messages or 0
                            self.login_status = LoginStatus(logged_in=True, state="logged_in", me=me, message="已登录")
                            self.unread_notifications = me.unread_notifications
                            self.unread_messages = me.unread_messages
                            if me.unread_notifications > prev_n or (me.unread_messages or 0) > prev_m:
                                ring = True
                        if ring and self.cfg.effective_notify_bell():
                            try:
                                sys.stdout.write("\a")
                                sys.stdout.flush()
                            except OSError:
                                pass
                        self._needs_redraw.set()
                    except Exception:
                        pass

            threading.Thread(target=_poll_worker, daemon=True).start()

    # ── External Editor Helper ───────────────────────────────────

    def _open_external_editor(self, initial_text: str, suffix: str = ".md") -> str | None:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi") or "vi"
        with tempfile.NamedTemporaryFile("w", suffix=suffix, encoding="utf-8", delete=False) as tf:
            tf.write(initial_text)
            tmp_path = Path(tf.name)
        try:
            self._leave_raw_mode()
            subprocess.run([*shlex.split(editor), str(tmp_path)], check=False)
            content = tmp_path.read_text(encoding="utf-8")
            return content
        except Exception as exc:
            self.set_status(f"调用外部编辑器失败: {exc}", "err")
            return None
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._enter_raw_mode()

    def _handle_new_topic_flow(self, forum_arg: str = "") -> None:
        f_slug = normalize_forum(forum_arg) if forum_arg else (self.forum_filter or "off-topic")
        if f_slug in MARKET_FORUMS:
            self.set_status("交易/拼车版块需填写结构化信息卡，请前往网页端发布。", "warn")
            return
        template = (
            f"# 版块: {f_slug}\n"
            f"# 标题（将下面一行改为你的帖子标题）:\n"
            f"TITLE: \n"
            f"# 正文（在下方分割线后编写 Markdown 正文，保存退出后自动发布；清空标题可取消）:\n"
            f"---\n\n"
        )
        edited = self._open_external_editor(template)
        if edited is None:
            return
        title = ""
        body_lines: list[str] = []
        in_body = False
        for ln in edited.splitlines():
            if not in_body:
                if ln.strip() == "---":
                    in_body = True
                    continue
                if ln.startswith("TITLE:"):
                    title = ln.split(":", 1)[1].strip()
                elif ln.startswith("FORUM:"):
                    f_slug = normalize_forum(ln.split(":", 1)[1].strip()) or f_slug
            else:
                body_lines.append(ln)
        body = "\n".join(body_lines).strip()
        if not title or not body:
            self.set_status("已取消发帖（标题或正文为空）。", "warn")
            return
        try:
            res = self.client.create_topic(forum=f_slug, title=title, body=body)
            self.set_status(res.message, "ok")
            tid = res.data.get("id")
            if tid and not res.data.get("held"):
                self.open_topic(int(tid))
        except PostingNoticeRequiredError as exc:
            self.set_status(f"{exc} 请在终端运行 `sb new` 或网页端完成首次发帖 30 秒阅读确认。", "warn")
        except SBError as exc:
            self.set_status(f"发帖失败: {exc}", "err")

    def _handle_edit_flow(self, floor_arg: str = "") -> None:
        if not self.current_topic:
            self.set_status("请先打开一个帖子再使用 /edit。", "warn")
            return
        if not floor_arg or floor_arg.lstrip("#") == "0":
            if not self.current_topic.can_edit:
                self.set_status("当前账号无权编辑此主题。", "warn")
                return
            template = f"TITLE: {self.current_topic.title}\n---\n{self.current_topic.raw_body or self.current_topic.body_md}\n"
            edited = self._open_external_editor(template)
            if edited is None:
                return
            parts = edited.split("\n---\n", 1)
            if len(parts) != 2:
                self.set_status("已取消编辑（缺少 --- 分割线）。", "warn")
                return
            new_title = parts[0].replace("TITLE:", "", 1).strip()
            new_body = parts[1].strip()
            if not new_title or not new_body:
                self.set_status("已取消编辑（标题或正文为空）。", "warn")
                return
            try:
                res = self.client.edit_topic(self.current_topic.topic_id, title=new_title, body=new_body)
                self.set_status(res.message, "ok")
                self.open_topic(self.current_topic.topic_id, reset_pages=False)
            except SBError as exc:
                self.set_status(f"编辑主题失败: {exc}", "err")
            return

        # Edit reply by floor number
        num_s = floor_arg.lstrip("#")
        if not num_s.isdigit():
            self.set_status("用法: /edit 或 /edit #楼层", "warn")
            return
        target_no = int(num_s)
        found = self._find_reply_by_no(target_no)
        if not found:
            self.set_status(f"当前页未找到 #{target_no} 楼。", "warn")
            return
        if not found.can_edit:
            self.set_status(f"无权编辑 #{target_no} 楼回复。", "warn")
            return
        edited = self._open_external_editor((found.raw_body or found.body_md) + "\n")
        if edited is None or not edited.strip():
            self.set_status("已取消编辑。", "warn")
            return
        try:
            res = self.client.edit_reply(found.id, edited.strip())
            self.set_status(res.message, "ok")
            self.open_topic(self.current_topic.topic_id, reset_pages=False)
        except SBError as exc:
            self.set_status(f"编辑回复失败: {exc}", "err")

    def _find_reply_by_no(self, floor_no: int) -> ReplyItem | None:
        if not self.current_topic:
            return None
        if self.view == "floor" and self.current_floor_box:
            for reply in self.current_floor_box.replies:
                if reply.no == floor_no:
                    return reply
        return self.current_topic.find_reply(reply_no=floor_no)

    def _preview_image(self, arg: str) -> None:
        if arg.lower() in SUPPORTED_PROTOCOLS:
            self.cfg.image_protocol = arg.lower()
            save_config(self.cfg)
            self._clear_graphics_next_frame = True
            self.set_status(f"图片协议已切换为: {self.cfg.image_protocol}", "ok")
            if self.current_topic:
                self._prefetch_post_inline_images(self.current_topic)
            if self.view == "image_viewer":
                self._load_viewer_image_async()
            return
        if not self.current_topic or not self.current_topic.images:
            self.set_status("当前帖子没有可预览的正文图片。", "warn")
            return
        idx = int(arg) if arg.isdigit() else 1
        pos = 0
        for i, im in enumerate(self.current_topic.images):
            if im.index == idx:
                pos = i
                break
        self._viewer_images = list(self.current_topic.images)
        self._viewer_idx = pos
        self._viewer_encoded = None
        self._viewer_error = ""
        self._push_view("image_viewer")
        self._load_viewer_image_async()

    def _load_viewer_image_async(self) -> None:
        if not self._viewer_images or not (0 <= self._viewer_idx < len(self._viewer_images)):
            return
        img = self._viewer_images[self._viewer_idx]
        proto = self._effective_image_protocol()
        if proto == "none":
            self._viewer_encoded = None
            self._viewer_loading = False
            self._viewer_error = (
                "当前终端未检测到原生图片协议（Kitty / iTerm2 / Sixel），已回退链接模式。"
                "如终端支持，可输入 `/image kitty`、`/image iterm2` 或 `/image sixel` 手动启用。"
            )
            self.set_status(f"图片 #{img.index} 回退链接模式（{img.url}）", "warn")
            return
        cols, rows = shutil.get_terminal_size((100, 30))
        max_cols = max(24, cols - 6)
        max_rows = max(6, rows - 10)
        self._viewer_encoded = None
        self._viewer_error = ""
        self._viewer_loading = True
        self._clear_graphics_next_frame = True
        target_idx = self._viewer_idx
        self.set_status(f"正在加载图片 [{img.index}/{len(self._viewer_images)}] {img.label()} ({protocol_display_name(proto)})...", "info")

        def _worker() -> None:
            try:
                fetched = fetch_image(img.url, config=self.cfg, timeout=15)
                enc = encode_image_with_metrics(
                    fetched,
                    proto,
                    max_cols=max_cols,
                    max_rows=max_rows,
                    filename=img.label(),
                )
                with self._bg_lock:
                    if self._viewer_idx == target_idx and self.view == "image_viewer":
                        self._viewer_encoded = enc
                        self._viewer_error = ""
                        self._viewer_loading = False
                        self._clear_graphics_next_frame = True
                        self.set_status(
                            f"图片 [{img.index}/{len(self._viewer_images)}] {img.label()} · {fetched.fmt.upper()} · {protocol_display_name(proto)}",
                            "ok",
                        )
            except ImageRenderError as exc:
                with self._bg_lock:
                    if self._viewer_idx == target_idx:
                        self._viewer_encoded = None
                        self._viewer_error = str(exc)
                        self._viewer_loading = False
                        self.set_status(f"图片加载失败: {exc}", "err")
            self._needs_redraw.set()

        threading.Thread(target=_worker, daemon=True).start()

    def _read_single_keypress_blocking(self) -> None:
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            os.read(fd, 32)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    # ── Command Dispatcher ───────────────────────────────────────

    def execute_input(self, raw_text: str) -> None:
        text = raw_text.strip()
        if self.awaiting_login_paste:
            self.awaiting_login_paste = False
            if text:
                self._import_login_cookie(text)
            else:
                self.set_status("已取消登录导入。", "warn")
            return

        if not text:
            if self.view == "list" and self.topics and 0 <= self.list_sel < len(self.topics):
                self.open_topic(self.topics[self.list_sel].topic_id)
            elif self.view == "notify":
                self._activate_selected_notify()
            return

        if text.startswith("/"):
            self._execute_slash(text)
            return

        # Context-sensitive plain text Enter
        if self.view == "post" and self.current_topic:
            self._submit_reply(text)
            return
        if self.view == "dm" and self.current_dm:
            self._submit_dm(text)
            return
        if self.view == "list":
            if text.lower() in ("exit", "quit", "q"):
                self.running = False
                return
            self.special_mode = "search"
            self.search_keyword = text
            self.load_topic_list(reset_pages=True)
            return

    def _submit_reply(self, body: str) -> None:
        if not self.current_topic:
            return
        tid = self.current_topic.topic_id
        try:
            res = self.client.post_reply(tid, body)
            new_no: int | None = None
            new_rid: int | None = None
            if isinstance(res.data, dict):
                if res.data.get("no") is not None:
                    try:
                        new_no = int(res.data["no"])
                    except (TypeError, ValueError):
                        pass
                if res.data.get("id") is not None:
                    try:
                        new_rid = int(res.data["id"])
                    except (TypeError, ValueError):
                        pass
                redir = str(res.data.get("url") or res.data.get("redirect") or "")
                if redir:
                    if new_rid is None:
                        m_rid = re.search(r"(?:[?&]reply_id=|#post-)(\d+)", redir)
                        if m_rid:
                            new_rid = int(m_rid.group(1))
                    if new_no is None:
                        m_rno = re.search(r"[?&]reply=(\d+)", redir)
                        if m_rno:
                            new_no = int(m_rno.group(1))
            self.open_topic(
                tid,
                reply_no=new_no,
                reply_id=new_rid,
                reset_pages=False,
                scroll_to_bottom=True,
            )
            self.set_status(res.message, "ok")
        except PostingNoticeRequiredError as exc:
            self.set_status(f"{exc} 请先运行 `sb reply` 或在网页端完成 30 秒首次发帖确认。", "warn")
        except SBError as exc:
            self.set_status(f"回复失败: {exc}", "err")

    def _submit_dm(self, content: str) -> None:
        if not self.current_dm:
            return
        try:
            _, msg = self.client.send_message(self.current_dm.token, content)
            self.set_status(msg, "ok")
            self.current_dm = self.client.fetch_message_thread(self.current_dm.token)
            self.dm_scroll = 999999
        except SBError as exc:
            self.set_status(f"发送私信失败: {exc}", "err")

    def _activate_selected_notify(self) -> None:
        if self.notify_tab == "dm":
            if 0 <= self.notify_sel < len(self.conversations):
                self.open_dm(self.conversations[self.notify_sel].token)
            return
        if self.notify_page and 0 <= self.notify_sel < len(self.notify_page.notifications):
            item = self.notify_page.notifications[self.notify_sel]
            if item.topic_id:
                self.open_topic(item.topic_id, reply_id=item.reply_id, reply_no=item.reply_no)
            elif item.sender and item.sender.uid:
                self.open_user(item.sender.uid)

    def _import_login_cookie(self, raw_text: str) -> None:
        cookie, ua = extract_headers_from_curl(raw_text)
        if not cookie:
            self.set_status("未识别到 Cookie，请粘贴浏览器 `Copy as cURL (bash)` 或 `key=val; ...` Cookie。", "err")
            return
        self.cfg.cookie = cookie
        if ua:
            self.cfg.user_agent = ua
        save_config(self.cfg)
        self.client = SBClient(self.cfg)
        self.refresh_login_status(quiet=False)
        if self.current_topic:
            self.current_topic.my_vote = 0
            self.current_topic.bookmarked = False
            self.client.sync_topic_actions(self.current_topic)

    def _execute_slash(self, raw: str) -> None:
        parts = raw.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/exit", "/quit", "/q"):
            self.running = False
            return
        if cmd == "/help":
            self.help_scroll = 0
            self._push_view("help")
            return
        if cmd == "/back":
            self._go_back()
            return
        if cmd == "/home":
            self.view_stack.clear()
            self.view = "list"
            self.tab_idx = 0
            self.forum_filter = ""
            self.kind_filter = ""
            self.special_mode = ""
            self.search_keyword = ""
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/refresh":
            if self.view == "list":
                self.load_topic_list(reset_pages=False, refresh=True)
            elif self.view == "post" and self.current_topic:
                self.open_topic(self.current_topic.topic_id, reset_pages=False, refresh_actions=True)
            elif self.view == "notify":
                self.open_notifications()
            elif self.view == "dm" and self.current_dm:
                self.open_dm(self.current_dm.token)
            elif self.view == "points":
                self.open_points()
            elif self.view == "status":
                self.open_status()
            return
        if cmd in ("/status", "/me", "/whoami"):
            self.open_status()
            return
        if cmd == "/login":
            if arg:
                self._import_login_cookie(arg)
            else:
                self.awaiting_login_paste = True
                self.set_status("请直接粘贴浏览器 Copy as cURL (bash) 或 Cookie 后按 Enter（Esc 取消）", "info")
            return
        if cmd == "/logout":
            if self.cfg.refresh_token:
                revoke_token(cfg=self.cfg, token=self.cfg.refresh_token)
            self.cfg.cookie = ""
            self.cfg.access_token = ""
            self.cfg.refresh_token = ""
            self.cfg.token_expires_at = 0.0
            save_config(self.cfg)
            self.client = SBClient(self.cfg)
            self.login_status = LoginStatus(logged_in=False, state="unconfigured", message="已登出")
            self.unread_notifications = 0
            self.unread_messages = None
            if self.current_topic:
                self.current_topic.my_vote = 0
                self.current_topic.bookmarked = False
            self.set_status("已登出并清除本地 Cookie 与令牌。", "ok")
            return
        if cmd == "/open":
            if not arg:
                self.set_status("用法: /open <帖子ID或列表编号>[#楼层]", "warn")
                return
            if arg.isdigit() and 1 <= int(arg) <= len(self.topics) and int(arg) < 1000:
                self.open_topic(self.topics[int(arg) - 1].topic_id)
                return
            tid, rno, rid = extract_topic_target(arg)
            if tid:
                self.open_topic(tid, reply_no=rno, reply_id=rid)
            else:
                self.set_status(f"无法识别帖子目标: {arg}", "warn")
            return
        if cmd in ("/forum", "/cat"):
            if not arg or arg.lower() in ("all", "全部"):
                self.forum_filter = ""
                self.kind_filter = ""
                self.special_mode = ""
                self.tab_idx = 0
            else:
                slug = normalize_forum(arg)
                self.forum_filter = slug
                self.kind_filter = ""
                self.special_mode = ""
                for i, t in enumerate(TUI_TABS):
                    if t.key == f"forum:{slug}":
                        self.tab_idx = i
                        break
            self.view = "list"
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/kind":
            if not arg or arg.lower() in ("all", "none", "clear"):
                self.kind_filter = ""
                self.tab_idx = 0
            else:
                k = normalize_kind(arg)
                if k is None:
                    self.set_status("可选专题: hot / featured / pinned / redpacket / bounty / poll / prize", "warn")
                    return
                self.kind_filter = k
                self.forum_filter = ""
                self.special_mode = ""
                for i, t in enumerate(TUI_TABS):
                    if t.key == f"kind:{k}":
                        self.tab_idx = i
                        break
            self.view = "list"
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/sort":
            if not arg:
                self.sort_by = "post" if self.sort_by == "comment" else "comment"
            else:
                s = normalize_sort(arg)
                if not s:
                    self.set_status("排序仅支持 comment(最新回复) 或 post(最新发布)", "warn")
                    return
                self.sort_by = s
            self.cfg.sort_by = self.sort_by
            save_config(self.cfg)
            self.view = "list"
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/search":
            if not arg:
                self.special_mode = ""
                self.search_keyword = ""
            else:
                self.special_mode = "search"
                self.search_keyword = arg
            self.view_stack.clear()
            self.view = "list"
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/following":
            self.special_mode = "following"
            self.view_stack.clear()
            self.view = "list"
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/bookmarks":
            self.special_mode = "bookmarked"
            self.view_stack.clear()
            self.view = "list"
            self.load_topic_list(reset_pages=True)
            return
        if cmd == "/new":
            self._handle_new_topic_flow(arg)
            return
        if self.view not in ("post", "floor") and cmd in (
            "/edit", "/reply", "/vote", "/light", "/bookmark", "/floor", "/f",
        ):
            # The previous topic can still be cached after going back to the list.
            self.set_status("请先打开一个帖子。", "warn")
            return
        if cmd == "/edit":
            self._handle_edit_flow(arg)
            return
        if cmd == "/reply":
            if not self.current_topic:
                self.set_status("请先打开一个帖子再回复。", "warn")
                return
            if not arg:
                self.set_status("用法: /reply [#楼层] <回复内容>", "warn")
                return
            m = re.match(r"^#(\d+)\s+(.+)$", arg, re.S)
            if m:
                fl_no = int(m.group(1))
                body_txt = m.group(2).strip()
                target = self._find_reply_by_no(fl_no)
                if not target or target.deleted:
                    self.set_status(f"当前页未找到可回复的 #{fl_no} 楼，未发送。", "warn")
                    return
                self._submit_reply(f"@{target.author.username} #{fl_no} {body_txt}")
            else:
                self._submit_reply(arg)
            return
        if cmd == "/vote":
            if not self.current_topic:
                self.set_status("请先打开一个帖子。", "warn")
                return
            act = arg.lower() if arg else "up"
            topic = self.current_topic
            if topic.my_vote:
                label = "支持" if topic.my_vote > 0 else "反对"
                self.set_status(f"已{label}，不可重复投票或更改。", "info")
                return
            try:
                res = self.client.vote_topic(topic.topic_id, act)
                topic.my_vote = res.data.get("my_vote", 1 if act == "up" else -1)
                topic.like_count = res.data.get("like_count", topic.like_count)
                topic.dislike_count = res.data.get("dislike_count", topic.dislike_count)
                self.set_status(res.message, "ok")
            except SBError as exc:
                self.set_status(f"投票失败: {exc}", "err")
            return
        if cmd == "/light":
            if not self.current_topic:
                self.set_status("请先打开一个帖子。", "warn")
                return
            parts_l = arg.split()
            if not parts_l or not parts_l[0].lstrip("#").isdigit():
                self.set_status("用法: /light <#楼层> [unlight]", "warn")
                return
            fl_no = int(parts_l[0].lstrip("#"))
            act = parts_l[1].lower() if len(parts_l) > 1 else "light"
            target = self._find_reply_by_no(fl_no)
            if not target:
                self.set_status(f"当前页未找到 #{fl_no} 楼。", "warn")
                return
            try:
                res = self.client.light_reply(target.id, act, topic_id=self.current_topic.topic_id)
                target.my_light = res.data.get("my_light", 1 if act == "light" else -1)
                target.light_count = res.data.get("light_count", target.light_count)
                self.set_status(res.message, "ok")
            except SBError as exc:
                self.set_status(f"点亮失败: {exc}", "err")
            return
        if cmd == "/bookmark":
            if not self.current_topic:
                self.set_status("请先打开一个帖子。", "warn")
                return
            on = False if arg.lower() in ("off", "0", "false", "cancel") else (not self.current_topic.bookmarked if not arg else True)
            try:
                res = self.client.bookmark_topic(self.current_topic.topic_id, on=on)
                self.current_topic.bookmarked = bool(res.data.get("bookmarked", on))
                self.set_status(res.message, "ok")
            except SBError as exc:
                self.set_status(f"收藏失败: {exc}", "err")
            return
        if cmd in ("/floor", "/f"):
            if not self.current_topic:
                self.set_status("请先打开一个帖子。", "warn")
                return
            num = arg.lstrip("#")
            if not num.isdigit():
                self.set_status("用法: /floor <#楼层>", "warn")
                return
            self.open_floor_box(int(num))
            return
        if cmd == "/layout":
            new_l = arg.lower() if arg in ("tree", "flat") else ("flat" if self.post_layout == "tree" else "tree")
            self.post_layout = new_l
            self.cfg.layout = new_l
            save_config(self.cfg)
            self.set_status(f"帖子布局已切换为: {new_l}", "ok")
            if self.view == "post" and self.current_topic:
                self.open_topic(self.current_topic.topic_id, reset_pages=True)
            return
        if cmd == "/order":
            new_o = arg.lower() if arg in ("asc", "desc") else ("desc" if self.post_order != "desc" else "asc")
            self.post_order = new_o
            self.set_status(f"回复顺序已切换为: {'倒序' if new_o == 'desc' else '正序'}", "ok")
            if self.view == "post" and self.current_topic:
                self.open_topic(self.current_topic.topic_id, reset_pages=True)
            return
        if cmd == "/op":
            if arg.lower() in ("on", "1", "true"):
                self.post_only_op = True
            elif arg.lower() in ("off", "0", "false"):
                self.post_only_op = False
            else:
                self.post_only_op = not self.post_only_op
            self.post_scroll = 0
            self.set_status(f"只看楼主: {'开启' if self.post_only_op else '关闭'}", "ok")
            return
        if cmd == "/user":
            if not arg:
                if self.login_status.logged_in and self.login_status.me:
                    self.open_user(self.login_status.me.uid)
                else:
                    self.set_status("用法: /user <UID>", "warn")
                return
            if not arg.isdigit():
                self.set_status("sb.sb 用户接口按 UID 查询，请输入数字 UID（如 /user 1）。", "warn")
                return
            self.open_user(int(arg))
            return
        if cmd == "/notify":
            if arg.lower() == "read":
                try:
                    res = self.client.mark_notifications_read()
                    self.unread_notifications = 0
                    self.set_status(res.message, "ok")
                    if self.view == "notify":
                        self.open_notifications()
                except SBError as exc:
                    self.set_status(f"标记已读失败: {exc}", "err")
                return
            if arg.lower() == "bell":
                self.cfg.notify_bell = not self.cfg.notify_bell
                save_config(self.cfg)
                self.set_status(f"新通知终端响铃: {'开启' if self.cfg.notify_bell else '关闭'}", "ok")
                return
            tab = arg.lower() if arg.lower() in ("all", "reply", "mention", "like", "light", "points", "system", "dm") else "all"
            self.open_notifications(tab)
            return
        if cmd == "/dm":
            if not arg:
                self.open_notifications("dm")
            else:
                self.open_dm(arg)
            return
        if cmd == "/points":
            self.open_points()
            return
        if cmd == "/checkin":
            try:
                st = self.client.do_checkin(message=arg)
                if st.result and st.result.get("fresh"):
                    self.set_status(f"签到成功！获得 +{st.result.get('total', 0)} 烧饼（连签 {st.streak} 天）", "ok")
                else:
                    self.set_status(f"今日已签到（连签 {st.streak} 天）", "ok")
            except ScopeError:
                self.set_status(
                    f"烧饼论坛签到接口仅开放给网页端与官方 App，请打开 {self.cfg.effective_base_url()}/checkin/ 完成签到。",
                    "warn",
                )
            except SBError as exc:
                self.set_status(f"签到失败: {exc}", "err")
            return
        if cmd in ("/image", "/img"):
            self._preview_image(arg)
            return
        if cmd in ("/page", "/p"):
            self._handle_page_cmd(arg)
            return
        if cmd in ("/next", "/n"):
            self._page_next()
            return
        if cmd in ("/prev", "/pr"):
            self._page_prev()
            return
        if cmd == "/last":
            self._page_last()
            return
        if cmd == "/theme":
            m = arg.lower() if arg.lower() in ("light", "dark", "auto") else ("light" if self.theme.name == "dark" else "dark")
            self.cfg.theme = m
            save_config(self.cfg)
            self._apply_theme(m)
            self.set_status(f"主题已切换为: {m}", "ok")
            return
        if cmd in ("/version", "/v"):
            with self._bg_lock:
                u_inf = self.update_info
            extra = ""
            if u_inf and u_inf.has_update and u_inf.latest_version:
                extra = f"（有新版本 v{u_inf.latest_version}，输入 /update now 更新）"
            elif u_inf and u_inf.latest_version:
                extra = "（已是最新）"
            self.set_status(f"sb-cli v{__version__}{extra}", "ok")
            return
        if cmd == "/update":
            if arg.lower() in ("now", "apply", "yes"):
                try:
                    changed, msg, info = perform_update(cfg=self.cfg)
                    self.update_info = info
                    self.set_status(msg + ("（重启 sb 生效）" if changed else ""), "ok")
                except UpdateError as exc:
                    self.set_status(f"更新失败: {exc}", "err")
            else:
                try:
                    info = check_for_updates(cfg=self.cfg, use_cache=False)
                    self.update_info = info
                    hint = "（输入 /update now 立即更新）" if info.has_update else ""
                    self.set_status(f"{info.message}{hint}", "ok" if not info.has_update else "warn")
                except UpdateError as exc:
                    self.set_status(f"检查更新失败: {exc}", "err")
            return

        self.set_status(f"未知命令: {cmd}（输入 /help 查看全部命令）", "warn")

    def _page_next(self) -> None:
        if self.view == "list":
            if not self.list_next_cursor:
                self.set_status("已经是最后一页。", "info")
                return
            if self.list_page_idx + 1 >= len(self.list_cursor_stack):
                self.list_cursor_stack.append(self.list_next_cursor)
            self.list_page_idx += 1
            self.load_topic_list(reset_pages=False)
        elif self.view == "post" and self.current_topic:
            if not self.current_topic.next_cursor:
                self.set_status("已经是回复最后一页。", "info")
                return
            if self.post_page_idx + 1 >= len(self.post_cursor_stack):
                self.post_cursor_stack.append(self.current_topic.next_cursor)
            self.post_page_idx += 1
            self.open_topic(self.current_topic.topic_id, reset_pages=False)
        elif self.view == "user" and self.current_user:
            if self.user_tab == "topics":
                if not self.user_topics_next_cursor:
                    self.set_status("已经是主题最后一页。", "info")
                    return
                if self.user_topics_page_idx + 1 >= len(self.user_topics_cursor_stack):
                    self.user_topics_cursor_stack.append(self.user_topics_next_cursor)
                self.user_topics_page_idx += 1
                self._load_user_topics_page()
            else:
                if not self.user_replies_next_cursor:
                    self.set_status("已经是回帖最后一页。", "info")
                    return
                if self.user_replies_page_idx + 1 >= len(self.user_replies_cursor_stack):
                    self.user_replies_cursor_stack.append(self.user_replies_next_cursor)
                self.user_replies_page_idx += 1
                self._load_user_replies_page()

    def _page_prev(self) -> None:
        if self.view == "list":
            if self.list_page_idx <= 0:
                self.set_status("已经是第 1 页。", "info")
                return
            self.list_page_idx -= 1
            self.load_topic_list(reset_pages=False)
        elif self.view == "post" and self.current_topic:
            if self.post_page_idx <= 0:
                self.set_status("已经是回复第 1 页。", "info")
                return
            self.post_page_idx -= 1
            self.open_topic(self.current_topic.topic_id, reset_pages=False)
        elif self.view == "user" and self.current_user:
            if self.user_tab == "topics":
                if self.user_topics_page_idx <= 0:
                    self.set_status("已经是主题第 1 页。", "info")
                    return
                self.user_topics_page_idx -= 1
                self._load_user_topics_page()
            else:
                if self.user_replies_page_idx <= 0:
                    self.set_status("已经是回帖第 1 页。", "info")
                    return
                self.user_replies_page_idx -= 1
                self._load_user_replies_page()

    def _page_last(self) -> None:
        if self.view == "post" and self.current_topic:
            self.open_topic(self.current_topic.topic_id, reset_pages=False, scroll_to_bottom=True)
            return
        if self.view == "list":
            total_pages = self._list_total_pages()
            if self._supports_direct_list_offset() and total_pages > 0:
                if self.list_page_idx + 1 == total_pages:
                    self.set_status(f"当前已在最后一页（第 {total_pages}/{total_pages} 页）。", "info")
                    return
                self._jump_list_to_page_offset(total_pages)
                return
            self.set_status("当前列表未提供总页数，暂不支持直接跳末页（可用 /next 或 /page <页码> 翻页）。", "warn")
            return
        self.set_status("当前页面不支持 /last（首页列表和帖子详情页可用）。", "warn")

    def _handle_page_cmd(self, arg: str) -> None:
        raw = (arg or "").strip().lower()
        if not raw:
            self.set_status("用法: /page <正整数页码>（如 /page 2 或 /p 3，也支持 next / prev / last）", "warn")
            return
        if raw in ("next", "n", "+"):
            self._page_next()
            return
        if raw in ("prev", "p", "pr", "-"):
            self._page_prev()
            return
        if raw in ("first", "1"):
            raw = "1"
        elif raw in ("last", "end"):
            self._page_last()
            return
        if not raw.isdigit() or int(raw) < 1:
            self.set_status("用法: /page <正整数页码>（如 /page 2 或 /p 3）", "warn")
            return
        target_page = int(raw)
        target_idx = target_page - 1

        if self.view == "list":
            total_pages = self._list_total_pages()
            if self._supports_direct_list_offset():
                clamped = False
                if total_pages > 0 and target_page > total_pages:
                    target_page = total_pages
                    target_idx = target_page - 1
                    clamped = True
                if target_idx == self.list_page_idx:
                    self.set_status(f"当前已在第 {self._list_page_label()} 页。", "info")
                    return
                self._jump_list_to_page_offset(target_page)
                if clamped:
                    self.set_status(f"最多 {total_pages} 页，已跳至第 {self._list_page_label()} 页（{len(self.topics)} 帖）", "info")
                return
            if target_idx == self.list_page_idx:
                self.set_status(f"当前已在第 {target_page} 页。", "info")
                return
            if target_idx < len(self.list_cursor_stack):
                self.list_page_idx = target_idx
                self.load_topic_list(reset_pages=False)
                return
            # Jump to the furthest known page first so list_next_cursor matches it
            furthest = len(self.list_cursor_stack) - 1
            if self.list_page_idx != furthest or (not self.list_next_cursor and not self.topics):
                self.list_page_idx = furthest
                self.load_topic_list(reset_pages=False)
            max_hops = 25
            hops = 0
            while self.list_page_idx < target_idx and self.list_next_cursor and hops < max_hops:
                nxt = self.list_next_cursor
                if self.list_page_idx + 1 >= len(self.list_cursor_stack):
                    self.list_cursor_stack.append(nxt)
                self.list_page_idx += 1
                self.load_topic_list(reset_pages=False)
                hops += 1
            if self.list_page_idx < target_idx:
                if not self.list_next_cursor:
                    self.set_status(f"已到达最后一页（第 {self.list_page_idx + 1} 页）。", "info")
                else:
                    self.set_status(f"单次最多向后翻 {max_hops} 页，当前已到第 {self.list_page_idx + 1} 页（可再次输入 /page {target_page} 继续）。", "warn")
            return

        if self.view == "post" and self.current_topic:
            if target_idx == self.post_page_idx:
                self.set_status(f"当前已在回复第 {target_page} 页。", "info")
                return
            if target_idx < len(self.post_cursor_stack):
                self.post_page_idx = target_idx
                self.open_topic(self.current_topic.topic_id, reset_pages=False)
                return
            furthest_p = len(self.post_cursor_stack) - 1
            if self.post_page_idx != furthest_p:
                self.post_page_idx = furthest_p
                self.open_topic(self.current_topic.topic_id, reset_pages=False)
            max_hops = 25
            hops = 0
            while self.post_page_idx < target_idx and self.current_topic and self.current_topic.next_cursor and hops < max_hops:
                nxt = self.current_topic.next_cursor
                if self.post_page_idx + 1 >= len(self.post_cursor_stack):
                    self.post_cursor_stack.append(nxt)
                self.post_page_idx += 1
                self.open_topic(self.current_topic.topic_id, reset_pages=False)
                hops += 1
            if self.post_page_idx < target_idx:
                if not (self.current_topic and self.current_topic.next_cursor):
                    self.set_status(f"已到达回复最后一页（第 {self.post_page_idx + 1} 页）。", "info")
                else:
                    self.set_status(f"单次最多向后翻 {max_hops} 页，当前已到回复第 {self.post_page_idx + 1} 页。", "warn")
            return

        if self.view == "user" and self.current_user:
            uid = self.current_user.uid
            if self.user_tab == "topics":
                if target_idx == self.user_topics_page_idx:
                    self.set_status(f"当前已在主题第 {target_page} 页。", "info")
                    return
                if self.user_topics_next_cursor.startswith(f"/u/{uid}/") or (
                    self.user_topics_page_idx > 0 and self.user_topics_cursor_stack[self.user_topics_page_idx].startswith(f"/u/{uid}/")
                ):
                    while len(self.user_topics_cursor_stack) <= target_idx:
                        pno = len(self.user_topics_cursor_stack) + 1
                        self.user_topics_cursor_stack.append(f"/u/{uid}/topics/page/{pno}/#tabs")
                    self.user_topics_page_idx = target_idx
                    self._load_user_topics_page()
                    return
                if target_idx < len(self.user_topics_cursor_stack):
                    self.user_topics_page_idx = target_idx
                    self._load_user_topics_page()
                    return
                furthest_u = len(self.user_topics_cursor_stack) - 1
                if self.user_topics_page_idx != furthest_u:
                    self.user_topics_page_idx = furthest_u
                    self._load_user_topics_page(announce=False)
                hops = 0
                while self.user_topics_page_idx < target_idx and self.user_topics_next_cursor and hops < 25:
                    nxt = self.user_topics_next_cursor
                    if self.user_topics_page_idx + 1 >= len(self.user_topics_cursor_stack):
                        self.user_topics_cursor_stack.append(nxt)
                    self.user_topics_page_idx += 1
                    self._load_user_topics_page(announce=False)
                    hops += 1
                self.set_status(f"{self.current_user.username} 的主题 · 第 {self.user_topics_page_idx + 1} 页（{len(self.user_topics)} 条）", "ok")
                return
            else:
                if target_idx == self.user_replies_page_idx:
                    self.set_status(f"当前已在回帖第 {target_page} 页。", "info")
                    return
                if target_idx < len(self.user_replies_cursor_stack):
                    self.user_replies_page_idx = target_idx
                    self._load_user_replies_page()
                    return
                furthest_r = len(self.user_replies_cursor_stack) - 1
                if self.user_replies_page_idx != furthest_r:
                    self.user_replies_page_idx = furthest_r
                    self._load_user_replies_page(announce=False)
                hops = 0
                while self.user_replies_page_idx < target_idx and self.user_replies_next_cursor and hops < 25:
                    nxt = self.user_replies_next_cursor
                    if self.user_replies_page_idx + 1 >= len(self.user_replies_cursor_stack):
                        self.user_replies_cursor_stack.append(nxt)
                    self.user_replies_page_idx += 1
                    self._load_user_replies_page(announce=False)
                    hops += 1
                self.set_status(f"{self.current_user.username} 的回帖 · 第 {self.user_replies_page_idx + 1} 页（{len(self.user_replies)} 条）", "ok")
                return

        self.set_status("当前视图不支持 /page 翻页（首页列表、帖子详情页和用户主页可用）。", "warn")

    def _select_tab(self, idx: int) -> None:
        target_idx = idx % len(TUI_TABS)
        is_refresh = (target_idx == self.tab_idx) and not self.special_mode
        self.tab_idx = target_idx
        tab = TUI_TABS[self.tab_idx]
        self.special_mode = ""
        self.search_keyword = ""
        if tab.key.startswith("forum:"):
            self.forum_filter = tab.key.split(":", 1)[1]
            self.kind_filter = ""
        elif tab.key.startswith("kind:"):
            self.kind_filter = tab.key.split(":", 1)[1]
            self.forum_filter = ""
        else:
            self.forum_filter = ""
            self.kind_filter = ""
        self.load_topic_list(reset_pages=True, refresh=is_refresh)

    # ── Rendering ────────────────────────────────────────────────

    def _build_post_rendered_lines(self, width: int) -> list[RenderedLine]:
        d = self.current_topic
        if not d:
            self._post_line_actions = []
            return []
        t = self.theme
        pal = self._md_palette()
        out: list[RenderedLine] = []
        actions: list[tuple[str, Any] | None] = []
        inline_slots: list[tuple[int, int, EncodedImage]] = []
        proto = self._effective_image_protocol()
        img_max_cols, img_max_rows = self._inline_image_box(cols=width)

        def _add(rl: RenderedLine, act: tuple[str, Any] | None = None) -> None:
            out.append(rl)
            actions.append(act)

        def _add_md_lines(md_lines: list[RenderedLine], indent_cols: int) -> None:
            for rl in md_lines:
                im = rl.image
                _add(rl, ("preview_image", im.index) if im else None)
                if im and proto != "none":
                    k = (im.url, proto, img_max_cols, img_max_rows)
                    ek = (im.url, proto)
                    with self._bg_lock:
                        enc = self._inline_images.get(k)
                        loading = k in self._inline_image_loading
                        err = self._inline_image_errors.get(ek, "")
                    if enc is not None:
                        start_idx = len(out)
                        inline_slots.append((start_idx, indent_cols + 1, enc))
                        for _ in range(max(1, enc.rows)):
                            _add(RenderedLine(""), ("preview_image", im.index))
                    elif loading:
                        _add(RenderedLine(f"{' ' * indent_cols}{t.muted}⏳ 正在加载图片 #{im.index}...{RESET}"), ("preview_image", im.index))
                    elif err:
                        _add(RenderedLine(f"{' ' * indent_cols}{t.muted}⚠ 图片 #{im.index} 内联失败: {truncate_display(err, max(20, width - indent_cols - 20))}{RESET}"), ("preview_image", im.index))

        f_lbl = forum_short(d.forum_slug, d.forum_name)
        badges: list[str] = []
        if d.pinned:
            badges.append(f"{t.red}[顶]{RESET}")
        if d.featured:
            badges.append(f"{t.yellow}[精]{RESET}")
        if d.kind:
            badges.append(f"{t.magenta}[{kind_label(d.kind)}]{RESET}")
        if d.closed:
            badges.append(f"{t.muted}[锁]{RESET}")
        b_str = (" ".join(badges) + " ") if badges else ""
        _add(RenderedLine(f"{t.forum_color(d.forum_slug)}{BOLD}[{f_lbl}]{RESET} {b_str}{BOLD}{d.title}{RESET}"))

        lv = f" Lv.{d.author.level}" if d.author.level is not None else ""
        bm = " ★已藏" if d.bookmarked else ""
        vote_s = f" 👍{d.like_count}"
        meta = (
            f"{t.green}{d.author.username}{RESET}{t.muted}{lv} (UID {d.author.uid}) · "
            f"{format_abs_time(d.created_ts, d.created_at)} · "
            f"阅 {d.view_count} · 回 {d.reply_count}{vote_s}{bm} · {d.layout}{RESET}"
        )
        _add(RenderedLine(meta), ("open_user", d.author.uid) if d.author.uid else None)
        if d.listing:
            lst = d.listing
            l_txt = "  ".join(
                str(x)
                for x in (lst.get("intent_label"), lst.get("category_name"), lst.get("price"), lst.get("status_label"))
                if x
            )
            if l_txt:
                _add(RenderedLine(f"{t.yellow}{BOLD}[集市信息卡] {l_txt}{RESET}"))

        _add(RenderedLine(f"{t.divider}{'═' * max(20, width - 2)}{RESET}"))
        _add_md_lines(render_markdown_lines(d.body_md or "（无正文）", max(30, width - 2), palette=pal, indent="  ", images=d.images), 2)

        def _append_reply(r: ReplyItem, badge: str = "") -> None:
            _add(RenderedLine(f"{t.divider}  {'─' * max(16, width - 4)}{RESET}"))
            uid_s = f" {t.muted}(UID {r.author.uid}){RESET}" if r.author.uid else ""
            lv_s = f" {t.accent}Lv.{r.author.level}{RESET}" if r.author.level is not None else ""
            op_s = f" {t.magenta}[楼主]{RESET}" if r.is_op else ""
            lit_s = f" {t.yellow}💡{r.light_count}{RESET}" if r.light_count > 0 else ""
            dev_s = f" {t.muted}来自 {r.device}{RESET}" if r.device else ""
            bdg = f" {t.yellow}{BOLD}{badge}{RESET}" if badge else ""
            marker = f" {t.yellow}▸{RESET}" if r.no == self.post_focus_reply_no else "  "
            ts = format_relative_time(r.created_ts, r.created_at[:16])
            _add(
                RenderedLine(
                    f"{marker}{t.magenta}{BOLD}#{r.no}{RESET}{bdg} {t.green}{BOLD}{r.author.username}{RESET}{uid_s}{lv_s}{op_s} "
                    f"{t.muted}{ts}{RESET}{lit_s}{dev_s}"
                ),
                ("select_floor", (r.no, r.author.username)),
            )
            _add_md_lines(render_markdown_lines(r.body_md or "", max(30, width - 2), palette=pal, indent="    ", images=r.images), 4)
            if r.box and r.box.replies:
                for sr in r.box.replies:
                    s_uid = f" {t.muted}(UID {sr.author.uid}){RESET}" if sr.author.uid else ""
                    to_s = f" → {t.accent}{sr.to_user.username}{RESET}" if sr.to_user else ""
                    s_op = f" {t.magenta}[楼主]{RESET}" if sr.is_op else ""
                    s_lit = f" {t.yellow}💡{sr.light_count}{RESET}" if sr.light_count else ""
                    s_body = " ".join((sr.body_md or "").splitlines()).strip()
                    target = sr.no == self.post_focus_reply_no
                    marker = f"{t.yellow}▸{RESET}" if target else f"{t.divider}│{RESET}"
                    line = f"      {marker} {t.magenta}#{sr.no}{RESET} {t.green}{sr.author.username}{RESET}{s_uid}{s_op}{to_s}"
                    _add(RenderedLine(f"{line}{s_lit}" if target else f"{line}: {s_body}{s_lit}"), ("select_floor", (sr.no, sr.author.username)))
                    if target:
                        _add_md_lines(render_markdown_lines(sr.body_md or "", max(30, width - 2), palette=pal, indent="        ", images=sr.images), 8)
                if r.box.total > len(r.box.replies):
                    more = r.box.total - len(r.box.replies)
                    _add(
                        RenderedLine(f"      {t.muted}└─ 还有 {more} 条楼中楼（点击或输入 /floor {r.no} 展开）{RESET}"),
                        ("open_floor", r.no),
                    )

        if d.pinned_replies and not self.post_only_op:
            _add(RenderedLine(""))
            _add(RenderedLine(f"{t.yellow}{BOLD}── 置顶回帖 ──{RESET}"))
            for pr in d.pinned_replies:
                _append_reply(pr, "[置顶]")

        if d.top_lit and not self.post_only_op:
            _add(RenderedLine(""))
            _add(RenderedLine(f"{t.yellow}{BOLD}── 亮了的回帖 ──{RESET}"))
            for lr in d.top_lit[:4]:
                _append_reply(lr, "[亮了]")

        replies = [r for r in d.replies if (not self.post_only_op or r.is_op)]
        _add(RenderedLine(""))
        hdr = f"── 只看楼主 ({len(replies)} 条) ──" if self.post_only_op else f"── 回复区（第 {self.post_page_idx + 1} 页 · 共 {d.reply_count} 条）──"
        _add(RenderedLine(f"{t.accent}{BOLD}{hdr}{RESET}"))
        if not replies:
            _add(RenderedLine(f"  {t.muted}（本页暂无符合条件的回复）{RESET}"))
        else:
            for r in replies:
                _append_reply(r)
        if d.images:
            _add(RenderedLine(""))
            _add(RenderedLine(f"{t.muted}含 {len(d.images)} 张图片（点击图片或输入 /image 1 大图预览）{RESET}"), ("preview_image", 1))
        self._post_line_actions = actions
        self._post_inline_slots = inline_slots
        return out

    def render(self) -> None:
        cols, rows = shutil.get_terminal_size((100, 30))
        cols = max(60, cols)
        rows = max(16, rows)
        t = self.theme
        self._click_regions.clear()
        self._frame_graphics.clear()

        # Use explicit 1-based cursor positioning per row + disable autowrap during frame draw
        frame: list[str] = []

        # Row 1: Top bordered header bar (NodeSeek-CLI style: ╭ brand/back ──── badges ╮)
        if self.view == "post" and self.current_topic:
            left_plain = f" ‹ 返回 │ 帖子 #{self.current_topic.topic_id} "
        elif self.view == "image_viewer" and self._viewer_images:
            cur_im = self._viewer_images[min(self._viewer_idx, len(self._viewer_images) - 1)]
            left_plain = f" ‹ 返回 │ 图片 #{cur_im.index} ({self._viewer_idx + 1}/{len(self._viewer_images)}) "
        elif self.view == "floor":
            left_plain = f" ‹ 返回 │ #{self.current_floor_no} 楼中楼 "
        elif self.view == "notify":
            left_plain = " ‹ 返回 │ 私信会话 " if self.notify_tab == "dm" else " ‹ 返回 │ 通知中心 "
        elif self.view == "dm" and self.current_dm:
            who = self.current_dm.other.username if self.current_dm.other else "私信"
            left_plain = f" ‹ 返回 │ 私信：{truncate_display(who, 16)} "
        elif self.view == "user" and self.current_user:
            left_plain = f" ‹ 返回 │ {truncate_display(self.current_user.username, 16)} (UID {self.current_user.uid}) "
        elif self.view == "points":
            left_plain = " ‹ 返回 │ 烧饼明细 "
        elif self.view == "status":
            left_plain = " ‹ 返回 │ 账号状态与个人详情 "
        elif self.view == "help":
            left_plain = " ‹ 返回 │ 帮助与快捷键 "
        elif self.view == "list" and self.special_mode == "bookmarked":
            left_plain = " ‹ 返回 │ ★ 我的收藏 "
        elif self.view == "list" and self.special_mode == "following":
            left_plain = " ‹ 返回 │ 关注动态 "
        elif self.view == "list" and self.special_mode == "search":
            left_plain = f" ‹ 返回 │ 搜索：{truncate_display(self.search_keyword, 16)} "
        elif self.view != "list":
            left_plain = " ‹ 返回 │ 烧饼论坛 sb.sb "
        else:
            left_plain = " 烧饼论坛 sb.sb "

        with self._bg_lock:
            st = self.login_status
            u_n = self.unread_notifications
            u_m = self.unread_messages
            u_inf = self.update_info

        right_items: list[tuple[str, str, Any]] = []  # (styled_text, action, payload)
        if u_inf and u_inf.has_update:
            right_items.append((f"{t.yellow}[有更新]{RESET}", "cmd", "/update"))
        if st.logged_in and st.me:
            me = st.me
            lv_s = f"Lv.{me.level}" if me.level is not None else ""
            pts_s = f"{me.points}饼" if me.points is not None else ""
            right_items.append((f"{t.green}{BOLD}{me.username}{RESET} {t.accent}{lv_s}{RESET} {t.yellow}{pts_s}{RESET}", "cmd", "/status"))
            notif_lbl = f"{t.red}{BOLD}🔔{u_n}未读{RESET}" if u_n > 0 else f"{t.muted}🔔通知{RESET}"
            right_items.append((notif_lbl, "notify", "all"))
            dm_lbl = f"{t.magenta}{BOLD}💬{u_m}私信{RESET}" if (u_m or 0) > 0 else f"{t.muted}💬私信{RESET}"
            right_items.append((dm_lbl, "notify", "dm"))
        else:
            right_items.append((f"{t.yellow}[点击登录 /login]{RESET}", "cmd", "/login"))

        sep_str = f" {t.divider}│{RESET} "
        right_str = sep_str.join(p[0] for p in right_items)
        right_w = visible_width(right_str)
        inner_w = max(10, cols - 2)
        max_left_w = max(12, inner_w - right_w - 4)
        if display_width(left_plain) > max_left_w:
            left_plain = truncate_display(left_plain, max_left_w)
        left_w = display_width(left_plain)
        dash_len = max(1, inner_w - left_w - right_w - 2)

        top_bar = (
            f"{t.accent}╭{BOLD}{left_plain}{RESET}"
            f"{t.accent}{'─' * dash_len} "
            f"{right_str}{t.accent} ╮{RESET}"
        )
        frame.append(top_bar)
        self._click_regions.append(_ClickRegion(1, 1, 1 + left_w, "header_back"))
        r_col = 1 + left_w + dash_len + 2
        for styled_txt, act, pld in right_items:
            w_item = visible_width(styled_txt)
            self._click_regions.append(_ClickRegion(1, r_col, r_col + max(1, w_item) - 1, act, pld))
            r_col += w_item + 3

        # Row 2: Clickable Tab bar (list view) or Clickable Action Toolbar (other views)
        if self.view == "list":
            sort_btn = f"[{sort_label(self.sort_by)}]"
            prev_btn = "[‹上页]" if self.list_page_idx > 0 else ""
            total_pages = self._list_total_pages()
            page_btn = f"[{self._list_page_label()}]" if (total_pages > 1 or self.list_page_idx > 0 or self.list_next_cursor) else ""
            next_btn = "[下页›]" if self.list_next_cursor else ""
            right_ctrl_items: list[tuple[str, str, Any]] = [(f"{t.accent}{sort_btn}{RESET}", "cmd", "/sort")]
            if prev_btn:
                right_ctrl_items.append((f"{t.blue}{prev_btn}{RESET}", "cmd", "/prev"))
            if page_btn:
                right_ctrl_items.append((f"{t.muted}{page_btn}{RESET}", "popup", "/page"))
            if next_btn:
                right_ctrl_items.append((f"{t.blue}{next_btn}{RESET}", "cmd", "/next"))
            right_ctrl_str = " ".join(x[0] for x in right_ctrl_items) + " "
            right_ctrl_w = visible_width(right_ctrl_str)
            max_tab_col = max(20, cols - right_ctrl_w - 2)

            tab_line = " "
            cur_col = 2
            for idx, tab in enumerate(TUI_TABS):
                lbl = f" {tab.label} "
                lw = display_width(lbl)
                if cur_col + lw > max_tab_col:
                    break
                if idx == self.tab_idx and not self.special_mode:
                    tab_line += f"{t.tab_active}{lbl}{RESET}"
                else:
                    tab_line += f"{t.muted}{lbl}{RESET}"
                self._click_regions.append(_ClickRegion(2, cur_col, cur_col + lw - 1, "tab", idx))
                cur_col += lw

            pad_mid = max(1, cols - visible_width(tab_line) - right_ctrl_w)
            frame.append(f"{tab_line}{' ' * pad_mid}{right_ctrl_str}")
            rc_col = visible_width(tab_line) + pad_mid + 1
            for styled_txt, act, pld in right_ctrl_items:
                w_it = visible_width(styled_txt)
                self._click_regions.append(_ClickRegion(2, rc_col, rc_col + max(1, w_it) - 1, act, pld))
                rc_col += w_it + 1
        elif self.view == "post" and self.current_topic:
            vote = self.current_topic.my_vote
            vote_label = "👍已支持" if vote > 0 else "👎已反对" if vote < 0 else "👍支持"
            btns: list[tuple[str, str, Any]] = [
                (f"{t.tab_active if self.post_only_op else t.muted}[只看楼主]{RESET}", "cmd", "/op"),
                (f"{t.accent}[布局:{self.post_layout}]{RESET}", "cmd", "/layout"),
                (f"{t.accent}[顺序:{'倒' if self.post_order == 'desc' else '正'}]{RESET}", "cmd", "/order"),
                (f"{t.muted if vote else t.green}[{vote_label}]{RESET}", "cmd", "/vote up"),
                (f"{t.yellow}[{'★已藏' if self.current_topic.bookmarked else '☆收藏'}]{RESET}", "cmd", "/bookmark"),
            ]
            if self.post_page_idx > 0:
                btns.append((f"{t.blue}[‹上页]{RESET}", "cmd", "/prev"))
            if self.current_topic.next_cursor:
                btns.append((f"{t.blue}[下页›]{RESET}", "cmd", "/next"))
            bar = " "
            c_pos = 2
            for styled_txt, act, pld in btns:
                w_it = visible_width(styled_txt)
                if c_pos + w_it >= cols:
                    break
                bar += styled_txt + " "
                self._click_regions.append(_ClickRegion(2, c_pos, c_pos + max(1, w_it) - 1, act, pld))
                c_pos += w_it + 1
            bar += f"{t.muted}· 滚轮滚动 · 点楼层回复 · 右键返回{RESET}"
            frame.append(bar)
        elif self.view == "image_viewer":
            img = self._viewer_images[self._viewer_idx] if (0 <= self._viewer_idx < len(self._viewer_images)) else None
            btns = []
            if self._viewer_idx > 0:
                btns.append((f"{t.blue}[‹上一张]{RESET}", "img_prev", None))
            if self._viewer_idx + 1 < len(self._viewer_images):
                btns.append((f"{t.blue}[下一张›]{RESET}", "img_next", None))
            bar = " "
            c_pos = 2
            for styled_txt, act, pld in btns:
                w_it = visible_width(styled_txt)
                bar += styled_txt + " "
                self._click_regions.append(_ClickRegion(2, c_pos, c_pos + max(1, w_it) - 1, act, pld))
                c_pos += w_it + 1
            if img:
                lbl_s = f"图片 {self._viewer_idx + 1}/{len(self._viewer_images)} · {img.label()} · ←/→ 切换 · Esc/右键 返回"
                bar += f"{t.muted}{truncate_display(lbl_s, max(10, cols - c_pos - 2))}{RESET}"
            frame.append(bar)
        elif self.view == "notify":
            btns = [
                (f"{t.green}[✓全部已读]{RESET}", "cmd", "/notify read"),
                (f"{t.accent}[刷新]{RESET}", "cmd", "/refresh"),
            ]
            bar = " "
            c_pos = 2
            for styled_txt, act, pld in btns:
                w_it = visible_width(styled_txt)
                bar += styled_txt + " "
                self._click_regions.append(_ClickRegion(2, c_pos, c_pos + max(1, w_it) - 1, act, pld))
                c_pos += w_it + 1
            bar += f"{t.muted}· 点击标签切换分类 · 双击打开 · 右键返回{RESET}"
            frame.append(bar)
        elif self.view == "status":
            if st.logged_in and st.me:
                btns = [
                    (f"{t.accent}[刷新]{RESET}", "cmd", "/refresh"),
                    (f"{t.blue}[我的主页]{RESET}", "cmd", "/user"),
                    (f"{t.yellow}[烧饼明细]{RESET}", "cmd", "/points"),
                    (f"{t.green}[我的收藏]{RESET}", "cmd", "/bookmarks"),
                    (f"{t.magenta}[关注动态]{RESET}", "cmd", "/following"),
                    (f"{t.accent}[通知中心]{RESET}", "notify", "all"),
                ]
            else:
                btns = [
                    (f"{t.green}[立即登录]{RESET}", "cmd", "/login"),
                    (f"{t.accent}[刷新]{RESET}", "cmd", "/refresh"),
                ]
            bar = " "
            c_pos = 2
            for styled_txt, act, pld in btns:
                w_it = visible_width(styled_txt)
                if c_pos + w_it >= cols:
                    break
                bar += styled_txt + " "
                self._click_regions.append(_ClickRegion(2, c_pos, c_pos + max(1, w_it) - 1, act, pld))
                c_pos += w_it + 1
            bar += f"{t.muted}· 滚轮/↑↓ 滚动 · 右键/Esc 返回{RESET}"
            frame.append(bar)
        else:
            ctx_map = {
                "floor": "楼中楼展开 · 滚轮/↑↓ 滚动 · 右键/Esc 返回",
                "user": "用户主页 · 点击[主题/回帖]切换 · 右键/Esc 返回",
                "dm": "私信对话 · 直接输入回车发送 · 滚轮滚动 · 右键/Esc 返回",
                "points": "烧饼明细 · 滚轮/↑↓ 滚动 · 右键/Esc 返回",
                "help": "帮助与快捷键 · 滚轮/↑↓ 滚动 · 右键/Esc 返回",
            }
            ctx = truncate_display(ctx_map.get(self.view, ""), max(10, cols - 4))
            frame.append(f" {t.muted}{ctx}{RESET}")

        # Row 3: Top divider
        frame.append(f"{t.divider}{'─' * cols}{RESET}")

        # Slash popup sizing
        popup_cmds = filter_slash_commands(self.input_buf) if self.input_buf.startswith("/") else []
        popup_rows = min(8, len(popup_cmds)) if popup_cmds else 0
        if popup_cmds:
            self.popup_sel = max(0, min(self.popup_sel, len(popup_cmds) - 1))

        # Body area: rows 4 .. rows - 5 - popup_rows
        footer_rows = 5  # status line + 3-row input box + footer hint
        body_height = max(4, rows - 3 - footer_rows - popup_rows)

        body_lines = self._render_body_lines(cols, body_height)
        for i in range(body_height):
            frame.append(body_lines[i] if i < len(body_lines) else "")

        # Optional slash command popup menu
        if popup_rows > 0:
            start_p = max(0, self.popup_sel - popup_rows + 1)
            visible_p = popup_cmds[start_p : start_p + popup_rows]
            base_row = 4 + body_height
            for i, sc in enumerate(visible_p):
                real_idx = start_p + i
                row_num = base_row + i
                usage_s = pad_display(sc.usage, min(32, max(18, cols // 3)))
                desc_s = truncate_display(sc.desc, max(12, cols - display_width(usage_s) - 6))
                if real_idx == self.popup_sel:
                    pad_tail = " " * max(0, cols - display_width(usage_s) - display_width(desc_s) - 5)
                    line = f"{t.popup_sel} ▸ {usage_s}  {desc_s}{pad_tail}{RESET}"
                else:
                    line = f"{t.popup_bg}   {t.yellow}{usage_s}{RESET}{t.popup_bg}  {t.muted}{desc_s}{RESET}"
                frame.append(line)
                self._click_regions.append(_ClickRegion(row_num, 1, cols, "popup", sc.cmd))

        # Status line (with icon + scroll/page indicator on right)
        frame.append(self._render_status_line(cols, body_height))

        # 3-row rounded input box (NodeSeek-CLI style)
        input_box_lines, cursor_col = self._render_input_box(cols)
        input_mid_row = len(frame) + 2  # 1-based row of the middle input line
        frame.extend(input_box_lines)

        # Bottom shortcut hint line
        frame.append(self._render_footer_hint(cols))

        # Assemble screen with absolute row addressing so raw-mode tty never staircases
        buf: list[str] = ["\x1b[?2026h\x1b[?25l\x1b[?7l"]
        if self._clear_graphics_next_frame or self._had_graphics_last_frame:
            if self._effective_image_protocol() == "kitty":
                buf.append(clear_kitty_images())
            if self._clear_graphics_next_frame:
                buf.append("\x1b[2J")
            self._clear_graphics_next_frame = False
        for row_idx in range(1, rows + 1):
            line_txt = frame[row_idx - 1] if row_idx - 1 < len(frame) else ""
            if "\n" in line_txt or "\r" in line_txt:
                line_txt = line_txt.replace("\r", "").replace("\n", " ")
            buf.append(f"\x1b[{row_idx};1H{line_txt}{RESET}\x1b[K")

        cursor_row = min(rows, max(1, input_mid_row))
        cursor_col = min(cols, max(1, cursor_col))
        # End DECSET 2026 BEFORE emitting native terminal graphics (required by iTerm2/Kitty/Sixel!)
        buf.append("\x1b[?7h\x1b[?2026l")
        for g_row, g_col, g_payload in self._frame_graphics:
            buf.append(f"\x1b[{g_row};{g_col}H{g_payload}")
        buf.append(f"\x1b[{cursor_row};{cursor_col}H\x1b[?25h")

        sys.stdout.write("".join(buf))
        sys.stdout.flush()
        self._had_graphics_last_frame = bool(self._frame_graphics)

    def _render_status_line(self, cols: int, body_height: int) -> str:
        t = self.theme
        icon_map = {
            "ok": (t.green, "✓"),
            "warn": (t.yellow, "▲"),
            "err": (t.red, "✗"),
            "info": (t.muted, "•"),
        }
        color, icon = icon_map.get(self.status_level, (t.muted, "•"))
        extra_right = ""
        if self.view == "post" and self.current_topic is not None and self._post_lines_cache:
            total = len(self._post_lines_cache)
            max_sc = max(1, total - body_height)
            pct = 100 if total <= body_height else int(min(100, (self.post_scroll / max_sc) * 100))
            op_prefix = "只看楼主  " if self.post_only_op else ""
            extra_right = f"{op_prefix}滚动 {pct}%  第 {self.post_page_idx + 1} 页"
        elif self.view == "list" and self.topics:
            extra_right = f"第 {self._list_page_label()} 页 · {self.list_sel + 1}/{len(self.topics)}"
        elif self.view == "image_viewer" and self._viewer_images:
            extra_right = f"图片 {self._viewer_idx + 1}/{len(self._viewer_images)}"

        right_w = display_width(extra_right)
        left_avail = max(12, cols - right_w - 4)
        left_txt = truncate_display(f" {icon} {self.status_msg}", left_avail)
        pad = max(1, cols - display_width(left_txt) - right_w - 1)
        return f"{color}{left_txt}{RESET}{' ' * pad}{t.muted}{extra_right}{RESET}"

    def _render_input_box(self, cols: int) -> tuple[list[str], int]:
        t = self.theme
        inner_w = max(16, cols - 2)
        if self.awaiting_login_paste:
            title = " 粘贴 Cookie 或 Copy as cURL 后回车保存 "
            right_tag = " [Esc 取消] "
            placeholder = "直接粘贴浏览器 Copy as cURL (bash) 或 Cookie 命令..."
        elif self.view == "post":
            has_imgs = self.current_topic is not None and bool(self.current_topic.images)
            title = " 输入回复直接回车发送，或输入 / 命令 "
            right_tag = " [Tab 选楼层 · /img 看图 · ←→ 翻页] " if has_imgs else " [Tab 选楼层 · ←→ 翻页] "
            placeholder = (
                "说点什么...（或输入 /op /floor /page 2 /last /img /back）"
                if has_imgs
                else "说点什么...（或输入 /op /floor /page 2 /last /vote /back）"
            )
        elif self.view == "dm":
            if self.current_dm and (self.current_dm.blocked or not self.current_dm.can_send):
                title = " 私信对话（当前只读） "
                right_tag = " [↑↓ 滚动 · Esc 返回] "
                placeholder = "当前会话无法发送新消息，输入 / 命令或按 Esc 返回..."
            else:
                title = " 输入私信内容直接回车发送，或输入 / 命令 "
                right_tag = " [↑↓ 滚动 · Esc 返回] "
                placeholder = "输入要发送的私信内容..."
        elif self.view == "notify":
            bell_s = "开" if self.cfg.notify_bell else "关"
            title = f" 通知中心（响铃提醒:{bell_s} · /notify bell 切换） "
            right_tag = " [←→ 切分类 · Enter 打开 · /notify read 已读] "
            placeholder = "Enter 打开帖子/私信 · /notify read 全部已读 · 输入 / 命令..."
        elif self.view == "image_viewer":
            title = " 原生高清图片预览 "
            right_tag = " [←→ 切图 · Esc/右键 返回] "
            placeholder = "按 ←/→ 切换图片，输入 /img kitty|iterm2|sixel 切换协议，Esc 返回帖子..."
        elif self.view == "status":
            title = " 账号状态与个人详情（↑↓/滚轮 滚动） "
            right_tag = " [Ctrl+R 刷新 · /points 明细 · Esc 返回] "
            placeholder = "输入 / 命令（如 /points /bookmarks /following /notify /logout），或 Esc 返回..."
        elif self.view == "points":
            title = " 烧饼明细（↑↓/滚轮 滚动） "
            right_tag = " [Ctrl+R 刷新 · /status 详情 · Esc 返回] "
            placeholder = "按 ↑↓ / 滚轮 查看烧饼收支流水，或输入 / 命令..."
        elif self.view == "user":
            title = " 用户主页（←→ 切换主题/回帖） "
            right_tag = " [←→ 切标签 · 点击打开 · Esc 返回] "
            placeholder = "点击主题/回帖打开 · /dm <UID> 发私信 · 输入 / 命令..."
        elif self.view == "floor":
            title = " 楼中楼展开（↑↓/滚轮 滚动） "
            right_tag = " [↑↓ 滚动 · Esc 返回帖子] "
            placeholder = "按 ↑↓ / 滚轮 浏览楼中楼，或输入 / 命令、Esc 返回..."
        elif self.view == "help":
            title = " 帮助说明（↑↓/滚轮 滚动） "
            right_tag = " [↑↓ 滚动 · Esc 返回] "
            placeholder = "按 ↑↓ / 滚轮 滑动查看全部命令，或直接输入 / 命令..."
        elif self.special_mode:
            mode_lbl = {
                "bookmarked": "我的收藏",
                "following": "关注动态",
                "search": f"搜索「{truncate_display(self.search_keyword, 12)}」",
            }.get(self.special_mode, self.special_mode)
            title = f" {mode_lbl}（↑↓ 选帖 · Enter 打开） "
            right_tag = " [Esc/右键 返回首页 · ←→ 切版块] "
            placeholder = "按 Enter 打开选中帖子，按 Esc / 右键 / 点左上角返回首页..."
        else:
            title = " 输入 / 命令，或直接输入关键词搜索 "
            right_tag = " [↑↓ 选帖 · ←→ 切版块] "
            placeholder = "输入 / 查看命令菜单，或按 Enter 打开当前选中帖子..."

        title_w = display_width(title)
        tag_w = display_width(right_tag)
        if title_w + tag_w + 3 > inner_w:
            right_tag = ""
            tag_w = 0
        if title_w + 3 > inner_w:
            title = truncate_display(title, max(8, inner_w - 3))
            title_w = display_width(title)
        dash_len = max(1, inner_w - title_w - tag_w - 1)
        border_color = t.yellow if self.awaiting_login_paste else t.accent
        top = (
            f"{border_color}╭─{BOLD}{title}{RESET}{border_color}{'─' * dash_len}"
            f"{t.muted}{right_tag}{border_color}╮{RESET}"
        )

        prompt_str = " › "
        prompt_w = display_width(prompt_str)
        text_box_w = max(8, inner_w - prompt_w - 1)

        if not self.input_buf:
            shown = f"{t.muted}{pad_display(placeholder, text_box_w)}{RESET}"
            cursor_col = 1 + prompt_w + 1
        elif self.awaiting_login_paste or re.match(r"\s*/login\s", self.input_buf, re.I):
            shown = f"{t.muted}{pad_display('********', text_box_w)}{RESET}"
            cursor_col = 1 + prompt_w + 9
        else:
            prefix = self.input_buf[: self.input_cursor]
            prefix_w = display_width(prefix)
            start_idx = 0
            if prefix_w > text_box_w - 1:
                acc = 0
                start_idx = self.input_cursor
                while start_idx > 0:
                    cw = char_width(self.input_buf[start_idx - 1])
                    if acc + cw > text_box_w - 2:
                        break
                    acc += cw
                    start_idx -= 1

            vis_chars: list[str] = []
            vis_w = 0
            for ch in self.input_buf[start_idx:]:
                cw = char_width(ch)
                if vis_w + cw > text_box_w:
                    break
                vis_chars.append(ch)
                vis_w += cw
            vis_text = "".join(vis_chars)
            pad_right = max(0, text_box_w - vis_w)
            vis_prefix_w = display_width(self.input_buf[start_idx : self.input_cursor])
            text_color = t.yellow if self.input_buf.startswith("/") else t.text
            shown = f"{text_color}{vis_text}{RESET}{' ' * pad_right}" if text_color else f"{vis_text}{' ' * pad_right}"
            cursor_col = 1 + prompt_w + vis_prefix_w + 1

        mid = f"{border_color}│{RESET}{t.accent}{BOLD}{prompt_str}{RESET}{shown} {border_color}│{RESET}"
        bot = f"{border_color}╰{'─' * inner_w}╯{RESET}"
        return [top, mid, bot], cursor_col

    def _render_footer_hint(self, cols: int) -> str:
        t = self.theme
        if self.awaiting_login_paste:
            hint = " 直接粘贴 Cookie 或 Copy as cURL  Enter 保存并验证  Esc 取消"
        elif self.view == "image_viewer":
            hint = " ←→ 切换图片  /img kitty|iterm2|sixel|auto|none 切协议  Esc/右键 返回帖子"
        elif self.view == "post":
            hint = " 点击图片预览  点击楼层/Tab @回复  ↑↓/滚轮 滚动  ←→ 翻页  Enter 发回复  Esc/右键 返回"
        elif self.view == "notify":
            hint = " 单击选中·双击/Enter 打开  ←→ 切分类  点击[✓全部已读]  Ctrl+R 刷新  Esc/右键 返回"
        elif self.view == "user":
            hint = " 点击主题/回帖打开  ←→ 切换主题↔回帖  ↑↓/滚轮 滚动  /dm <UID> 私信  Esc/右键 返回"
        elif self.view == "dm":
            hint = " ↑↓/滚轮 滚动对话  输入文字回车发送私信  Ctrl+R 刷新  Esc/右键 返回"
        elif self.view == "status":
            hint = " ↑↓/滚轮 滚动详情  点击顶部快捷按钮跳转  /points 烧饼明细  Ctrl+R 刷新  Esc/右键 返回"
        elif self.view == "points":
            hint = " ↑↓/滚轮 滚动流水  /status 个人详情  Ctrl+R 刷新  Esc/右键 返回"
        elif self.view == "floor":
            hint = " ↑↓/滚轮/PgUp/PgDn 滚动楼中楼  Esc/右键 返回帖子"
        elif self.view == "help":
            hint = " ↑↓/滚轮 滚动  / 命令菜单  Esc/右键 返回"
        else:
            hint = " 单击选帖·双击/Enter 打开  点击版块/排序/翻页  /status 个人详情  / 命令菜单  Ctrl+C 退出"
        return f"{t.muted}{truncate_display(hint, cols)}{RESET}"

    def _render_body_lines(self, cols: int, height: int) -> list[str]:
        t = self.theme
        if self.view == "list":
            return self._render_list_body(cols, height)
        if self.view == "post":
            all_lines = self._build_post_rendered_lines(cols)
            self._post_lines_cache = all_lines
            max_scroll = max(0, len(all_lines) - height)
            if self._pending_post_scroll_floor is not None:
                target_fl = self._pending_post_scroll_floor
                self._pending_post_scroll_floor = None
                found_idx: int | None = None
                for li, act_e in enumerate(self._post_line_actions):
                    if act_e and act_e[0] == "select_floor" and int(act_e[1][0]) == target_fl:
                        found_idx = li
                        break
                if found_idx is not None:
                    self.post_scroll = max(0, min(max_scroll, found_idx - max(0, height // 3)))
                    self._pending_post_scroll_bottom = False
            if self._pending_post_scroll_bottom:
                self._pending_post_scroll_bottom = False
                self.post_scroll = max_scroll
            self.post_scroll = max(0, min(self.post_scroll, max_scroll))
            visible = all_lines[self.post_scroll : self.post_scroll + height]
            for offset in range(len(visible)):
                line_idx = self.post_scroll + offset
                if 0 <= line_idx < len(self._post_line_actions):
                    act_entry = self._post_line_actions[line_idx]
                    if act_entry is not None:
                        self._click_regions.append(_ClickRegion(4 + offset, 1, cols, act_entry[0], act_entry[1]))
            # Schedule inline graphics for any image whose canvas fits inside the visible viewport
            view_end = self.post_scroll + height
            for start_idx, col_pos, enc in self._post_inline_slots:
                if start_idx >= self.post_scroll and (start_idx + enc.rows) <= view_end:
                    screen_row = 4 + (start_idx - self.post_scroll)
                    self._frame_graphics.append((screen_row, col_pos, enc.payload))
            return [rl.text for rl in visible]
        if self.view == "image_viewer":
            return self._render_image_viewer_body(cols, height)
        if self.view == "floor":
            return self._render_floor_body(cols, height)
        if self.view == "user":
            return self._render_user_body(cols, height)
        if self.view == "notify":
            return self._render_notify_body(cols, height)
        if self.view == "dm":
            return self._render_dm_body(cols, height)
        if self.view == "points":
            return self._render_points_body(cols, height)
        if self.view == "status":
            return self._render_status_body(cols, height)
        if self.view == "help":
            return self._render_help_body(cols, height)
        return [f" {t.muted}（空白视图）{RESET}"]

    def _render_list_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        if not self.topics:
            return [f" {t.muted}（暂无帖子，按 Ctrl+R 刷新或切换版块）{RESET}"]

        if self.list_sel >= len(self.topics):
            self.list_sel = max(0, len(self.topics) - 1)
        if self.list_sel < self.list_scroll:
            self.list_scroll = self.list_sel
        elif self.list_sel >= self.list_scroll + height:
            self.list_scroll = self.list_sel - height + 1

        idx_w = 3
        cat_w = 6
        stats_w = 10
        author_w = 12
        time_w = 8
        title_w = max(18, cols - idx_w - cat_w - stats_w - author_w - time_w - 11)

        out: list[str] = []
        for offset in range(height):
            idx = self.list_scroll + offset
            if idx >= len(self.topics):
                break
            item = self.topics[idx]
            row_num = 4 + offset
            self._click_regions.append(_ClickRegion(row_num, 1, cols, "topic", idx))
            if item.author.uid:
                auth_c1 = 1 + idx_w + 1 + cat_w + 1 + title_w + 1 + stats_w + 2
                auth_c2 = auth_c1 + author_w - 1
                self._click_regions.append(_ClickRegion(row_num, auth_c1, auth_c2, "open_user", item.author.uid))

            f_lbl = forum_short(item.forum_slug, item.forum_name)
            rel_t = format_relative_time(item.active_ts, item.created_at[:10])
            badges: list[str] = []
            if item.pinned or item.pinned_here:
                badges.append("[顶]")
            if item.featured:
                badges.append("[精]")
            if item.kind:
                badges.append(f"[{kind_label(item.kind)}]")
            if item.closed:
                badges.append("[锁]")
            title_txt = ((" ".join(badges) + " ") if badges else "") + item.title
            stats_txt = f"{format_count(item.reply_count) or '0'}/{format_count(item.view_count) or '0'}"

            is_sel = idx == self.list_sel
            if is_sel:
                plain_row = (
                    f"▸{pad_display(str(idx + 1), idx_w, 'right')} "
                    f"{pad_display(f'[{f_lbl}]', cat_w)} "
                    f"{pad_display(title_txt, title_w)} "
                    f"{pad_display(stats_txt, stats_w, 'right')} "
                    f"{pad_display(item.author.username, author_w)} "
                    f"{pad_display(rel_t, time_w, 'right')}"
                )
                out.append(f"{t.sel_bg}{BOLD}{truncate_display(plain_row, cols)}{RESET}")
            else:
                fc = t.forum_color(item.forum_slug)
                row = (
                    f" {t.muted}{pad_display(str(idx + 1), idx_w, 'right')}{RESET} "
                    f"{fc}{pad_display(f'[{f_lbl}]', cat_w)}{RESET} "
                    f"{t.text}{pad_display(title_txt, title_w)}{RESET} "
                    f"{t.muted}{pad_display(stats_txt, stats_w, 'right')}{RESET} "
                    f"{t.green}{pad_display(item.author.username, author_w)}{RESET} "
                    f"{t.muted}{pad_display(rel_t, time_w, 'right')}{RESET}"
                )
                out.append(row)
        return out

    def _render_image_viewer_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        if not self._viewer_images or not (0 <= self._viewer_idx < len(self._viewer_images)):
            return [f" {t.muted}（无图片）{RESET}"]
        img = self._viewer_images[self._viewer_idx]
        lines = [
            f" {t.accent}{BOLD}图片 [{img.index}] {img.label()}{RESET}  {t.muted}{img.floor}{RESET}",
            f" {t.blue}{truncate_display(img.url, cols - 4)}{RESET}",
        ]
        with self._bg_lock:
            enc = self._viewer_encoded
            err = self._viewer_error
            loading = self._viewer_loading
        if loading:
            lines.append("")
            lines.append(f"   {t.muted}⏳ 正在下载并解码图片...{RESET}")
        elif err:
            lines.append("")
            lines.append(f"   {t.yellow}{truncate_display(err, cols - 6)}{RESET}")
        elif enc is not None:
            # Place image starting at row 7 (body row 4 + 2 header lines + 1 spacer)
            self._frame_graphics.append((7, 3, enc.payload))
        return lines

    def _render_floor_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        box = self.current_floor_box
        if not box:
            return [f" {t.muted}（无楼中楼数据）{RESET}"]
        pal = self._md_palette()
        lines: list[str] = [
            f" {t.accent}{BOLD}第 #{self.current_floor_no} 楼的楼中楼（共 {box.total} 条）{RESET}",
            f" {t.divider}{'─' * max(20, cols - 2)}{RESET}",
        ]
        for r in box.replies:
            uid_s = f" {t.muted}(UID {r.author.uid}){RESET}" if r.author.uid else ""
            lv_s = f" {t.accent}Lv.{r.author.level}{RESET}" if r.author.level is not None else ""
            to_s = f" → {t.accent}{r.to_user.username}{RESET}" if r.to_user else ""
            op_s = f" {t.magenta}[楼主]{RESET}" if r.is_op else ""
            lit_s = f" {t.yellow}💡{r.light_count}{RESET}" if r.light_count else ""
            ts = format_relative_time(r.created_ts, r.created_at[:16])
            lines.append(f"  {t.magenta}{BOLD}#{r.no}{RESET} {t.green}{r.author.username}{RESET}{uid_s}{lv_s}{op_s}{to_s} {t.muted}{ts}{RESET}{lit_s}")
            for rl in render_markdown_lines(r.body_md or "", max(30, cols - 4), palette=pal, indent="    "):
                lines.append(rl.text)
        max_s = max(0, len(lines) - height)
        self.floor_scroll = max(0, min(self.floor_scroll, max_s))
        return lines[self.floor_scroll : self.floor_scroll + height]

    def _render_user_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        u = self.current_user
        if not u:
            return [f" {t.muted}（未加载用户）{RESET}"]
        lines: list[str] = []
        dot = f"{t.green}● 在线{RESET}" if u.online else f"{t.muted}○ 离线{RESET}"
        lv = f"Lv.{u.level} {u.level_name}".strip() if u.level is not None else ""
        lines.append(f" {t.accent}{BOLD}{u.username}{RESET} {t.muted}UID {u.uid}{RESET}  {t.yellow}{lv}{RESET}  {dot}")
        if u.bio:
            lines.append(f" {t.muted}简介: {truncate_display(u.bio, cols - 8)}{RESET}")
        if u.locked:
            lines.append(f" {t.yellow}该用户设置了个人主页仅登录用户可见。{RESET}")
        else:
            stats = f"主题 {u.topic_count} | 回帖 {u.reply_count} | 关注 {u.following_count} | 粉丝 {u.follower_count}"
            if u.points is not None:
                stats += f" | 烧饼 {u.points}"
            if u.growth is not None:
                stats += f" | 成长值 🚀{u.growth}"
            lines.append(f" {t.muted}{stats}{RESET}")
        t_txt = f" 主题({len(self.user_topics)}/{u.topic_count}) " if u.topic_count else f" 主题({len(self.user_topics)}) "
        r_txt = f" 回帖({len(self.user_replies)}/{u.reply_count}) " if u.reply_count else f" 回帖({len(self.user_replies)}) "
        t_lbl = f"{t.tab_active}{t_txt}{RESET}" if self.user_tab == "topics" else f"{t.muted}{t_txt}{RESET}"
        r_lbl = f"{t.tab_active}{r_txt}{RESET}" if self.user_tab == "replies" else f"{t.muted}{r_txt}{RESET}"
        cur_pg = (self.user_topics_page_idx + 1) if self.user_tab == "topics" else (self.user_replies_page_idx + 1)
        has_next = bool(self.user_topics_next_cursor if self.user_tab == "topics" else self.user_replies_next_cursor)
        pg_note = f"  {t.muted}第 {cur_pg} 页" + (" · /next 翻页" if has_next else "") + RESET
        tab_line_idx = len(lines)
        lines.append(f" {t_lbl}  {r_lbl}{pg_note}")
        lines.append(f" {t.divider}{'─' * max(20, cols - 2)}{RESET}")

        item_actions: dict[int, tuple[str, Any]] = {}
        pager_regions: list[tuple[int, int, int, str, Any]] = []
        if self.user_tab == "topics":
            for it in self.user_topics:
                ts = format_relative_time(it.active_ts, it.created_at[:10])
                item_actions[len(lines)] = ("open_topic", it.topic_id)
                lines.append(f"  {t.accent}[{forum_short(it.forum_slug, it.forum_name)}]{RESET} {truncate_display(it.title, cols - 26)} {t.muted}#{it.topic_id} {ts}{RESET}")
        else:
            for r in self.user_replies:
                ts = format_relative_time(r.created_ts, r.created_at[:16])
                item_actions[len(lines)] = ("open_topic_reply", (r.topic_id, r.no))
                lines.append(f"  {t.magenta}#{r.no}{RESET} {BOLD}{truncate_display(r.topic_title, cols - 24)}{RESET} {t.muted}(#{r.topic_id}) {ts}{RESET}")
                item_actions[len(lines)] = ("open_topic_reply", (r.topic_id, r.no))
                lines.append(f"    {t.muted}{truncate_display(' '.join(r.excerpt.splitlines()), cols - 6)}{RESET}")

        if cur_pg > 1 or has_next:
            lines.append("")
            pager_line_idx = len(lines)
            parts: list[str] = ["  "]
            col_pos = 3
            if cur_pg > 1:
                prev_btn = "[ ◀ 上一页 ]"
                parts.append(f"{t.accent}{prev_btn}{RESET}  ")
                pw = display_width(prev_btn)
                pager_regions.append((pager_line_idx, col_pos, col_pos + pw - 1, "user_prev", None))
                col_pos += pw + 2
            pg_mid = f"第 {cur_pg} 页"
            parts.append(f"{t.muted}{pg_mid}{RESET}")
            col_pos += display_width(pg_mid)
            if has_next:
                next_btn = "[ 下一页 ▶ ]"
                parts.append(f"  {t.accent}{next_btn}{RESET}")
                col_pos += 2
                nw = display_width(next_btn)
                pager_regions.append((pager_line_idx, col_pos, col_pos + nw - 1, "user_next", None))
            lines.append("".join(parts))

        max_s = max(0, len(lines) - height)
        self.user_scroll = max(0, min(self.user_scroll, max_s))
        # Register click regions for visible user tabs & topic/reply rows
        if self.user_scroll <= tab_line_idx < self.user_scroll + height:
            r_row = 4 + (tab_line_idx - self.user_scroll)
            tw = visible_width(t_lbl)
            rw = visible_width(r_lbl)
            self._click_regions.append(_ClickRegion(r_row, 2, 2 + tw - 1, "user_tab", "topics"))
            self._click_regions.append(_ClickRegion(r_row, 2 + tw + 2, 2 + tw + 2 + rw - 1, "user_tab", "replies"))
        for li, (act, pld) in item_actions.items():
            if self.user_scroll <= li < self.user_scroll + height:
                self._click_regions.append(_ClickRegion(4 + (li - self.user_scroll), 1, cols, act, pld))
        for li, c0, c1, act, pld in pager_regions:
            if self.user_scroll <= li < self.user_scroll + height:
                self._click_regions.append(_ClickRegion(4 + (li - self.user_scroll), c0, c1, act, pld))
        return lines[self.user_scroll : self.user_scroll + height]

    def _render_notify_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        tabs = [("all", "全部"), ("reply", "回复"), ("mention", "提及"), ("like", "支持"), ("light", "点亮"), ("points", "奖励"), ("system", "通知"), ("dm", "私信")]
        tab_bar = " "
        tc = 2
        for k, lbl in tabs:
            pill = f" {lbl} "
            pw = display_width(pill)
            if k == self.notify_tab:
                tab_bar += f"{t.tab_active}{pill}{RESET}"
            else:
                tab_bar += f"{t.muted}{pill}{RESET}"
            self._click_regions.append(_ClickRegion(4, tc, tc + pw - 1, "notify_tab", k))
            tc += pw
        lines: list[str] = [tab_bar, f" {t.divider}{'─' * max(20, cols - 2)}{RESET}"]

        avail = max(1, height - 2)
        if self.notify_tab == "dm":
            items = self.conversations
            if not items:
                lines.append(f"  {t.muted}（暂无私信会话，或未授权 api:messages 权限）{RESET}")
                return lines
            self.notify_sel = max(0, min(self.notify_sel, len(items) - 1))
            if self.notify_sel < self.notify_scroll:
                self.notify_scroll = self.notify_sel
            elif self.notify_sel >= self.notify_scroll + avail:
                self.notify_scroll = self.notify_sel - avail + 1
            for offset, i in enumerate(range(self.notify_scroll, min(len(items), self.notify_scroll + avail))):
                c = items[i]
                self._click_regions.append(_ClickRegion(6 + offset, 1, cols, "notify_item", i))
                who = c.other.username if c.other else "已注销"
                u_s = f"[{c.unread}未读] " if c.unread else ""
                prev = truncate_display(c.preview.replace("\n", " "), max(16, cols - 30))
                ts = format_relative_time(c.last_ts, c.last_at[:16])
                if i == self.notify_sel:
                    lines.append(f"{t.sel_bg}{BOLD} ▸ {u_s}{who}: {prev}  {ts}{RESET}")
                else:
                    lines.append(f"   {t.red}{u_s}{RESET}{t.green}{who}{RESET}: {prev}  {t.muted}{ts}{RESET}")
            return lines

        page = self.notify_page
        n_items = page.notifications if page else []
        if not n_items:
            lines.append(f"  {t.muted}（暂无通知）{RESET}")
            return lines
        self.notify_sel = max(0, min(self.notify_sel, len(n_items) - 1))
        if self.notify_sel < self.notify_scroll:
            self.notify_scroll = self.notify_sel
        elif self.notify_sel >= self.notify_scroll + avail:
            self.notify_scroll = self.notify_sel - avail + 1
        for offset, i in enumerate(range(self.notify_scroll, min(len(n_items), self.notify_scroll + avail))):
            n = n_items[i]
            self._click_regions.append(_ClickRegion(6 + offset, 1, cols, "notify_item", i))
            dot = "●" if not n.read else "○"
            who = n.sender.username if n.sender else "系统"
            summary = n.topic_title or " ".join((n.content_md or n.content).splitlines())
            summary = truncate_display(summary, max(16, cols - 32))
            ts = format_relative_time(n.created_ts, n.created_at[:16])
            if i == self.notify_sel:
                lines.append(f"{t.sel_bg}{BOLD} ▸ {dot} [{n.kind_label}] {who}: {summary}  {ts}{RESET}")
            else:
                d_col = t.red if not n.read else t.muted
                lines.append(f"   {d_col}{dot}{RESET} {t.yellow}[{n.kind_label}]{RESET} {t.green}{who}{RESET}: {summary}  {t.muted}{ts}{RESET}")
        return lines

    def _render_dm_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        th = self.current_dm
        if not th:
            return [f" {t.muted}（未选择会话）{RESET}"]
        pal = self._md_palette()
        who = th.other.username if th.other else "已注销用户"
        lines: list[str] = [
            f" {t.accent}{BOLD}与 {who} 的私信{RESET} {t.muted}({'在线' if th.online else '离线'} · 共 {th.total} 条){RESET}",
            f" {t.divider}{'─' * max(20, cols - 2)}{RESET}",
        ]
        if th.blocked:
            lines.append(f" {t.red}⚠ 双方存在拉黑关系，无法发送新消息。{RESET}")
        for m in th.messages:
            sender = f"{t.accent}{BOLD}我{RESET}" if m.from_me else f"{t.green}{BOLD}{who}{RESET}"
            ts = format_abs_time(m.created_ts, m.created_at[:16])
            lines.append(f"  {sender}  {t.muted}{ts}{RESET}")
            for rl in render_markdown_lines(m.content_md or m.content, max(30, cols - 6), palette=pal, indent="    "):
                lines.append(rl.text)
        max_s = max(0, len(lines) - height)
        self.dm_scroll = max(0, min(self.dm_scroll, max_s))
        return lines[self.dm_scroll : self.dm_scroll + height]

    def _render_points_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        p = self.points_page
        if not p:
            return [f" {t.muted}（暂无烧饼明细）{RESET}"]
        lines: list[str] = [
            f" {t.yellow}{BOLD}当前烧饼: {p.points}{RESET}   {t.accent}成长值: {p.growth}{RESET}   {t.muted}(共 {p.total} 条记录){RESET}",
            f" {t.divider}{'─' * max(20, cols - 2)}{RESET}",
        ]
        for e in p.entries:
            sp = f"+{e.points}" if e.points > 0 else str(e.points)
            col = t.green if e.points > 0 else (t.red if e.points < 0 else t.muted)
            ts = format_abs_time(e.created_ts, e.created_at[:16])
            note = f" · {e.note}" if e.note else ""
            lines.append(f"  {t.muted}{pad_display(ts, 16)}{RESET}  {col}{BOLD}{pad_display(sp, 6, 'right')} 饼{RESET}  {e.reason_label}{t.muted}{note} (余 {e.balance_points}){RESET}")
        max_s = max(0, len(lines) - height)
        self.points_scroll = max(0, min(self.points_scroll, max_s))
        return lines[self.points_scroll : self.points_scroll + height]

    def _render_status_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        thin = f"  {t.divider}{'─' * max(12, cols - 4)}{RESET}"
        with self._bg_lock:
            st = self.login_status
            u_n = self.unread_notifications
            u_m = self.unread_messages

        lines: list[str] = []
        auth_mode = self.cfg.auth_mode()
        auth_lbl = {
            "cookie": "浏览器 Cookie（完整站内权限）",
            "oidc": "OIDC API 令牌",
            "both": "浏览器 Cookie + OIDC API 令牌",
            "guest": "访客（未登录）",
        }.get(auth_mode, auth_mode)

        if not st.logged_in or not st.me:
            lines.append(f"  {t.yellow}{BOLD}当前为访客模式{RESET}")
            lines.append(thin)
            lines.append(f"    登录状态 : {t.yellow}{st.message or '未登录'}{RESET}")
            lines.append(f"    认证方式 : {t.muted}{auth_lbl}{RESET}")
            lines.append(f"    登录引导 : 输入 {t.accent}/login{RESET} 并粘贴浏览器 Copy as cURL (bash) 或 Cookie 即可登录")
            lines.append("")
        else:
            me = st.me
            prof = self.status_profile
            pts_page = self.status_points
            chk = self.status_checkin

            lv_num = me.level if me.level is not None else (prof.level if prof else None)
            lv_name = me.level_name or (prof.level_name if prof else "")
            lv_s = f"Lv.{lv_num} {lv_name}".strip() if lv_num is not None else ""
            vanity_s = f" {t.yellow}[靓号]{RESET}" if (me.uid_vanity or (prof and prof.uid_vanity)) else ""
            online_s = f"{t.green}● 在线{RESET}" if (me.online or (prof and prof.online)) else f"{t.muted}○ 离线{RESET}"

            lines.append(f"  {t.accent}{BOLD}账号概览{RESET}")
            lines.append(thin)
            lines.append(
                f"    用户     : {t.green}{BOLD}{me.username}{RESET}  {t.muted}UID {me.uid}{RESET}{vanity_s}  "
                f"{t.yellow}{BOLD}{lv_s}{RESET}  {online_s}"
            )
            eff_ck = self.cfg.effective_cookie()
            cred_hint = ""
            if eff_ck:
                sess_m = re.search(r"(__Host-bbs_session=[^;]+)", eff_ck)
                cred_raw = mask_cookie(sess_m.group(1) if sess_m else eff_ck)
                cred_hint = f" ({truncate_display(cred_raw, max(16, cols - 44))})"
            lines.append(f"    认证方式 : {t.accent}{auth_lbl}{RESET}{t.muted}{cred_hint}{RESET}")

            flags: list[str] = []
            flags.append(f"{t.green}邮箱已验证{RESET}" if me.email_verified else f"{t.yellow}邮箱未验证{RESET}")
            flags.append(f"{t.green}可正常发言{RESET}" if me.can_speak else f"{t.red}发言受限{RESET}")
            if me.in_debt:
                flags.append(f"{t.red}负债中{RESET}")
            if prof and prof.created_at:
                flags.append(f"{t.muted}注册于 {format_abs_time(prof.created_ts, prof.created_at[:10])}{RESET}")
            lines.append("    账号状态 : " + "  ·  ".join(flags))

            # Stats (prefer accurate UserProfile counts over sidebar combined count)
            t_cnt = prof.topic_count if prof is not None else me.topic_count
            r_cnt = prof.reply_count if prof is not None else me.reply_count
            fol_cnt = prof.following_count if prof is not None else me.following_count
            fan_cnt = prof.follower_count if prof is not None else me.follower_count
            stat_parts = [f"主题 {BOLD}{t_cnt}{RESET}"]
            if prof is not None or r_cnt:
                stat_parts.append(f"回帖 {BOLD}{r_cnt}{RESET}")
            if prof is not None or fol_cnt or fan_cnt:
                stat_parts.append(f"关注 {BOLD}{fol_cnt}{RESET} / 粉丝 {BOLD}{fan_cnt}{RESET}")
            if me.bookmark_topic_count:
                stat_parts.append(f"收藏 {BOLD}{me.bookmark_topic_count}{RESET}")
            n_col = t.red if u_n > 0 else t.muted
            m_col = t.magenta if (u_m or 0) > 0 else t.muted
            stat_parts.append(f"未读通知 {n_col}{BOLD}{u_n}{RESET}")
            if u_m is not None:
                stat_parts.append(f"未读私信 {m_col}{BOLD}{u_m}{RESET}")
            lines.append("    社区数据 : " + "   ".join(stat_parts))

            # Level progress bar from /points/
            if pts_page and (pts_page.level_progress_pct is not None or pts_page.level_progress_note):
                pct = pts_page.level_progress_pct
                bar_s = ""
                if pct is not None:
                    bar_w = 12
                    filled = min(bar_w, max(0, round(pct * bar_w / 100)))
                    bar_s = f"{t.accent}[{'█' * filled}{'░' * (bar_w - filled)}] {pct}%{RESET}  "
                note_s = pts_page.level_progress_note
                lines.append(f"    升级进度 : {bar_s}{t.muted}{note_s}{RESET}")

            bio = me.bio or (prof.bio if prof else "")
            if bio:
                lines.append(f"    个人简介 : {t.muted}{truncate_display(bio, max(20, cols - 16))}{RESET}")
            lines.append("")

            # Assets & Wallets
            lines.append(f"  {t.accent}{BOLD}资产与钱包{RESET}")
            lines.append(thin)
            cur_pts = pts_page.points if (pts_page and pts_page.points) else (me.points or 0)
            cur_grw = pts_page.growth if (pts_page and pts_page.growth) else (me.growth or 0)
            lines.append(
                f"    核心积分 : {t.yellow}{BOLD}{cur_pts} 烧饼{RESET}    "
                f"{t.accent}{BOLD}🚀 {cur_grw} 成长值{RESET}"
            )
            w = me.wallets or {}
            wallet_parts: list[str] = []
            if "dami" in w and w["dami"] is not None:
                wallet_parts.append(f"大米 {BOLD}{w['dami']}{RESET}")
            if "maodou" in w and w["maodou"] is not None:
                wallet_parts.append(f"毛豆 {BOLD}{w['maodou']}{RESET}")
            if "game_coins" in w and w["game_coins"] is not None:
                wallet_parts.append(f"游戏币 {BOLD}{w['game_coins']}{RESET}")
            mt = w.get("mantou")
            if isinstance(mt, dict):
                avail = mt.get("available", 0)
                frz = mt.get("frozen", 0)
                frz_s = f" (冻结 {frz})" if frz else ""
                wallet_parts.append(f"馒头 {BOLD}{avail}{RESET}{t.muted}{frz_s}{RESET}")
            if wallet_parts:
                lines.append("    扩展钱包 : " + "   ".join(wallet_parts))
            lines.append("")

            # Check-in & Today's growth progress
            lines.append(f"  {t.accent}{BOLD}每日签到与今日成长值{RESET}")
            lines.append(thin)
            checked = (chk.checked_today if chk is not None else me.checked_today)
            streak = (chk.streak if chk is not None else me.checkin_streak)
            if checked:
                stk_s = f"（已连续签到 {streak} 天）" if streak else ""
                lines.append(f"    今日签到 : {t.green}{BOLD}✓ 已签到{RESET}{t.muted}{stk_s}{RESET}")
            else:
                lines.append(
                    f"    今日签到 : {t.yellow}○ 今日未签到{RESET} "
                    f"{t.muted}（网页签到: {self.cfg.effective_base_url()}/checkin/）{RESET}"
                )

            if pts_page and pts_page.daily_growth_total:
                lines.append(f"    今日成长 : {t.accent}{BOLD}{pts_page.daily_growth_total}{RESET} {t.muted}（按 UTC 计日）{RESET}")
                for item in pts_page.daily_growth_items:
                    lbl = pad_display(str(item.get("label", "")), 10)
                    num = str(item.get("num", ""))
                    ipct = int(item.get("pct", 0) or 0)
                    bw = 8
                    fl = min(bw, max(0, round(ipct * bw / 100)))
                    bcol = t.green if ipct >= 100 else t.accent
                    bar = f"{bcol}[{'█' * fl}{'░' * (bw - fl)}]{RESET}"
                    lines.append(f"      {t.muted}{lbl}{RESET}  {bar}  {num}")
            lines.append("")

            # Recent points ledger
            if pts_page and pts_page.entries:
                shown_n = min(12, len(pts_page.entries))
                lines.append(f"  {t.accent}{BOLD}最近烧饼流水（最新 {shown_n} 条 · 输入 /points 查看完整明细）{RESET}")
                lines.append(thin)
                for e in pts_page.entries[:shown_n]:
                    sp = f"+{e.points}" if e.points > 0 else str(e.points)
                    col = t.green if e.points > 0 else (t.red if e.points < 0 else t.muted)
                    ts = format_abs_time(e.created_ts, e.created_at[:16])
                    note = f" · {e.note}" if e.note else ""
                    row_txt = (
                        f"    {t.muted}{pad_display(ts, 16)}{RESET}  "
                        f"{col}{BOLD}{pad_display(sp, 6, 'right')} 饼{RESET}  "
                        f"{e.reason_label}{t.muted}{note} (余 {e.balance_points}){RESET}"
                    )
                    lines.append(row_txt)
                lines.append("")

        # Client runtime info
        lines.append(f"  {t.accent}{BOLD}客户端环境{RESET}")
        lines.append(thin)
        proto = self._effective_image_protocol()
        pil_s = f"{t.green}Pillow 已就绪{RESET}" if has_pillow() else f"{t.yellow}未安装 Pillow{RESET}"
        lines.append(
            f"    版本/主题 : {BOLD}sb-cli v{__version__}{RESET}  ·  "
            f"主题 {self.theme.name} ({self.cfg.effective_theme()})  ·  "
            f"图片 {protocol_display_name(proto)} ({pil_s})"
        )

        max_s = max(0, len(lines) - height)
        self.status_scroll = max(0, min(self.status_scroll, max_s))
        return lines[self.status_scroll : self.status_scroll + height]

    def _render_help_body(self, cols: int, height: int) -> list[str]:
        t = self.theme
        lines = [
            f" {t.accent}{BOLD}烧饼论坛 sb-cli 快捷键与命令帮助{RESET}",
            f" {t.divider}{'─' * max(20, cols - 2)}{RESET}",
            f"  {t.yellow}↑ / ↓ / 滚轮{RESET}  选择帖子或滚动页面（命令菜单上下选择）",
            f"  {t.yellow}← / →{RESET}         首页切版块 / 帖子页翻页 / 通知与用户页切标签",
            f"  {t.yellow}PgUp / PgDn{RESET}   翻页或大步滚动",
            f"  {t.yellow}Enter{RESET}         首页打开选中帖（有输入则搜索）；帖子/私信页直接发送",
            f"  {t.yellow}Tab{RESET}           斜杠命令补全；帖子页循环选楼层填入 `@作者 #楼层 `",
            f"  {t.yellow}Esc{RESET}           清空输入 / 返回上一级页面",
            f"  {t.yellow}Ctrl+R{RESET}        刷新当前页面",
            f"  {t.yellow}Ctrl+C / Ctrl+D{RESET} 退出",
            "",
            f" {t.accent}{BOLD}斜杠命令列表{RESET}",
        ]
        for sc in SLASH_COMMANDS:
            lines.append(f"  {t.yellow}{pad_display(sc.usage, 30)}{RESET}  {t.muted}{sc.desc}{RESET}")
        max_s = max(0, len(lines) - height)
        self.help_scroll = max(0, min(self.help_scroll, max_s))
        return lines[self.help_scroll : self.help_scroll + height]

    # ── Input & Key Handling ─────────────────────────────────────

    def _handle_event(self, kind: str, payload: Any) -> None:
        if kind == "osc":
            text_p = str(payload)
            if self.cfg.effective_theme() == "auto":
                bg = parse_osc11_theme(text_p)
                if bg and bg != self._detected_bg:
                    self._detected_bg = bg
                    self._apply_theme("auto")
            probed = parse_image_probe_reply(text_p)
            if probed and probed != self._probed_image_protocol:
                self._probed_image_protocol = probed
                if self.view == "post" and self.current_topic:
                    self._prefetch_post_inline_images(self.current_topic)
                elif self.view == "image_viewer":
                    self._load_viewer_image_async()
            return
        if kind == "da1":
            probed = parse_image_probe_reply(str(payload))
            if probed and self._probed_image_protocol is None:
                self._probed_image_protocol = probed
                if self.view == "post" and self.current_topic:
                    self._prefetch_post_inline_images(self.current_topic)
                elif self.view == "image_viewer":
                    self._load_viewer_image_async()
            return
        if kind == "mouse_click":
            col, row = payload
            self._handle_mouse_click(int(col), int(row))
            return
        if kind == "mouse_right_click":
            if self.view != "list" or self.special_mode:
                self._go_back()
            else:
                self._execute_slash("/refresh")
            return
        if kind == "paste":
            text = re.sub(r"\\\r?\n", " ", str(payload))
            text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
            if text:
                self.input_buf = self.input_buf[: self.input_cursor] + text + self.input_buf[self.input_cursor :]
                self.input_cursor += len(text)
                self.popup_sel = 0
            return
        if kind == "char":
            ch = str(payload)
            if ch and ord(ch[0]) >= 32:
                self.input_buf = self.input_buf[: self.input_cursor] + ch + self.input_buf[self.input_cursor :]
                self.input_cursor += len(ch)
                self.popup_sel = 0
            return
        if kind == "key":
            self._handle_key(str(payload))

    def _handle_key(self, key: str) -> None:
        popup_cmds = filter_slash_commands(self.input_buf) if self.input_buf.startswith("/") else []

        if key in ("CTRL_C", "CTRL_D"):
            self.running = False
            return
        if key == "CTRL_R":
            self._execute_slash("/refresh")
            return
        if key == "CTRL_U":
            self.input_buf = ""
            self.input_cursor = 0
            self.popup_sel = 0
            return
        if key == "HOME":
            self.input_cursor = 0
            return
        if key == "END":
            self.input_cursor = len(self.input_buf)
            return
        if key == "DELETE":
            if self.input_cursor < len(self.input_buf):
                self.input_buf = self.input_buf[: self.input_cursor] + self.input_buf[self.input_cursor + 1 :]
                self.popup_sel = 0
            return
        if key == "ESC":
            if self.awaiting_login_paste:
                self.awaiting_login_paste = False
                self.input_buf = ""
                self.input_cursor = 0
                self.set_status("已取消登录导入。", "info")
                return
            if self.input_buf:
                self.input_buf = ""
                self.input_cursor = 0
                self.popup_sel = 0
            elif self.view != "list" or self.special_mode:
                self._go_back()
            return
        if key == "TAB":
            if popup_cmds:
                chosen = popup_cmds[self.popup_sel % len(popup_cmds)].cmd
                self.input_buf = chosen + " "
                self.input_cursor = len(self.input_buf)
                self.popup_sel = 0
                return
            if self.view == "post" and self.current_topic and self.current_topic.replies:
                floors = self.current_topic.replies
                self.post_tab_floor_idx = (self.post_tab_floor_idx + 1) % len(floors)
                fl = floors[self.post_tab_floor_idx]
                self.input_buf = f"@{fl.author.username} #{fl.no} "
                self.input_cursor = len(self.input_buf)
                self.set_status(f"已选中 #{fl.no} ({fl.author.username})，继续输入回复内容按 Enter 发送", "info")
            return
        if key == "ENTER":
            if popup_cmds and self.input_buf.strip() == "/":
                chosen = popup_cmds[self.popup_sel % len(popup_cmds)].cmd
                self.input_buf = chosen + " "
                self.input_cursor = len(self.input_buf)
                return
            raw = self.input_buf
            self.input_buf = ""
            self.input_cursor = 0
            self.popup_sel = 0
            self.execute_input(raw)
            return
        if key == "BACKSPACE":
            if self.input_cursor > 0:
                self.input_buf = self.input_buf[: self.input_cursor - 1] + self.input_buf[self.input_cursor :]
                self.input_cursor -= 1
                self.popup_sel = 0
            return
        if key in ("UP", "WHEEL_UP"):
            step = 3 if key == "WHEEL_UP" else 1
            if popup_cmds and key == "UP":
                self.popup_sel = (self.popup_sel - 1) % len(popup_cmds)
            elif self.view == "list":
                self.list_sel = max(0, self.list_sel - step)
            elif self.view == "post":
                self.post_scroll = max(0, self.post_scroll - 3)
            elif self.view == "floor":
                self.floor_scroll = max(0, self.floor_scroll - 3)
            elif self.view == "user":
                self.user_scroll = max(0, self.user_scroll - 3)
            elif self.view == "notify":
                self.notify_sel = max(0, self.notify_sel - step)
            elif self.view == "dm":
                self.dm_scroll = max(0, self.dm_scroll - 3)
            elif self.view == "points":
                self.points_scroll = max(0, self.points_scroll - 3)
            elif self.view == "status":
                self.status_scroll = max(0, self.status_scroll - 3)
            elif self.view == "help":
                self.help_scroll = max(0, self.help_scroll - 3)
            return
        if key in ("DOWN", "WHEEL_DOWN"):
            step = 3 if key == "WHEEL_DOWN" else 1
            if popup_cmds and key == "DOWN":
                self.popup_sel = (self.popup_sel + 1) % len(popup_cmds)
            elif self.view == "list":
                if self.topics:
                    self.list_sel = min(len(self.topics) - 1, self.list_sel + step)
            elif self.view == "post":
                self.post_scroll += 3
            elif self.view == "floor":
                self.floor_scroll += 3
            elif self.view == "user":
                self.user_scroll += 3
            elif self.view == "notify":
                self.notify_sel += step
            elif self.view == "dm":
                self.dm_scroll += 3
            elif self.view == "points":
                self.points_scroll += 3
            elif self.view == "status":
                self.status_scroll += 3
            elif self.view == "help":
                self.help_scroll += 3
            return
        if key == "WHEEL_LEFT":
            if self.view == "list":
                self._select_tab(self.tab_idx - 1)
            elif self.view == "post":
                self._page_prev()
            return
        if key == "WHEEL_RIGHT":
            if self.view == "list":
                self._select_tab(self.tab_idx + 1)
            elif self.view == "post":
                self._page_next()
            return
        if key == "LEFT":
            if self.input_buf:
                self.input_cursor = max(0, self.input_cursor - 1)
            elif self.view == "list":
                self._select_tab(self.tab_idx - 1)
            elif self.view == "post":
                self._page_prev()
            elif self.view == "image_viewer":
                if self._viewer_idx > 0:
                    self._viewer_idx -= 1
                    self._load_viewer_image_async()
            elif self.view == "user":
                self.user_tab = "topics" if self.user_tab == "replies" else "replies"
                self.user_scroll = 0
            elif self.view == "notify":
                order = ["all", "reply", "mention", "like", "light", "points", "system", "dm"]
                idx = order.index(self.notify_tab) if self.notify_tab in order else 0
                self.open_notifications(order[(idx - 1) % len(order)])
            return
        if key == "RIGHT":
            if self.input_buf:
                self.input_cursor = min(len(self.input_buf), self.input_cursor + 1)
            elif self.view == "list":
                self._select_tab(self.tab_idx + 1)
            elif self.view == "post":
                self._page_next()
            elif self.view == "image_viewer":
                if self._viewer_idx + 1 < len(self._viewer_images):
                    self._viewer_idx += 1
                    self._load_viewer_image_async()
            elif self.view == "user":
                self.user_tab = "replies" if self.user_tab == "topics" else "topics"
                self.user_scroll = 0
            elif self.view == "notify":
                order = ["all", "reply", "mention", "like", "light", "points", "system", "dm"]
                idx = order.index(self.notify_tab) if self.notify_tab in order else 0
                self.open_notifications(order[(idx + 1) % len(order)])
            return
        if key == "PGDN":
            if self.view == "list":
                self._page_next()
            elif self.view == "post":
                self.post_scroll += 15
            elif self.view == "floor":
                self.floor_scroll += 15
            elif self.view == "user":
                self.user_scroll += 15
            elif self.view == "dm":
                self.dm_scroll += 15
            elif self.view == "status":
                self.status_scroll += 15
            return
        if key == "PGUP":
            if self.view == "list":
                self._page_prev()
            elif self.view == "post":
                self.post_scroll = max(0, self.post_scroll - 15)
            elif self.view == "floor":
                self.floor_scroll = max(0, self.floor_scroll - 15)
            elif self.view == "user":
                self.user_scroll = max(0, self.user_scroll - 15)
            elif self.view == "dm":
                self.dm_scroll = max(0, self.dm_scroll - 15)
            elif self.view == "status":
                self.status_scroll = max(0, self.status_scroll - 15)
            return

    def _handle_mouse_click(self, col: int, row: int) -> None:
        for reg in reversed(self._click_regions):
            if reg.row == row and reg.col_start <= col <= reg.col_end:
                act = reg.action
                pld = reg.payload
                if act == "header_back":
                    if self.view != "list" or self.special_mode:
                        self._go_back()
                    else:
                        self.load_topic_list(reset_pages=False, refresh=True)
                elif act == "cmd":
                    self._execute_slash(str(pld))
                elif act == "tab":
                    self._select_tab(int(pld))
                elif act == "topic":
                    idx = int(pld)
                    if 0 <= idx < len(self.topics):
                        now = time.monotonic()
                        prev_idx, prev_t = self._last_click_topic
                        was_sel = idx == self.list_sel
                        is_double = (idx == prev_idx) and (now - prev_t <= 0.6)
                        self.list_sel = idx
                        self._last_click_topic = (idx, now)
                        if was_sel or is_double:
                            self.open_topic(self.topics[idx].topic_id)
                        else:
                            t_title = truncate_display(self.topics[idx].title, 28)
                            self.set_status(f"已选中 #{idx + 1}《{t_title}》再次点击或按 Enter 打开", "info")
                elif act == "open_user":
                    self.open_user(int(pld))
                elif act == "open_topic":
                    self.open_topic(int(pld))
                elif act == "open_topic_reply":
                    tid, rno = pld
                    self.open_topic(int(tid), reply_no=int(rno))
                elif act == "open_floor":
                    self.open_floor_box(int(pld))
                elif act == "select_floor":
                    fl_no, uname = pld
                    self.input_buf = f"@{uname} #{fl_no} "
                    self.input_cursor = len(self.input_buf)
                    self.set_status(f"已选中 #{fl_no} ({uname})，直接输入回复内容按 Enter 发送", "info")
                elif act == "preview_image":
                    self._preview_image(str(pld))
                elif act == "img_prev":
                    if self._viewer_idx > 0:
                        self._viewer_idx -= 1
                        self._load_viewer_image_async()
                elif act == "img_next":
                    if self._viewer_idx + 1 < len(self._viewer_images):
                        self._viewer_idx += 1
                        self._load_viewer_image_async()
                elif act == "user_tab":
                    self.user_tab = str(pld)
                    self.user_scroll = 0
                elif act == "user_prev":
                    self._page_prev()
                elif act == "user_next":
                    self._page_next()
                elif act == "notify":
                    self.open_notifications(str(pld) if pld else "all")
                elif act == "notify_tab":
                    self.open_notifications(str(pld))
                elif act == "notify_item":
                    idx = int(pld)
                    now = time.monotonic()
                    prev_idx, prev_t = self._last_click_notify
                    was_sel = idx == self.notify_sel
                    is_double = (idx == prev_idx) and (now - prev_t <= 0.6)
                    self.notify_sel = idx
                    self._last_click_notify = (idx, now)
                    if was_sel or is_double:
                        self._activate_selected_notify()
                    else:
                        self.set_status("已选中通知/会话，再次点击或按 Enter 打开", "info")
                elif act == "popup":
                    self.input_buf = str(pld) + " "
                    self.input_cursor = len(self.input_buf)
                return

    # ── Raw Terminal Loop ────────────────────────────────────────

    def _enter_raw_mode(self) -> None:
        fd = sys.stdin.fileno()
        self._orig_termios = termios.tcgetattr(fd)
        tty.setraw(fd)
        # Alternate screen + bracketed paste + SGR mouse tracking + clear
        sys.stdout.write("\x1b[?1049h\x1b[?2004h\x1b[?1000h\x1b[?1006h\x1b[2J\x1b[H")
        sys.stdout.flush()

    def _leave_raw_mode(self) -> None:
        sys.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[?7h\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if self._orig_termios is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._orig_termios)
            except termios.error:
                pass
            self._orig_termios = None

    def _probe_osc11(self, term_in: _TerminalInput) -> None:
        probes: list[str] = []
        if self.cfg.effective_theme() == "auto" and self._detected_bg is None:
            probes.append("\x1b]11;?\x07")
        if self.cfg.effective_image_protocol() == "auto":
            raw_probe = terminal_probe_sequences()
            probes.append(raw_probe.decode("ascii", errors="ignore") if isinstance(raw_probe, (bytes, bytearray)) else str(raw_probe))
        if not probes:
            return
        try:
            sys.stdout.write("".join(probes))
            sys.stdout.flush()
            deadline = time.monotonic() + 0.16
            while time.monotonic() < deadline:
                evts = term_in.read_events(timeout=0.04)
                if not evts:
                    break
                for kind, payload in evts:
                    if kind in ("osc", "da1"):
                        self._handle_event(kind, payload)
        except OSError:
            pass

    def run(self) -> int:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print("错误: 全屏交互界面需要在终端 TTY 中运行（非交互环境请使用子命令，如 `sb list`）。", file=sys.stderr)
            return 1

        def _on_resize(_signum: int, _frame: Any) -> None:
            self._needs_redraw.set()

        old_winch = signal.signal(signal.SIGWINCH, _on_resize)
        self._enter_raw_mode()
        term_in = _TerminalInput(sys.stdin.fileno())
        try:
            self._probe_osc11(term_in)
            self._start_background_threads()
            if self._initial_topic:
                self.open_topic(self._initial_topic)
            else:
                self.load_topic_list(reset_pages=True)
            self.render()
            while self.running:
                events = term_in.read_events(timeout=0.1)
                if events:
                    for kind, payload in events:
                        self._handle_event(kind, payload)
                        if not self.running:
                            break
                    if self.running:
                        self.render()
                elif self._needs_redraw.is_set():
                    self._needs_redraw.clear()
                    self.render()
        finally:
            self._stop_event.set()
            signal.signal(signal.SIGWINCH, old_winch)
            self._leave_raw_mode()
        return 0


def run_tui(*, cfg: Config | None = None, forum: str = "", topic_id: int | None = None) -> int:
    app = SBApp(cfg=cfg, initial_forum=forum, initial_topic=topic_id)
    return app.run()
