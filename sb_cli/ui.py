"""Terminal formatting utilities with CJK-aware width calculation for sb-cli."""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from typing import Iterable

from sb_cli.markdown_render import (
    CLI_PALETTE_COLOR,
    CLI_PALETTE_PLAIN,
    render_markdown_lines,
)
from sb_cli.parsers import (
    FORUM_LABELS,
    MARKET_FORUMS,
    CheckinStatus,
    FloorBox,
    ForumInfo,
    MeProfile,
    MessageConversation,
    MessageThread,
    NotificationPage,
    PointsPage,
    PostImage,
    PostingNotice,
    ReplyItem,
    TopicDetail,
    TopicSummary,
    UserBrief,
    UserProfile,
    UserReplySummary,
    format_abs_time,
    format_count,
    format_relative_time,
    forum_short,
    kind_label,
)


def use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return sys.stdout.isatty()


class Style:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    GRAY = "\033[90m"


FORUM_COLORS: dict[str, str] = {
    "general": Style.CYAN,
    "ai": Style.MAGENTA,
    "hosting": Style.BLUE,
    "domains": Style.CYAN,
    "email": Style.BLUE,
    "promotion": Style.YELLOW,
    "discounts": Style.GREEN,
    "trade": Style.YELLOW,
    "cosub": Style.YELLOW,
    "share": Style.GREEN,
    "tech": Style.BLUE,
    "hardware": Style.MAGENTA,
    "games": Style.MAGENTA,
    "off-topic": Style.GRAY,
    "jobs": Style.GREEN,
    "invest": Style.YELLOW,
    "announcement": Style.RED,
}


def paint(text: str, *codes: str) -> str:
    if not codes or not use_color():
        return text
    return "".join(codes) + text + Style.RESET


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    return 2 if ea in ("F", "W") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate_display(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width <= 1:
        return "…"
    out: list[str] = []
    width = 0
    for ch in text:
        cw = char_width(ch)
        if width + cw > max_width - 1:
            break
        out.append(ch)
        width += cw
    return "".join(out) + "…"


def pad_display(text: str, width: int, align: str = "left") -> str:
    trimmed = truncate_display(text, width)
    pad = max(0, width - display_width(trimmed))
    if align == "right":
        return " " * pad + trimmed
    return trimmed + " " * pad


def term_width() -> int:
    return max(60, min(140, shutil.get_terminal_size((100, 24)).columns))


def _topic_badges(topic: TopicSummary) -> str:
    tags: list[str] = []
    if topic.pinned or topic.pinned_here:
        tags.append("[顶]")
    if topic.featured:
        tags.append("[精]")
    if topic.kind:
        lbl = kind_label(topic.kind)
        if topic.special_ended:
            tags.append(f"[{lbl}·终]")
        else:
            tags.append(f"[{lbl}]")
    if topic.closed:
        tags.append("[锁]")
    if topic.joined:
        tags.append("[已参与]")
    elif topic.replied:
        tags.append("[已回]")
    return (" ".join(tags) + " ") if tags else ""


def _wrap_md(text: str, width: int, indent: str = "  ", *, images: list[PostImage] | None = None) -> list[str]:
    palette = CLI_PALETTE_COLOR if use_color() else CLI_PALETTE_PLAIN
    rendered = render_markdown_lines(text, width, palette=palette, indent=indent, images=images)
    return [rl.text for rl in rendered]


def render_topic_list(
    topics: list[TopicSummary],
    *,
    show_snippet: bool = False,
    start_index: int = 1,
    header: str | None = None,
    next_cursor: str = "",
) -> str:
    width = term_width()
    lines: list[str] = []
    if header:
        lines.append(paint(header, Style.BOLD, Style.CYAN))
    if not topics:
        lines.append(paint("（没有符合条件的帖子）", Style.DIM))
        return "\n".join(lines)

    has_stats = any(t.reply_count > 0 or t.view_count > 0 for t in topics)
    idx_w = 4
    cat_w = 6
    stats_w = 11 if has_stats else 0
    author_w = 13
    time_w = 9
    sep_total = (5 if has_stats else 4) * 2
    title_w = max(22, width - idx_w - cat_w - stats_w - author_w - time_w - sep_total)

    if has_stats:
        hrow = (
            f"{pad_display('#', idx_w, 'right')}  "
            f"{pad_display('版块', cat_w)}  "
            f"{pad_display('标题', title_w)}  "
            f"{pad_display('回/阅', stats_w, 'right')}  "
            f"{pad_display('作者', author_w)}  "
            f"{pad_display('活跃', time_w, 'right')}"
        )
    else:
        hrow = (
            f"{pad_display('#', idx_w, 'right')}  "
            f"{pad_display('版块', cat_w)}  "
            f"{pad_display('标题', title_w)}  "
            f"{pad_display('作者', author_w)}  "
            f"{pad_display('时间', time_w, 'right')}"
        )
    lines.append(paint(hrow, Style.BOLD, Style.GRAY))
    lines.append(paint("─" * min(width, idx_w + cat_w + title_w + stats_w + author_w + time_w + sep_total), Style.GRAY))

    for offset, t in enumerate(topics):
        num = start_index + offset
        f_lbl = forum_short(t.forum_slug, t.forum_name)
        f_col = FORUM_COLORS.get(t.forum_slug.lower(), Style.CYAN)
        rel_time = format_relative_time(t.active_ts, t.created_at[:10])
        title_display = f"{_topic_badges(t)}{t.title}"

        idx_str = paint(pad_display(str(num), idx_w, "right"), Style.DIM)
        cat_str = paint(pad_display(f"[{f_lbl}]", cat_w), f_col)
        title_str = paint(pad_display(title_display, title_w), Style.BOLD)
        author_str = paint(pad_display(t.author.username, author_w), Style.GREEN)
        time_str = paint(pad_display(rel_time, time_w, "right"), Style.DIM)

        if has_stats:
            c_txt = format_count(t.reply_count) or "0"
            v_txt = format_count(t.view_count) or "0"
            stats_str = paint(pad_display(f"{c_txt}/{v_txt}", stats_w, "right"), Style.DIM)
            lines.append(f"{idx_str}  {cat_str}  {title_str}  {stats_str}  {author_str}  {time_str}")
        else:
            lines.append(f"{idx_str}  {cat_str}  {title_str}  {author_str}  {time_str}")

        if show_snippet:
            if t.description:
                snippet = truncate_display(t.description.replace("\n", " "), max(30, width - 10))
                lines.append(" " * 6 + paint(f"↳ {snippet}", Style.DIM))
            extra = f"  ID: {t.topic_id}  {t.url}"
            if t.last_reply_user and t.last_reply_user.username:
                extra += f"  最后回复: {t.last_reply_user.username}"
            lines.append(" " * 6 + paint(extra, Style.GRAY))

    lines.append("")
    hint = "提示: 运行 `sb post <编号或帖子ID>` 查看帖子详情（例如 `sb post 1`）"
    if next_cursor:
        hint += f" | 下一页: `--cursor {next_cursor}`"
    lines.append(paint(hint, Style.DIM))
    return "\n".join(lines)


def _format_author_tag(u: UserBrief, *, is_op: bool = False) -> str:
    parts = [paint(u.username, Style.BOLD, Style.GREEN)]
    if u.uid:
        parts.append(paint(f"UID:{u.uid}", Style.GRAY))
    if u.level is not None:
        lv = f"Lv.{u.level}"
        if u.level_name:
            lv += f" {u.level_name}"
        parts.append(paint(lv, Style.CYAN))
    if is_op:
        parts.append(paint("[楼主]", Style.BOLD, Style.MAGENTA))
    if u.is_staff:
        parts.append(paint("[管理]", Style.BOLD, Style.RED))
    for v in u.verifies[:2]:
        if v.get("name"):
            parts.append(paint(f"[{v['name']}]", Style.YELLOW))
    return " ".join(parts)


def _render_reply_block(
    r: ReplyItem,
    *,
    width: int,
    highlight_no: int | None = None,
    badge: str = "",
) -> list[str]:
    lines: list[str] = []
    floor_lbl = f"#{r.no}"
    is_hl = highlight_no is not None and r.no == highlight_no
    fl_str = paint(f"▶ {floor_lbl}", Style.BOLD, Style.YELLOW) if is_hl else paint(floor_lbl, Style.BOLD, Style.MAGENTA)
    badge_str = f" {paint(badge, Style.BOLD, Style.YELLOW)}" if badge else ""
    time_str = format_relative_time(r.created_ts, r.created_at[:16])
    meta_bits = [fl_str + badge_str, _format_author_tag(r.author, is_op=r.is_op)]
    if time_str:
        meta_bits.append(paint(time_str, Style.DIM))
    if r.light_count > 0:
        meta_bits.append(paint(f"💡{r.light_count}", Style.YELLOW))
    if r.device:
        meta_bits.append(paint(f"来自 {r.device}", Style.GRAY))
    if r.edited_at:
        meta_bits.append(paint("(已编辑)", Style.GRAY))
    lines.append("  ".join(meta_bits))

    lines.extend(_wrap_md(r.body_md or "（无正文）", width, indent="  ", images=r.images))

    if r.box and r.box.replies:
        for sr in r.box.replies:
            sub_hl = highlight_no is not None and sr.no == highlight_no
            sub_fl = paint(f"▶ #{sr.no}", Style.BOLD, Style.YELLOW) if sub_hl else paint(f"#{sr.no}", Style.MAGENTA)
            to_part = f" 回复 {paint(sr.to_user.username, Style.CYAN)}" if sr.to_user else ""
            op_part = f" {paint('[楼主]', Style.MAGENTA)}" if sr.is_op else ""
            lit_part = f" {paint(f'💡{sr.light_count}', Style.YELLOW)}" if sr.light_count > 0 else ""
            sub_t = format_relative_time(sr.created_ts, sr.created_at[:16])
            body_one = " ".join((sr.body_md or "").splitlines()).strip()
            sub_uid = f" {paint(f'(UID {sr.author.uid})', Style.GRAY)}" if sr.author.uid else ""
            lines.append(
                f"    │ {sub_fl} {paint(sr.author.username, Style.GREEN)}{sub_uid}{op_part}{to_part}: "
                f"{body_one}{lit_part} {paint(sub_t, Style.DIM)}"
            )
        if r.box.total > len(r.box.replies):
            more = r.box.total - len(r.box.replies)
            lines.append(
                paint(f"    └─ 还有 {more} 条楼中楼回复（运行 `sb post <ID> --floor {r.no}` 展开全部）", Style.DIM)
            )
    return lines


def render_topic_detail(
    detail: TopicDetail,
    *,
    only_op: bool = False,
    highlight_no: int | None = None,
) -> str:
    width = term_width()
    lines: list[str] = []
    f_lbl = forum_short(detail.forum_slug, detail.forum_name)
    f_col = FORUM_COLORS.get(detail.forum_slug.lower(), Style.CYAN)

    tags: list[str] = []
    if detail.pinned:
        tags.append(paint("[置顶]", Style.BOLD, Style.RED))
    if detail.featured:
        tags.append(paint("[精华]", Style.BOLD, Style.YELLOW))
    if detail.kind:
        tags.append(paint(f"[{kind_label(detail.kind)}]", Style.BOLD, Style.MAGENTA))
    if detail.closed:
        tags.append(paint("[已关闭]", Style.DIM))

    tag_prefix = (" ".join(tags) + " ") if tags else ""
    lines.append(f"{paint(f'[{f_lbl}]', f_col, Style.BOLD)} {tag_prefix}{paint(detail.title, Style.BOLD)}")

    meta = [
        _format_author_tag(detail.author, is_op=True),
        paint(format_abs_time(detail.created_ts, detail.created_at), Style.DIM),
        paint(f"浏览 {detail.view_count}", Style.DIM),
        paint(f"回复 {detail.reply_count}", Style.DIM),
        paint(f"支持 {detail.like_count}", Style.GREEN if detail.like_count else Style.DIM),
    ]
    if detail.bookmark_count:
        meta.append(paint(f"收藏 {detail.bookmark_count}", Style.YELLOW))
    if detail.tip_points:
        meta.append(paint(f"打赏 {detail.tip_points}饼({detail.tip_count}人)", Style.YELLOW))
    if detail.device:
        meta.append(paint(f"来自 {detail.device}", Style.GRAY))
    lines.append("  ".join(meta))
    lines.append(paint(f"链接: {detail.url}  |  布局: {detail.layout}  |  顺序: {'倒序' if detail.reply_order_desc else '正序'}", Style.GRAY))

    if detail.listing:
        lst = detail.listing
        l_parts = [
            f"[{lst.get('intent_label') or lst.get('intent') or '信息卡'}]",
            str(lst.get("category_name") or lst.get("category") or ""),
            str(lst.get("price") or ""),
            str(lst.get("status_label") or lst.get("status") or ""),
        ]
        lines.append(paint("  ".join(p for p in l_parts if p), Style.BOLD, Style.YELLOW))

    lines.append(paint("═" * width, Style.CYAN))
    lines.extend(_wrap_md(detail.body_md or "（无正文）", width, indent="  ", images=detail.images))

    if detail.author.signature_text:
        lines.append("")
        lines.append(paint(f"  ── 签名: {truncate_display(detail.author.signature_text, max(30, width - 12))}", Style.GRAY))

    if detail.pinned_replies and not only_op:
        lines.append("")
        lines.append(paint("── 置顶回帖 ──", Style.BOLD, Style.YELLOW))
        for pr in detail.pinned_replies:
            lines.extend(_render_reply_block(pr, width=width, highlight_no=highlight_no, badge="[置顶]"))

    if detail.top_lit and not only_op:
        lines.append("")
        lines.append(paint("── 亮了的回帖 ──", Style.BOLD, Style.YELLOW))
        for lr in detail.top_lit[:5]:
            lines.extend(_render_reply_block(lr, width=width, highlight_no=highlight_no, badge="[亮了]"))

    replies_to_show = [r for r in detail.replies if (not only_op or r.is_op)]
    lines.append("")
    header_lbl = (
        f"── 仅看楼主 ({len(replies_to_show)} 条) ──"
        if only_op
        else f"── 回复区（共 {detail.reply_count} 回复 / {detail.floor_count} 一级楼层）──"
    )
    lines.append(paint(header_lbl, Style.BOLD, Style.CYAN))

    if not replies_to_show:
        lines.append(paint("  （本页暂无符合条件的回复）", Style.DIM))
    else:
        for idx, r in enumerate(replies_to_show):
            if idx > 0:
                lines.append(paint("  " + "─" * max(20, width - 4), Style.GRAY))
            lines.extend(_render_reply_block(r, width=width, highlight_no=highlight_no))

    if detail.images:
        lines.append("")
        lines.append(paint(f"图片列表（共 {len(detail.images)} 张，可加 `--images` 预览）：", Style.DIM))
        for img in detail.images[:12]:
            lines.append(paint(f"  [{img.index}] ({img.floor}) {img.label()} -> {img.url}", Style.GRAY))

    nav_bits: list[str] = []
    if detail.prev_cursor:
        nav_bits.append(f"上一页: `--cursor {detail.prev_cursor}`")
    if detail.next_cursor:
        nav_bits.append(f"下一页: `--cursor {detail.next_cursor}`")
    if nav_bits:
        lines.append("")
        lines.append(paint(" | ".join(nav_bits), Style.DIM))
    return "\n".join(lines)


def render_floor_box(topic_id: int, floor_no: int, box: FloorBox) -> str:
    width = term_width()
    lines = [
        paint(f"主题 #{topic_id} 第 #{floor_no} 楼的楼中楼（共 {box.total} 条）", Style.BOLD, Style.CYAN),
        paint("─" * width, Style.GRAY),
    ]
    if not box.replies:
        lines.append(paint("  （该楼层暂无楼中楼回复）", Style.DIM))
    else:
        for r in box.replies:
            to_part = f" 回复 {paint(r.to_user.username, Style.CYAN)}" if r.to_user else ""
            op_part = f" {paint('[楼主]', Style.MAGENTA)}" if r.is_op else ""
            lit_part = f" {paint(f'💡{r.light_count}', Style.YELLOW)}" if r.light_count else ""
            t_str = format_relative_time(r.created_ts, r.created_at[:16])
            lines.append(
                f"  {paint(f'#{r.no}', Style.BOLD, Style.MAGENTA)} "
                f"{paint(r.author.username, Style.GREEN)}{op_part}{to_part}  "
                f"{paint(t_str, Style.DIM)}{lit_part}"
            )
            lines.extend(_wrap_md(r.body_md or "", width, indent="    "))
    if box.next_cursor:
        lines.append(paint(f"下一页: `--cursor {box.next_cursor}`", Style.DIM))
    return "\n".join(lines)


def render_user_profile(
    profile: UserProfile,
    *,
    topics: list[TopicSummary] | None = None,
    replies: list[UserReplySummary] | None = None,
    relations: list[UserBrief] | None = None,
    tab: str = "profile",
    next_cursor: str = "",
) -> str:
    width = term_width()
    lines: list[str] = []
    status_dot = paint("● 在线", Style.GREEN) if profile.online else paint("○ 离线", Style.GRAY)
    lv = f"Lv.{profile.level} {profile.level_name}".strip() if profile.level is not None else ""
    head = f"{paint(profile.username, Style.BOLD, Style.CYAN)}  {paint(f'UID {profile.uid}', Style.GRAY)}"
    if lv:
        head += f"  {paint(lv, Style.YELLOW)}"
    if profile.is_staff:
        head += f"  {paint('[管理员]', Style.BOLD, Style.RED)}"
    head += f"  {status_dot}"
    lines.append(head)
    if profile.verifies:
        lines.append("  认证: " + " ".join(paint(f"[{v['name']}:{v['value']}]", Style.MAGENTA) for v in profile.verifies if v.get("name")))
    if profile.bio:
        lines.append(f"  简介: {profile.bio}")
    if profile.locked:
        lines.append(paint("  （该用户设置了个人主页仅登录用户可见）", Style.YELLOW))
    else:
        stats = [
            f"主题 {profile.topic_count}",
            f"回帖 {profile.reply_count}",
            f"关注 {profile.following_count}",
            f"粉丝 {profile.follower_count}",
        ]
        if profile.points is not None:
            stats.append(f"烧饼 {profile.points}")
        if profile.growth is not None:
            stats.append(f"成长值 🚀{profile.growth}")
        if profile.created_ts:
            stats.append(f"加入 {format_abs_time(profile.created_ts)[:10]}")
        lines.append("  " + paint(" | ".join(stats), Style.DIM))
        if profile.following is not None:
            rel_txt = "已关注" if profile.following else "未关注"
            if profile.blocked:
                rel_txt += " · 已拉黑"
            if profile.message_token:
                rel_txt += f" · 私信Token: {profile.message_token}"
            lines.append("  " + paint(rel_txt, Style.CYAN))
    lines.append(paint("─" * width, Style.GRAY))

    if tab == "topics" and topics is not None:
        lines.append(render_topic_list(topics, header=f"{profile.username} 的主题", next_cursor=next_cursor))
    elif tab == "replies" and replies is not None:
        lines.append(paint(f"{profile.username} 的回帖（{len(replies)} 条）", Style.BOLD, Style.CYAN))
        if not replies:
            lines.append(paint("  （暂无回帖）", Style.DIM))
        for r in replies:
            t_str = format_relative_time(r.created_ts, r.created_at[:16])
            lit = f" 💡{r.light_count}" if r.light_count else ""
            lines.append(
                f"  {paint(f'#{r.no}', Style.MAGENTA)} {paint(r.topic_title or f'主题 #{r.topic_id}', Style.BOLD)} "
                f"{paint(f'(#{r.topic_id})', Style.GRAY)}  {paint(t_str, Style.DIM)}{paint(lit, Style.YELLOW)}"
            )
            lines.append(f"    {truncate_display(r.excerpt.replace(chr(10), ' '), max(30, width - 6))}")
        if next_cursor:
            lines.append(paint(f"  下一页: --cursor {next_cursor}", Style.DIM))
    elif tab in ("followers", "following") and relations is not None:
        lbl = "粉丝" if tab == "followers" else "关注"
        lines.append(paint(f"{profile.username} 的{lbl}（{len(relations)} 人）", Style.BOLD, Style.CYAN))
        if not relations:
            lines.append(paint(f"  （暂无{lbl}）", Style.DIM))
        for u in relations:
            lv_s = f"Lv.{u.level}" if u.level is not None else ""
            lines.append(f"  {paint(f'UID {u.uid}', Style.GRAY)}  {paint(u.username, Style.BOLD, Style.GREEN)}  {paint(lv_s, Style.CYAN)}")
        if next_cursor:
            lines.append(paint(f"  下一页: --cursor {next_cursor}", Style.DIM))
    return "\n".join(lines)


def render_me_dashboard(me: MeProfile) -> str:
    width = term_width()
    lines = [paint("烧饼论坛 · 当前登录账号", Style.BOLD, Style.CYAN), paint("─" * width, Style.GRAY)]
    lv = f"Lv.{me.level} {me.level_name}".strip() if me.level is not None else "-"
    lines.append(f"  用户: {paint(me.username, Style.BOLD, Style.GREEN)} (UID {me.uid})  等级: {paint(lv, Style.YELLOW)}")
    pts = str(me.points) if me.points is not None else "-"
    grw = str(me.growth) if me.growth is not None else "-"
    lines.append(f"  资产: 烧饼 {paint(pts, Style.BOLD, Style.YELLOW)}  |  成长值 {paint(grw, Style.CYAN)}")
    if me.wallets:
        w_parts: list[str] = []
        if "dami" in me.wallets:
            w_parts.append(f"大米 {me.wallets['dami']}")
        if "maodou" in me.wallets:
            w_parts.append(f"毛豆 {me.wallets['maodou']}")
        if "game_coins" in me.wallets:
            w_parts.append(f"游戏币 {me.wallets['game_coins']}")
        if isinstance(me.wallets.get("mantou"), dict):
            mt = me.wallets["mantou"]
            w_parts.append(f"馒头 {mt.get('available', 0)}（冻结 {mt.get('frozen', 0)}）")
        if w_parts:
            lines.append("  钱包: " + paint(" | ".join(w_parts), Style.DIM))
    checkin_txt = f"今日已签（连签 {me.checkin_streak} 天）" if me.checked_today else f"今日未签（当前连签 {me.checkin_streak} 天）"
    lines.append(f"  签到: {paint(checkin_txt, Style.GREEN if me.checked_today else Style.YELLOW)}")
    dm_txt = str(me.unread_messages) if me.unread_messages is not None else "未授权(api:messages)"
    lines.append(
        f"  未读: 通知 {paint(str(me.unread_notifications), Style.BOLD, Style.RED if me.unread_notifications else Style.DIM)}  |  "
        f"私信 {paint(dm_txt, Style.BOLD, Style.RED if (me.unread_messages or 0) > 0 else Style.DIM)}"
    )
    lines.append(
        f"  统计: 主题 {me.topic_count} | 回帖 {me.reply_count} | 收藏主题 {me.bookmark_topic_count} | 收藏回帖 {me.bookmark_reply_count}"
    )
    if not me.email_verified:
        lines.append(paint("  ⚠ 邮箱尚未验证，无法发帖或回复。", Style.RED))
    if not me.can_speak:
        lines.append(paint("  ⚠ 当前账号处于禁言状态。", Style.RED))
    if me.in_debt:
        lines.append(paint("  ⚠ 当前烧饼为负，暂时无法发帖。", Style.RED))
    return "\n".join(lines)


def render_points_page(page: PointsPage) -> str:
    width = term_width()
    lines = [
        paint(f"烧饼明细  (当前 {page.points} 烧饼 | 成长值 {page.growth} | 共 {page.total} 条)", Style.BOLD, Style.CYAN),
        paint("─" * width, Style.GRAY),
    ]
    if not page.entries:
        lines.append(paint("  （暂无明细记录）", Style.DIM))
    for e in page.entries:
        sign_p = f"+{e.points}" if e.points > 0 else str(e.points)
        p_col = Style.GREEN if e.points > 0 else (Style.RED if e.points < 0 else Style.DIM)
        g_str = f" 🚀+{e.growth}" if e.growth > 0 else (f" 🚀{e.growth}" if e.growth < 0 else "")
        t_str = format_abs_time(e.created_ts, e.created_at[:16])
        note_str = f" · {e.note}" if e.note else ""
        lines.append(
            f"  {paint(pad_display(t_str, 16), Style.DIM)}  "
            f"{paint(pad_display(sign_p, 7, 'right'), Style.BOLD, p_col)} 饼"
            f"{paint(g_str, Style.CYAN)}  "
            f"{e.reason_label}{paint(note_str, Style.DIM)}  "
            f"{paint(f'(余 {e.balance_points})', Style.GRAY)}"
        )
    if page.next_cursor:
        lines.append(paint(f"\n下一页: `sb points --cursor {page.next_cursor}`", Style.DIM))
    return "\n".join(lines)


def render_notifications(page: NotificationPage) -> str:
    width = term_width()
    by_kind = " ".join(f"{k}:{v}" for k, v in page.unread_by_kind.items())
    extra = f" ({by_kind})" if by_kind else ""
    lines = [
        paint(f"通知中心  (未读 {page.unread}{extra} / 共 {page.total} 条)", Style.BOLD, Style.CYAN),
        paint("─" * width, Style.GRAY),
    ]
    if not page.notifications:
        lines.append(paint("  （暂无通知）", Style.DIM))
    for n in page.notifications:
        dot = paint("●", Style.RED) if not n.read else paint("○", Style.GRAY)
        who = paint(n.sender.username, Style.GREEN) if n.sender else paint("系统", Style.CYAN)
        t_str = format_relative_time(n.created_ts, n.created_at[:16])
        topic_part = ""
        if n.topic_id:
            fl = f" #{n.reply_no}" if n.reply_no else ""
            topic_part = f" -> {paint(n.topic_title or f'主题 #{n.topic_id}', Style.BOLD)} {paint(f'(t/{n.topic_id}{fl})', Style.GRAY)}"
        lines.append(f"  {dot} {paint(f'[{n.kind_label}]', Style.YELLOW)} {who}  {paint(t_str, Style.DIM)}{topic_part}")
        if n.content_md:
            one = truncate_display(" ".join(n.content_md.splitlines()), max(30, width - 8))
            lines.append(f"      {one}")
    if page.next_cursor:
        lines.append(paint(f"\n下一页: `sb notify --cursor {page.next_cursor}`", Style.DIM))
    return "\n".join(lines)


def render_conversations(convs: list[MessageConversation]) -> str:
    width = term_width()
    lines = [paint(f"私信会话列表（共 {len(convs)} 个）", Style.BOLD, Style.CYAN), paint("─" * width, Style.GRAY)]
    if not convs:
        lines.append(paint("  （暂无私信会话）", Style.DIM))
        return "\n".join(lines)
    for idx, c in enumerate(convs, 1):
        pin = paint("[顶] ", Style.YELLOW) if c.pinned else ""
        unread = paint(f"[{c.unread}未读] ", Style.BOLD, Style.RED) if c.unread > 0 else ""
        name = c.other.username if c.other else "已注销用户"
        uid_s = f"(UID {c.other.uid})" if c.other and c.other.uid else ""
        t_str = format_relative_time(c.last_ts, c.last_at[:16])
        prefix = "你: " if c.from_me else ""
        prev = truncate_display(f"{prefix}{c.preview}".replace("\n", " "), max(24, width - 36))
        lines.append(
            f"  {paint(f'{idx:>2}.', Style.DIM)} {pin}{unread}{paint(name, Style.BOLD, Style.GREEN)} "
            f"{paint(uid_s, Style.GRAY)}  {paint(t_str, Style.DIM)}  {paint(f'token:{c.token}', Style.GRAY)}"
        )
        lines.append(f"      {prev}")
    lines.append(paint("\n提示: `sb dm read <token或序号>` 查看会话，`sb dm send <token或UID> <内容>` 发送私信", Style.DIM))
    return "\n".join(lines)


def render_message_thread(thread: MessageThread) -> str:
    width = term_width()
    who = thread.other.username if thread.other else "已注销用户"
    status = "● 在线" if thread.online else "○ 离线"
    lines = [
        paint(f"私信对话 · {who}  ({status} | 共 {thread.total} 条)", Style.BOLD, Style.CYAN),
        paint("─" * width, Style.GRAY),
    ]
    if thread.blocked:
        lines.append(paint("  ⚠ 双方存在拉黑关系，无法继续发送私信。", Style.RED))
    if not thread.messages:
        lines.append(paint("  （暂无聊天记录）", Style.DIM))
    for m in thread.messages:
        sender = paint("我", Style.BOLD, Style.CYAN) if m.from_me else paint(who, Style.BOLD, Style.GREEN)
        t_str = format_abs_time(m.created_ts, m.created_at[:16])
        rd = paint(" 已读", Style.GRAY) if (m.from_me and m.read) else ""
        lines.append(f"  {sender}  {paint(t_str, Style.DIM)}{rd}  {paint(f'#{m.id}', Style.GRAY)}")
        lines.extend(_wrap_md(m.content_md or m.content, width, indent="    "))
    if thread.has_earlier and thread.oldest_id is not None:
        lines.append(paint(f"\n更早消息: `sb dm read {thread.token} --before {thread.oldest_id}`", Style.DIM))
    return "\n".join(lines)


def render_forums(forums: Iterable[ForumInfo] | None = None) -> str:
    lines = [paint("烧饼论坛版块列表", Style.BOLD, Style.CYAN), paint("─" * 76, Style.GRAY)]
    if forums:
        for f in forums:
            col = FORUM_COLORS.get(f.slug.lower(), Style.CYAN)
            mkt = paint(f" [{f.market_kind}集市]", Style.YELLOW) if f.market_kind else ""
            desc = truncate_display(f.description.replace("\n", " "), 44) if f.description else ""
            lines.append(f"  {paint(pad_display(f.slug, 14), Style.BOLD, col)} {pad_display(f.name, 8)}{mkt}  {paint(desc, Style.DIM)}")
    else:
        for slug, name in FORUM_LABELS.items():
            col = FORUM_COLORS.get(slug, Style.CYAN)
            mkt = paint(" [集市]", Style.YELLOW) if slug in MARKET_FORUMS else ""
            lines.append(f"  {paint(pad_display(slug, 14), Style.BOLD, col)} {name}{mkt}")
    lines.append("")
    lines.append(paint("专题筛选 (`-k/--kind`): hot(今日热议) / featured(精华) / pinned(置顶) / redpacket(红包) / bounty(悬赏) / poll(投票) / prize(抽奖)", Style.DIM))
    return "\n".join(lines)


def render_checkin_status(st: CheckinStatus) -> str:
    lines = [paint("烧饼论坛 · 每日签到", Style.BOLD, Style.CYAN)]
    if st.result:
        r = st.result
        fresh = r.get("fresh", True)
        if fresh:
            crit_s = " 💥暴击！" if r.get("crit") else ""
            lines.append(
                paint(
                    f"✓ 签到成功！获得 +{r.get('total', 0)} 烧饼（基础 {r.get('base', 0)} + 奖励 {r.get('bonus', 0)}）{crit_s}",
                    Style.BOLD,
                    Style.GREEN,
                )
            )
        else:
            lines.append(paint("✓ 今日已签到，无需重复签到。", Style.YELLOW))
    else:
        state_txt = "今日已签到" if st.checked_today else "今日尚未签到"
        lines.append(f"  状态: {paint(state_txt, Style.GREEN if st.checked_today else Style.YELLOW)}")
    lines.append(
        f"  连签: {st.streak} 天（历史最长 {st.longest} 天 | 累计 {st.total_days} 天 | 本月 {st.month_days} 天）"
    )
    if st.crit_pct:
        lines.append(f"  今日暴击率: {st.crit_pct}%  |  暴击卡: {st.crit_cards} 张")
    return "\n".join(lines)


def render_posting_notice(notice: PostingNotice) -> str:
    lines = [paint(notice.title, Style.BOLD, Style.YELLOW), paint("─" * 64, Style.GRAY)]
    for idx, it in enumerate(notice.items, 1):
        lines.append(f"  {idx}. {paint(it.get('heading', ''), Style.BOLD)} {it.get('text', '')}")
    if notice.rules_text:
        lines.append("")
        lines.append(f"  {notice.rules_text} ({notice.rules_url})")
    if notice.note:
        lines.append(paint(f"  {notice.note}", Style.DIM))
    return "\n".join(lines)
