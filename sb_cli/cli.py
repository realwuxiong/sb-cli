"""Command-line interface for sb.sb (烧饼论坛)."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from typing import Sequence

from sb_cli import __version__
from sb_cli.auth import (
    LoopbackCallbackServer,
    OAuthError,
    apply_token_bundle,
    build_authorize_url,
    discover_oidc,
    exchange_code_for_token,
    generate_pkce_pair,
    parse_callback_input,
    revoke_token,
)
from sb_cli.client import (
    AuthRequiredError,
    PostingNoticeRequiredError,
    SBClient,
    SBError,
    ScopeError,
)
from sb_cli.config import (
    DEFAULT_BASE_URL,
    DEFAULT_REDIRECT_PORT,
    DEFAULT_SCOPES,
    clear_config,
    extract_headers_from_curl,
    format_byte_size,
    get_config_path,
    get_log_path,
    get_total_log_bytes,
    load_config,
    load_list_cache,
    mask_cookie,
    mask_secret,
    save_config,
    save_list_cache,
)
from sb_cli.images import (
    ImageRenderError,
    SUPPORTED_PROTOCOLS,
    detect_image_protocol,
    encode_image_for_protocol,
    fetch_image,
    protocol_display_name,
)
from sb_cli.parsers import (
    MARKET_FORUMS,
    POSTABLE_FORUMS,
    TopicSummary,
    extract_topic_id,
    extract_topic_target,
    forum_short,
    kind_label,
    normalize_forum,
    normalize_kind,
    normalize_sort,
    sort_label,
)
from sb_cli.ui import (
    Style,
    paint,
    render_checkin_status,
    render_conversations,
    render_floor_box,
    render_forums,
    render_me_dashboard,
    render_message_thread,
    render_notifications,
    render_points_page,
    render_posting_notice,
    render_topic_detail,
    render_topic_list,
    render_user_profile,
)
from sb_cli.updater import (
    UpdateError,
    check_for_updates,
    perform_update,
)


def _resolve_topic_target(target: str) -> tuple[int | None, int | None]:
    raw = (target or "").strip()
    cache = load_list_cache()
    if raw.startswith("#") and raw[1:].isdigit():
        idx = int(raw[1:])
        if 1 <= idx <= len(cache):
            return int(cache[idx - 1].get("topic_id") or 0) or None, None
        return None, None
    if raw.isdigit():
        num = int(raw)
        if 1 <= num <= len(cache) and num < 1000:
            return int(cache[num - 1].get("topic_id") or 0) or None, None
        return num, None
    return extract_topic_id(raw)


def _read_body_input(
    inline_parts: list[str] | None,
    *,
    file_path: str = "",
    use_editor: bool = False,
    initial_text: str = "",
) -> str:
    if file_path:
        if file_path == "-":
            return sys.stdin.read().strip()
        return Path(file_path).read_text(encoding="utf-8").strip()
    if inline_parts:
        joined = " ".join(inline_parts).strip()
        if joined:
            return joined
    if not use_editor and not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if piped:
            return piped
    if use_editor or sys.stdin.isatty():
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi") or "vi"
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tf:
            tf.write(initial_text)
            tmp_path = Path(tf.name)
        try:
            subprocess.run([*shlex.split(editor), str(tmp_path)], check=False)
            return tmp_path.read_text(encoding="utf-8").strip()
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return ""


def _handle_posting_notice_cli(client: SBClient) -> bool:
    """Walk a first-time poster through sb.sb's official 30-second posting notice."""
    try:
        notice = client.fetch_posting_notice()
    except SBError as exc:
        print(paint(f"获取首次发帖提示失败: {exc}", Style.RED), file=sys.stderr)
        return False
    if not notice.required:
        return True
    print("")
    print(render_posting_notice(notice))
    print("")
    if not sys.stdin.isatty():
        print(paint("提示: 请在交互终端运行或先在网页端确认首次发帖提示。", Style.YELLOW), file=sys.stderr)
        return False
    try:
        start_res = client.start_posting_notice()
    except SBError as exc:
        print(paint(f"开始发帖提示计时失败: {exc}", Style.RED), file=sys.stderr)
        return False
    if not start_res.get("required", True):
        return True
    remaining = int(start_res.get("remaining") or notice.seconds or 30)
    print(paint(f"请认真阅读以上论坛发帖提示，需等待 {remaining} 秒后确认...", Style.YELLOW))
    for sec in range(remaining, 0, -1):
        sys.stdout.write(f"\r  剩余 {sec:>2} 秒... ")
        sys.stdout.flush()
        time.sleep(1)
    sys.stdout.write("\r  倒计时结束。          \n")
    sys.stdout.flush()
    ans = input(f"输入 y 确认「{notice.button}」并继续提交 (y/N): ").strip().lower()
    if ans not in ("y", "yes"):
        print(paint("已取消确认。", Style.YELLOW))
        return False
    try:
        ack = client.acknowledge_posting_notice()
        print(paint(f"✓ {ack.get('message') or '已确认发帖提示'}", Style.GREEN))
        return True
    except SBError as exc:
        print(paint(f"确认失败: {exc}", Style.RED), file=sys.stderr)
        return False


# ── Subcommand Handlers ──────────────────────────────────────────


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    forum_slug = normalize_forum(args.forum) if args.forum else ""
    kind_val = ""
    if args.kind:
        k = normalize_kind(args.kind)
        if k is None:
            print(paint(f"错误: 不支持的专题类型 '{args.kind}'。", Style.RED), file=sys.stderr)
            return 1
        kind_val = k
    sort_val = ""
    if args.sort:
        s = normalize_sort(args.sort)
        if not s:
            print(paint(f"错误: 不支持的排序 '{args.sort}'，可选: comment / post。", Style.RED), file=sys.stderr)
            return 1
        sort_val = s

    next_cursor = ""
    try:
        if args.rss:
            topics = client.fetch_rss(forum=forum_slug)
            header = f"烧饼论坛 RSS · {forum_short(forum_slug) if forum_slug else '全站'}（{len(topics)} 条）"
        else:
            page = client.fetch_topics(
                forum=forum_slug,
                sort=sort_val,
                kind=kind_val,
                following=args.following,
                bookmarked=args.bookmarked,
                cursor=args.cursor or "",
                limit=args.limit,
            )
            topics = page.topics
            next_cursor = page.next_cursor
            if args.following:
                scope_lbl = "关注动态"
            elif args.bookmarked:
                scope_lbl = "我的收藏"
            elif kind_val:
                scope_lbl = kind_label(kind_val)
            elif forum_slug:
                scope_lbl = forum_short(forum_slug)
            else:
                scope_lbl = "全部"
            header = f"烧饼论坛 · {scope_lbl} · {sort_label(page.sort)}（本页 {len(topics)} 条）"
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    try:
        save_list_cache([t.to_dict() for t in topics])
    except OSError:
        pass

    if args.json:
        print(json.dumps({"topics": [t.to_dict() for t in topics], "next": next_cursor}, ensure_ascii=False, indent=2))
        return 0
    print(render_topic_list(topics, show_snippet=args.snippet, header=header, next_cursor=next_cursor))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    kw = " ".join(args.query).strip()
    try:
        page, users, next_cur = client.search(
            kw,
            field=args.field,
            forum=args.forum or "",
            cursor=args.cursor or "",
            limit=args.limit,
        )
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        payload = (
            {"users": [u.to_dict() for u in users], "next": next_cur}
            if args.field == "user"
            else {"topics": [t.to_dict() for t in (page.topics if page else [])], "next": next_cur}
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.field == "user":
        print(paint(f"用户搜索「{kw}」（共 {len(users)} 位）", Style.BOLD, Style.CYAN))
        if not users:
            print(paint("  （无匹配用户）", Style.DIM))
        for u in users:
            lv = f"Lv.{u.level} {u.level_name}".strip() if u.level is not None else ""
            print(f"  UID {u.uid:<7}  {paint(u.username, Style.BOLD, Style.GREEN)}  {paint(lv, Style.CYAN)}")
        return 0

    topics = page.topics if page else []
    try:
        save_list_cache([t.to_dict() for t in topics])
    except OSError:
        pass
    print(
        render_topic_list(
            topics,
            show_snippet=(args.snippet or args.field == "reply"),
            header=f"搜索「{kw}」({args.field}) · 本页 {len(topics)} 条",
            next_cursor=next_cur,
        )
    )
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    tid, target_rno = _resolve_topic_target(args.target)
    if not tid:
        print(paint(f"错误: 无法识别帖子编号或链接 '{args.target}'。", Style.RED), file=sys.stderr)
        return 1

    if args.floor is not None:
        try:
            box = client.fetch_floor_box(tid, args.floor, cursor=args.cursor or "", limit=args.limit)
        except SBError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(box.to_dict(), ensure_ascii=False, indent=2))
            return 0
        print(render_floor_box(tid, args.floor, box))
        return 0

    _, _, target_reply_id = extract_topic_target(args.target)
    reply_no = args.reply if args.reply is not None else target_rno
    reply_id = args.reply_id
    if reply_id is None and args.reply is None:
        reply_id = target_reply_id
    try:
        detail = client.fetch_topic(
            tid,
            layout=args.layout or cfg.effective_layout(),
            order=args.order or "",
            reply=reply_no,
            reply_id=reply_id,
            cursor=args.cursor or "",
            limit=args.limit,
        )
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(detail.to_dict(), ensure_ascii=False, indent=2))
        return 0

    print(render_topic_detail(detail, only_op=args.only_op, highlight_no=reply_no))

    if args.images and detail.images:
        proto = detect_image_protocol(args.image_protocol or cfg.effective_image_protocol())
        if proto == "none":
            print(paint("\n未检测到 Kitty/iTerm2/Sixel 终端图片协议，无法内联渲染图片。", Style.YELLOW))
        else:
            print(paint(f"\n使用 {protocol_display_name(proto)} 渲染正文图片：", Style.CYAN))
            for img in detail.images[:6]:
                try:
                    fetched = fetch_image(img.url, config=cfg)
                    enc = encode_image_for_protocol(fetched, protocol=proto)
                    print(f"[{img.index}] {img.label()} ({fetched.fmt})")
                    print(enc)
                except ImageRenderError as exc:
                    print(paint(f"[{img.index}] 图片渲染失败: {exc}", Style.RED))
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    f_slug = normalize_forum(args.forum)
    if f_slug in MARKET_FORUMS:
        print(paint("错误: 交易/拼车版块需填写结构化集市信息卡，请前往网页端发布。", Style.RED), file=sys.stderr)
        return 1
    body = _read_body_input(args.body, file_path=args.file or "", use_editor=args.editor)
    if not body:
        print(paint("错误: 帖子正文不能为空。", Style.RED), file=sys.stderr)
        return 1
    try:
        res = client.create_topic(forum=f_slug, title=args.title, body=body)
    except PostingNoticeRequiredError:
        if not _handle_posting_notice_cli(client):
            return 1
        try:
            res = client.create_topic(forum=f_slug, title=args.title, body=body)
        except SBError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(paint(f"✓ {res.message}", Style.GREEN, Style.BOLD))
    if res.data.get("url"):
        print(f"  链接: {cfg.effective_base_url()}{res.data['url']}")
    if res.data.get("review_url"):
        print(f"  审核进度: {cfg.effective_base_url()}{res.data['review_url']}")
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    tid, _ = _resolve_topic_target(args.target)
    if not tid:
        print(paint(f"错误: 无法识别帖子 '{args.target}'。", Style.RED), file=sys.stderr)
        return 1
    body = _read_body_input(args.body, file_path=args.file or "", use_editor=args.editor)
    if not body:
        print(paint("错误: 回复内容不能为空。", Style.RED), file=sys.stderr)
        return 1
    if args.to is not None:
        try:
            detail = client.fetch_topic(tid, reply=args.to)
        except SBError as exc:
            print(paint(f"获取目标楼层失败，未发送回复。{exc}", Style.RED), file=sys.stderr)
            return 1
        target = detail.find_reply(reply_no=args.to)
        if not target or target.deleted:
            print(paint(f"未找到可回复的 #{args.to} 楼，未发送。", Style.RED), file=sys.stderr)
            return 1
        body = f"@{target.author.username} #{args.to} {body}"

    try:
        res = client.post_reply(tid, body)
    except PostingNoticeRequiredError:
        if not _handle_posting_notice_cli(client):
            return 1
        try:
            res = client.post_reply(tid, body)
        except SBError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(paint(f"✓ {res.message}", Style.GREEN, Style.BOLD))
    if res.data.get("url"):
        print(f"  链接: {cfg.effective_base_url()}{res.data['url']}")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    if args.reply_id is not None:
        body = _read_body_input(args.body, file_path=args.file or "", use_editor=args.editor)
        if not body:
            print(paint("错误: 修改后的回复内容不能为空。", Style.RED), file=sys.stderr)
            return 1
        try:
            res = client.edit_reply(args.reply_id, body)
        except SBError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        print(paint(f"✓ {res.message}", Style.GREEN))
        return 0

    tid, _ = _resolve_topic_target(args.target or "")
    if not tid:
        print(paint("错误: 请提供主题 ID 或 `--reply-id <ID>`。", Style.RED), file=sys.stderr)
        return 1
    initial_title = args.title or ""
    initial_body = ""
    if not initial_title or (args.editor and not args.body and not args.file):
        try:
            detail = client.fetch_topic(tid)
            initial_title = initial_title or detail.title
            initial_body = detail.raw_body or detail.body_md
        except SBError as exc:
            print(paint(f"获取原帖失败: {exc}", Style.RED), file=sys.stderr)
            return 1
    body = _read_body_input(args.body, file_path=args.file or "", use_editor=args.editor, initial_text=initial_body)
    if not body:
        print(paint("错误: 帖子正文不能为空。", Style.RED), file=sys.stderr)
        return 1
    try:
        res = client.edit_topic(tid, title=initial_title, body=body)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    print(paint(f"✓ {res.message}", Style.GREEN))
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    if not args.yes and sys.stdin.isatty():
        lbl = f"回复 #{args.reply_id}" if args.reply_id is not None else f"主题 {args.target}"
        ans = input(f"确认删除 {lbl}？此操作将移入回收站 (y/N): ").strip().lower()
        if ans not in ("y", "yes"):
            print("已取消。")
            return 0
    try:
        if args.reply_id is not None:
            res = client.delete_reply(args.reply_id, reason=args.reason or "")
        else:
            tid, _ = _resolve_topic_target(args.target or "")
            if not tid:
                print(paint("错误: 请提供主题 ID 或 `--reply-id`。", Style.RED), file=sys.stderr)
                return 1
            res = client.delete_topic(tid, reason=args.reason or "")
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    print(paint(f"✓ {res.message}", Style.GREEN))
    return 0


def cmd_vote(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    tid, _ = _resolve_topic_target(args.target)
    if not tid:
        print(paint(f"错误: 无法识别帖子 '{args.target}'。", Style.RED), file=sys.stderr)
        return 1
    try:
        res = client.vote_topic(tid, args.action)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    print(paint(f"✓ {res.message}", Style.GREEN))
    return 0


def cmd_light(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    try:
        res = client.light_reply(args.reply_id, args.action, topic_id=args.topic_id)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    print(paint(f"✓ {res.message}", Style.GREEN))
    return 0


def cmd_bookmark(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    on = not args.off
    try:
        if args.reply_id is not None:
            res = client.bookmark_reply(args.reply_id, on=on)
        else:
            tid, _ = _resolve_topic_target(args.target or "")
            if not tid:
                print(paint("错误: 请提供主题 ID 或 `--reply-id`。", Style.RED), file=sys.stderr)
                return 1
            res = client.bookmark_topic(tid, on=on)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    print(paint(f"✓ {res.message}", Style.GREEN))
    return 0


def cmd_user(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    uid = args.uid
    try:
        if args.follow:
            print(paint(f"✓ {client.follow_user(uid, on=True).message}", Style.GREEN))
            return 0
        if args.unfollow:
            print(paint(f"✓ {client.follow_user(uid, on=False).message}", Style.GREEN))
            return 0
        if args.block:
            print(paint(f"✓ {client.block_user(uid, on=True).message}", Style.GREEN))
            return 0
        if args.unblock:
            print(paint(f"✓ {client.block_user(uid, on=False).message}", Style.GREEN))
            return 0

        profile = client.fetch_user(uid)
        topics = None
        replies = None
        relations = None
        next_cursor = ""
        if args.tab == "topics" and not profile.locked:
            page = client.fetch_user_topics(
                uid,
                forum=getattr(args, "forum", "") or "",
                cursor=args.cursor or "",
                limit=args.limit,
            )
            topics = page.topics
            next_cursor = page.next_cursor
        elif args.tab == "replies" and not profile.locked:
            replies, _, next_cursor = client.fetch_user_replies(uid, cursor=args.cursor or "", limit=args.limit)
        elif args.tab in ("followers", "following") and not profile.locked:
            relations, _, next_cursor = client.fetch_user_relations(uid, kind=args.tab, cursor=args.cursor or "", limit=args.limit)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    if args.json:
        out = {
            "profile": profile.to_dict(),
            "topics": [t.to_dict() for t in topics] if topics is not None else None,
            "replies": [r.to_dict() for r in replies] if replies is not None else None,
            "relations": [u.to_dict() for u in relations] if relations is not None else None,
            "next": next_cursor,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print(render_user_profile(profile, topics=topics, replies=replies, relations=relations, tab=args.tab, next_cursor=next_cursor))
    return 0


def cmd_whoami(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    try:
        me = client.fetch_me()
    except SBError as exc:
        print(paint(f"未登录或获取失败: {exc}", Style.RED), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(me.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(render_me_dashboard(me))
    return 0


def cmd_points(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    try:
        page = client.fetch_my_points(cursor=args.cursor or "", limit=args.limit)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(page.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(render_points_page(page))
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    if args.read:
        try:
            res = client.mark_notifications_read()
        except SBError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        print(paint(f"✓ {res.message}", Style.GREEN))
        return 0

    if args.watch:
        interval = max(15, int(args.interval))
        print(paint(f"正在监听烧饼论坛新通知（每 {interval} 秒检查一次，Ctrl+C 停止）...", Style.CYAN))
        seen_ids: set[int] = set()
        first = True
        try:
            while True:
                try:
                    page = client.fetch_notifications(limit=20)
                    new_items = [n for n in page.notifications if not n.read and n.id not in seen_ids]
                    for n in page.notifications:
                        seen_ids.add(n.id)
                    if not first and new_items:
                        sys.stdout.write("\a")
                        sys.stdout.flush()
                        for n in reversed(new_items):
                            who = n.sender.username if n.sender else "系统"
                            summary = n.topic_title or " ".join((n.content_md or n.content).splitlines())[:80]
                            print(f"[新通知][{n.kind_label}] {who}: {summary}")
                            if args.desktop and shutil.which("notify-send"):
                                subprocess.run(["notify-send", f"烧饼论坛 [{n.kind_label}]", f"{who}: {summary}"], check=False)
                    first = False
                except SBError as exc:
                    print(paint(f"轮询异常: {exc}", Style.YELLOW), file=sys.stderr)
                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n已停止监听。")
            return 0

    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds else None
    try:
        page = client.fetch_notifications(kinds=kinds, cursor=args.cursor or "", limit=args.limit)
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(page.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(render_notifications(page))
    return 0


def cmd_dm(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    action = args.dm_action or "list"
    try:
        if action == "list":
            convs = client.fetch_conversations()
            if args.json:
                print(json.dumps([c.to_dict() for c in convs], ensure_ascii=False, indent=2))
                return 0
            print(render_conversations(convs))
            return 0
        if action == "read-all":
            res = client.mark_messages_read()
            print(paint(f"✓ {res.message}", Style.GREEN))
            return 0
        if action == "read":
            tok = args.target
            if tok.isdigit():
                convs = client.fetch_conversations()
                idx = int(tok)
                if 1 <= idx <= len(convs):
                    tok = convs[idx - 1].token
                else:
                    prof = client.fetch_user(idx)
                    if not prof.message_token:
                        print(paint("错误: 无法获取该用户的私信 token（请确认已授权 api:messages）。", Style.RED), file=sys.stderr)
                        return 1
                    tok = prof.message_token
            thread = client.fetch_message_thread(tok, before=args.before, limit=args.limit)
            if args.json:
                print(json.dumps(thread.to_dict(), ensure_ascii=False, indent=2))
                return 0
            print(render_message_thread(thread))
            return 0
        if action == "send":
            tok = args.target
            if tok.isdigit():
                prof = client.fetch_user(int(tok))
                if not prof.message_token:
                    print(paint("错误: 无法获取该用户的私信 token。", Style.RED), file=sys.stderr)
                    return 1
                tok = prof.message_token
            content = " ".join(args.content).strip()
            msg_item, msg_txt = client.send_message(tok, content, reply_to=args.reply_to)
            if args.json:
                print(json.dumps(msg_item.to_dict(), ensure_ascii=False, indent=2))
                return 0
            print(paint(f"✓ {msg_txt} (#{msg_item.id})", Style.GREEN))
            return 0
        if action == "pin":
            res = client.pin_conversation(args.target, on=not args.off)
            print(paint(f"✓ {res.message}", Style.GREEN))
            return 0
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    return 0


def cmd_checkin(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    try:
        if args.status_only:
            st = client.fetch_checkin_status()
        else:
            st = client.do_checkin(message=args.message or "", crit_card=args.crit_card)
    except ScopeError:
        print(paint("提示: 烧饼论坛 `/api/v1/checkin/` 仅开放给网页端与官方手机 App（会员自建 OIDC 应用无权调用）。", Style.YELLOW))
        print(f"请打开网页端完成签到: {paint(cfg.effective_base_url() + '/checkin/', Style.CYAN, Style.BOLD)}")
        return 0
    except SBError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(render_checkin_status(st))
    return 0


def _import_cookie_from_text(cfg: Config, raw_text: str, *, timeout: int = 15) -> int:
    cookie, ua = extract_headers_from_curl(raw_text)
    if not cookie:
        print(paint("错误: 未能从输入内容中提取到 Cookie，请确认复制了浏览器 `Copy as cURL (bash)` 或完整的 Cookie 字符串。", Style.RED), file=sys.stderr)
        return 1
    cfg.cookie = cookie
    if ua:
        cfg.user_agent = ua
    path = save_config(cfg)
    print(paint(f"✓ Cookie 已保存到 {path}", Style.GREEN))
    client = SBClient(cfg, timeout=timeout)
    st = client.check_login_status()
    if st.logged_in and st.me:
        me = st.me
        pts = f" · {me.points} 烧饼" if me.points is not None else ""
        lv = f" Lv.{me.level}" if me.level is not None else ""
        print(paint(f"✓ Cookie 验证成功！欢迎回来，{me.username} (UID {me.uid}){lv}{pts}", Style.GREEN, Style.BOLD))
        return 0
    print(paint(f"! Cookie 已保存，但登录校验未通过: {st.message}", Style.YELLOW))
    return 1


def _read_multiline_paste_prompt() -> str:
    print(paint("导入烧饼论坛 (sb.sb) 浏览器 Cookie：", Style.BOLD, Style.CYAN))
    print("  1. 在浏览器打开 https://sb.sb 并登录")
    print("  2. 按 F12 -> Network -> 刷新页面 -> 右键任意 sb.sb 请求 -> Copy -> Copy as cURL (bash)")
    print("  3. 将完整 cURL 命令（或 Cookie 字符串）粘贴到下方，空行或 Ctrl+D 结束：")
    print("")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    lines: list[str] = []
    while True:
        try:
            ln = input()
        except EOFError:
            break
        if not ln.strip() and lines:
            break
        lines.append(ln)
    return "\n".join(lines)


def cmd_login(args: argparse.Namespace) -> int:
    cfg = load_config()

    # 1. Cookie / Copy-as-cURL mode (default when neither --client-id nor --token is passed)
    if args.cookie:
        return _import_cookie_from_text(cfg, args.cookie, timeout=args.timeout)
    if args.curl or (not args.token and not args.client_id and not args.oidc):
        raw = _read_multiline_paste_prompt()
        if not raw.strip():
            print(paint("已取消登录。（如需使用官方 OIDC 授权登录，请运行 `sb login --client-id <ClientID>`）", Style.YELLOW))
            return 1
        return _import_cookie_from_text(cfg, raw, timeout=args.timeout)

    # 2. Direct token mode (e.g. pre-issued Bearer token or API key)
    if args.token:
        cfg.access_token = args.token.strip()
        cfg.refresh_token = ""
        cfg.token_expires_at = 0.0
        save_config(cfg)
        client = SBClient(cfg, timeout=args.timeout)
        st = client.check_login_status()
        if st.logged_in and st.me:
            print(paint(f"✓ Token 验证成功！当前账号: {st.me.username} (UID {st.me.uid})", Style.GREEN, Style.BOLD))
            return 0
        print(paint(f"Token 已保存，但校验未通过: {st.message}", Style.YELLOW))
        return 1

    # 3. Official OIDC PKCE mode
    port = int(args.port or cfg.effective_redirect_port())
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    client_id = (args.client_id or cfg.effective_client_id()).strip()
    if not client_id:
        base = cfg.effective_base_url()
        print(paint("烧饼论坛 sb-cli 使用官方 OpenID Connect (PKCE) 授权登录：", Style.BOLD, Style.CYAN))
        print(f"  1. 登录后直接打开开发者页面: {paint(base + '/settings/developer/', Style.YELLOW)}")
        print("     （入口：右上角头像 -> 个人设置 -> 开发者应用；需满足邮箱已验证、注册满 30 天且 ≥ Lv.3）")
        print("  2. 点击创建应用（未审核应用即可供开发者本人立即使用，无需等待审核）")
        print("  3. 应用类型选「公开客户端（Public）」，勾选同意《开发者条款》")
        print(f"  4. 回调地址填写: {paint(redirect_uri, Style.YELLOW)}")
        print("  5. 论坛接口权限勾选: api:read、api:write（如需私信再勾 api:messages）")
        print(f"  * 已授权应用可在 {base}/settings/developer/apps/ 随时撤销。")
        print("")
        if not sys.stdin.isatty():
            print(paint("错误: 非交互模式下请通过 `--client-id <ID>` 指定应用 Client ID。", Style.RED), file=sys.stderr)
            return 1
        client_id = input("请输入应用的 Client ID: ").strip()
        if not client_id:
            print(paint("已取消登录。", Style.YELLOW))
            return 1

    scopes = args.scopes or (
        "openid profile api:read api:write offline_access"
        if args.no_messages
        else DEFAULT_SCOPES
    )

    endpoints = discover_oidc(cfg, timeout=args.timeout)
    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(24)

    code = ""
    if args.manual:
        auth_url = build_authorize_url(
            authorization_endpoint=endpoints.authorization_endpoint,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            state=state,
            scopes=scopes,
        )
        print(paint("\n请在浏览器中打开以下链接完成授权：", Style.BOLD, Style.CYAN))
        print(auth_url)
        print(paint("\n授权后浏览器会跳转到 127.0.0.1（页面打不开属正常），请复制地址栏完整链接或 code 粘贴到下方：", Style.DIM))
        raw = input("回调链接或 code: ").strip()
        try:
            code = parse_callback_input(raw, expected_state=state)
        except OAuthError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
    else:
        server = LoopbackCallbackServer(port=port, expected_state=state)
        try:
            server.start()
            redirect_uri = server.redirect_uri
            auth_url = build_authorize_url(
                authorization_endpoint=endpoints.authorization_endpoint,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=challenge,
                state=state,
                scopes=scopes,
            )
            print(paint("正在等待浏览器 OIDC 授权回调...", Style.CYAN))
            print(f"如未自动打开浏览器，请手动访问:\n  {auth_url}\n")
            if not args.no_browser:
                try:
                    webbrowser.open(auth_url)
                except Exception:
                    pass
            code = server.wait(timeout=180.0)
        except OSError as exc:
            print(paint(f"无法监听本地端口 {port} ({exc})，请改用 `--manual` 或 `--port`。", Style.RED), file=sys.stderr)
            return 1
        except OAuthError as exc:
            print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
            return 1
        finally:
            server.close()

    try:
        bundle = exchange_code_for_token(
            cfg=cfg,
            token_endpoint=endpoints.token_endpoint,
            client_id=client_id,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=verifier,
            client_secret=args.client_secret or cfg.client_secret,
            timeout=args.timeout,
        )
    except OAuthError as exc:
        print(paint(f"错误: {exc}", Style.RED), file=sys.stderr)
        return 1

    cfg.client_id = client_id
    if args.client_secret:
        cfg.client_secret = args.client_secret.strip()
    cfg.redirect_port = port
    apply_token_bundle(cfg, bundle)
    path = save_config(cfg)

    client = SBClient(cfg, timeout=args.timeout)
    try:
        me = client.fetch_me()
        print(paint(f"✓ 登录成功！欢迎回来，{me.username} (UID {me.uid}) · {me.points if me.points is not None else '-'} 烧饼", Style.GREEN, Style.BOLD))
    except SBError:
        print(paint(f"✓ 令牌已保存到 {path}", Style.GREEN))
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    cfg = load_config()
    if cfg.refresh_token:
        revoke_token(cfg=cfg, token=cfg.refresh_token)
    cfg.cookie = ""
    cfg.access_token = ""
    cfg.refresh_token = ""
    cfg.token_expires_at = 0.0
    save_config(cfg)
    print(paint("✓ 已登出并清除本地 Cookie 与登录令牌。", Style.GREEN))
    return 0


def cmd_categories(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    forums = None
    try:
        site = client.fetch_site()
        forums = site.forums
    except SBError:
        pass
    if args.json:
        print(json.dumps([f.to_dict() for f in forums] if forums else [], ensure_ascii=False, indent=2))
        return 0
    print(render_forums(forums))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = SBClient(cfg, timeout=args.timeout)
    forum_slug = normalize_forum(args.forum) if args.forum else ""
    kw_low = (args.keyword or "").strip().lower()
    interval = max(15, int(args.interval))
    seen: set[int] = set()
    first = True
    print(paint(f"正在监控烧饼论坛新帖（版块: {forum_short(forum_slug) if forum_slug else '全部'} | 关键词: {kw_low or '无'} | 每 {interval}s）...", Style.CYAN))
    try:
        while True:
            try:
                page = client.fetch_topics(forum=forum_slug, sort="post", limit=30)
                matched = [
                    t for t in page.topics
                    if t.topic_id not in seen and (not kw_low or kw_low in t.title.lower())
                ]
                for t in page.topics:
                    seen.add(t.topic_id)
                if not first and matched:
                    sys.stdout.write("\a")
                    sys.stdout.flush()
                    for t in reversed(matched):
                        print(f"[新帖][{forum_short(t.forum_slug, t.forum_name)}] {t.title} — {t.author.username} ({t.url})")
                first = False
            except SBError as exc:
                print(paint(f"监控拉取失败: {exc}", Style.YELLOW), file=sys.stderr)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止监控。")
        return 0


def cmd_config(args: argparse.Namespace) -> int:
    action = args.config_action or "show"
    if action == "clear":
        removed = clear_config()
        print(paint("✓ 已清除配置文件。" if removed else "配置文件不存在。", Style.GREEN))
        return 0
    cfg = load_config()
    if action == "import-curl":
        raw = _read_multiline_paste_prompt()
        if not raw.strip():
            print(paint("已取消导入。", Style.YELLOW))
            return 1
        return _import_cookie_from_text(cfg, raw, timeout=args.timeout)
    if action == "set":
        if args.base_url is not None:
            cfg.base_url = args.base_url.strip().rstrip("/") or DEFAULT_BASE_URL
        if args.proxy is not None:
            cfg.proxy = args.proxy.strip()
        if args.cookie is not None:
            cfg.cookie = args.cookie.strip()
        if args.ua is not None:
            cfg.user_agent = args.ua.strip()
        if args.client_id is not None:
            cfg.client_id = args.client_id.strip()
        if args.token is not None:
            cfg.access_token = args.token.strip()
            cfg.token_expires_at = 0.0
        if args.theme is not None:
            cfg.theme = args.theme
        if args.sort is not None:
            cfg.sort_by = args.sort
        if args.layout is not None:
            cfg.layout = args.layout
        if args.image_protocol is not None:
            cfg.image_protocol = args.image_protocol
        if args.redirect_port is not None:
            cfg.redirect_port = args.redirect_port
        path = save_config(cfg)
        print(paint(f"✓ 配置已保存到 {path}", Style.GREEN))
        return 0

    # show
    print(paint(f"配置文件: {get_config_path()}", Style.BOLD, Style.CYAN))
    print(f"  站点地址:   {cfg.effective_base_url()}")
    print(f"  认证模式:   {cfg.auth_mode()}")
    print(f"  Cookie:     {mask_cookie(cfg.effective_cookie())}")
    print(f"  User-Agent: {cfg.effective_user_agent()[:72]}")
    print(f"  代理设置:   {cfg.effective_proxy() or '(未设置)'}")
    print(f"  Client ID:  {cfg.effective_client_id() or '(未设置)'}")
    print(f"  AccessTok:  {mask_secret(cfg.effective_token())}")
    print(f"  RefreshTok: {mask_secret(cfg.refresh_token)}")
    print(f"  授权范围:   {cfg.scopes or '(未记录)'}")
    print(f"  回调端口:   {cfg.effective_redirect_port()}")
    print(f"  界面主题:   {cfg.effective_theme()}")
    print(f"  默认排序:   {cfg.effective_sort_by()}")
    print(f"  默认布局:   {cfg.effective_layout()}")
    print(f"  图片协议:   {cfg.effective_image_protocol()}")
    print(f"  日志路径:   {get_log_path()} ({format_byte_size(get_total_log_bytes())})")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        if args.check:
            info = check_for_updates(cfg=cfg, use_cache=False)
            if args.json:
                print(json.dumps(info.to_dict(), ensure_ascii=False, indent=2))
                return 0
            print(f"当前版本: {info.current_label()}")
            print(f"远端版本: {info.latest_label()}")
            print(paint(info.message, Style.YELLOW if info.has_update else Style.GREEN))
            return 0
        changed, msg, info = perform_update(cfg=cfg, force=args.force)
        if args.json:
            print(json.dumps({"updated": changed, "message": msg, "info": info.to_dict()}, ensure_ascii=False, indent=2))
            return 0
        print(paint(msg, Style.GREEN if changed else Style.CYAN))
        return 0
    except UpdateError as exc:
        print(paint(f"更新失败: {exc}", Style.RED), file=sys.stderr)
        return 1


# ── Argument Parser ──────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sb",
        description="烧饼论坛 (sb.sb) 轻量级命令行与全屏交互客户端（直接运行 `sb` 启动 TUI）",
    )
    parser.add_argument("-V", "--version", action="version", version=f"sb-cli {__version__}")
    parser.add_argument("--timeout", type=int, default=15, help="HTTP 请求超时秒数（默认 15）")
    sub = parser.add_subparsers(dest="command")

    # list
    p_list = sub.add_parser("list", aliases=["ls"], help="浏览帖子列表")
    p_list.add_argument("-f", "--forum", "-c", "--category", default="", help="版块 slug 或中文名（如 ai / 主机 / 水区）")
    p_list.add_argument("-s", "--sort", default="", help="排序: comment(最新回复) / post(最新发布)")
    p_list.add_argument("-k", "--kind", default="", help="专题: hot / featured / pinned / redpacket / bounty / poll / prize")
    p_list.add_argument("--following", action="store_true", help="查看关注的人的主题（需登录）")
    p_list.add_argument("--bookmarked", action="store_true", help="查看收藏的主题（需登录）")
    p_list.add_argument("--rss", action="store_true", help="强制使用 RSS 源拉取")
    p_list.add_argument("--snippet", action="store_true", help="显示摘要与链接")
    p_list.add_argument("-n", "--limit", type=int, default=30, help="每页数量（最多 50）")
    p_list.add_argument("--cursor", default="", help="分页游标")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")
    p_list.set_defaults(func=cmd_list)

    # search
    p_search = sub.add_parser("search", aliases=["s"], help="全站搜索帖子或用户（需登录）")
    p_search.add_argument("query", nargs="+", help="搜索关键词（至少 2 个字符）")
    p_search.add_argument("--field", default="title", choices=["title", "body", "reply", "user"], help="搜索范围")
    p_search.add_argument("-f", "--forum", default="", help="限定版块")
    p_search.add_argument("--snippet", action="store_true", help="显示摘要与链接")
    p_search.add_argument("-n", "--limit", type=int, default=30, help="每页数量")
    p_search.add_argument("--cursor", default="", help="分页游标")
    p_search.add_argument("--json", action="store_true", help="输出 JSON")
    p_search.set_defaults(func=cmd_search)

    # post
    p_post = sub.add_parser("post", aliases=["p", "t", "read"], help="查看帖子详情、回复或楼中楼")
    p_post.add_argument("target", help="列表编号(#1/1)、帖子 ID 或 sb.sb 链接（支持 30606#5 定位楼层）")
    p_post.add_argument("--layout", choices=["tree", "flat"], default="", help="布局: tree(楼中楼) / flat(简洁版)")
    p_post.add_argument("--order", choices=["asc", "desc"], default="", help="回复顺序: asc / desc")
    p_post.add_argument("-r", "--reply", type=int, default=None, help="定位到指定楼层号")
    p_post.add_argument("--reply-id", type=int, default=None, help="定位到指定回复 ID")
    p_post.add_argument("--floor", type=int, default=None, help="展开指定一级楼层的完整楼中楼")
    p_post.add_argument("--only-op", action="store_true", help="只看楼主")
    p_post.add_argument("--images", action="store_true", help="使用终端原生图片协议预览正文图片")
    p_post.add_argument("--image-protocol", choices=list(SUPPORTED_PROTOCOLS), default="", help="指定图片协议")
    p_post.add_argument("-n", "--limit", type=int, default=30, help="每页回复数")
    p_post.add_argument("--cursor", default="", help="分页游标")
    p_post.add_argument("--json", action="store_true", help="输出 JSON")
    p_post.set_defaults(func=cmd_post)

    # new
    p_new = sub.add_parser("new", help="发布新主题（需登录）")
    p_new.add_argument("-f", "--forum", "-c", "--category", required=True, help="目标版块（如 tech / ai / off-topic）")
    p_new.add_argument("-t", "--title", required=True, help="主题标题")
    p_new.add_argument("body", nargs="*", help="Markdown 正文（也可用 --file 或 -e）")
    p_new.add_argument("--file", default="", help="从文件读取正文（`-` 表示 stdin）")
    p_new.add_argument("-e", "--editor", action="store_true", help="使用 $EDITOR 编写正文")
    p_new.add_argument("--json", action="store_true", help="输出 JSON")
    p_new.set_defaults(func=cmd_new)

    # reply
    p_rep = sub.add_parser("reply", aliases=["comment"], help="回复主题或指定楼层（需登录）")
    p_rep.add_argument("target", help="列表编号、帖子 ID 或链接")
    p_rep.add_argument("body", nargs="*", help="回复正文")
    p_rep.add_argument("--to", "-f", type=int, default=None, help="回复指定楼层号（自动加 `@作者 #N `）")
    p_rep.add_argument("--file", default="", help="从文件读取正文（`-` 表示 stdin）")
    p_rep.add_argument("-e", "--editor", action="store_true", help="使用 $EDITOR 编写回复")
    p_rep.add_argument("--json", action="store_true", help="输出 JSON")
    p_rep.set_defaults(func=cmd_reply)

    # edit
    p_edit = sub.add_parser("edit", help="编辑自己的主题或回复（需登录）")
    p_edit.add_argument("target", nargs="?", default="", help="主题 ID（编辑回复时可省略并指定 --reply-id）")
    p_edit.add_argument("--reply-id", type=int, default=None, help="编辑指定 ID 的回复")
    p_edit.add_argument("-t", "--title", default="", help="新标题（仅编辑主题）")
    p_edit.add_argument("body", nargs="*", help="新正文")
    p_edit.add_argument("--file", default="", help="从文件读取正文")
    p_edit.add_argument("-e", "--editor", action="store_true", help="使用 $EDITOR 编辑")
    p_edit.set_defaults(func=cmd_edit)

    # delete
    p_del = sub.add_parser("delete", aliases=["rm"], help="删除自己的主题或回复（需登录）")
    p_del.add_argument("target", nargs="?", default="", help="主题 ID")
    p_del.add_argument("--reply-id", type=int, default=None, help="删除指定 ID 的回复")
    p_del.add_argument("--reason", default="", help="删除原因（版主删他人时必填）")
    p_del.add_argument("-y", "--yes", action="store_true", help="跳过二次确认")
    p_del.set_defaults(func=cmd_delete)

    # vote
    p_vote = sub.add_parser("vote", help="支持或反对主题（需登录）")
    p_vote.add_argument("target", help="帖子 ID 或编号")
    p_vote.add_argument("action", nargs="?", default="up", choices=["up", "down"], help="up(支持) / down(反对)")
    p_vote.set_defaults(func=cmd_vote)

    # light
    p_light = sub.add_parser("light", help="点亮或点灭回帖（需登录）")
    p_light.add_argument("reply_id", type=int, help="回帖 ID")
    p_light.add_argument("action", nargs="?", default="light", choices=["light", "unlight"], help="light / unlight")
    p_light.add_argument("--topic-id", type=int, help="回帖所属主题 ID（Cookie 模式必填）")
    p_light.set_defaults(func=cmd_light)

    # bookmark
    p_bm = sub.add_parser("bookmark", aliases=["bm"], help="收藏或取消收藏主题/回帖（需登录）")
    p_bm.add_argument("target", nargs="?", default="", help="帖子 ID 或编号")
    p_bm.add_argument("--reply-id", type=int, default=None, help="收藏指定 ID 的回帖")
    p_bm.add_argument("--off", action="store_true", help="取消收藏")
    p_bm.set_defaults(func=cmd_bookmark)

    # user
    p_user = sub.add_parser("user", aliases=["u"], help="查看用户资料、主题、回帖或关注/拉黑")
    p_user.add_argument("uid", type=int, help="用户 UID")
    p_user.add_argument("-t", "--tab", default="topics", choices=["profile", "topics", "replies", "followers", "following"], help="查看标签")
    p_user.add_argument("-f", "--forum", default="", help="按版块筛选主题（如 off-topic / 水区）")
    p_user.add_argument("--follow", action="store_true", help="关注该用户")
    p_user.add_argument("--unfollow", action="store_true", help="取消关注")
    p_user.add_argument("--block", action="store_true", help="拉黑该用户")
    p_user.add_argument("--unblock", action="store_true", help="解除拉黑")
    p_user.add_argument("-n", "--limit", type=int, default=20, help="条数上限")
    p_user.add_argument("--cursor", default="", help="分页游标")
    p_user.add_argument("--json", action="store_true", help="输出 JSON")
    p_user.set_defaults(func=cmd_user)

    # whoami
    p_me = sub.add_parser("whoami", aliases=["me"], help="查看当前登录账号状态、烧饼与钱包")
    p_me.add_argument("--json", action="store_true", help="输出 JSON")
    p_me.set_defaults(func=cmd_whoami)

    # points
    p_pts = sub.add_parser("points", help="查看烧饼收支明细（需登录）")
    p_pts.add_argument("-n", "--limit", type=int, default=30, help="条数")
    p_pts.add_argument("--cursor", default="", help="分页游标")
    p_pts.add_argument("--json", action="store_true", help="输出 JSON")
    p_pts.set_defaults(func=cmd_points)

    # notify
    p_not = sub.add_parser("notify", help="查看通知中心、全部标已读或实时监听")
    p_not.add_argument("--kinds", default="", help="逗号分隔类别（reply,mention,like,light,points,invite,system）")
    p_not.add_argument("--read", action="store_true", help="将全部通知标为已读")
    p_not.add_argument("--watch", action="store_true", help="持续轮询监听新通知")
    p_not.add_argument("--desktop", action="store_true", help="配合 --watch 发送桌面通知")
    p_not.add_argument("--interval", type=int, default=60, help="监听间隔秒数（默认 60）")
    p_not.add_argument("-n", "--limit", type=int, default=30, help="条数")
    p_not.add_argument("--cursor", default="", help="分页游标")
    p_not.add_argument("--json", action="store_true", help="输出 JSON")
    p_not.set_defaults(func=cmd_notify)

    # dm
    p_dm = sub.add_parser("dm", aliases=["messages", "msg"], help="私信会话查看与发送（需 api:messages 权限）")
    dm_sub = p_dm.add_subparsers(dest="dm_action")
    p_dm_ls = dm_sub.add_parser("list", help="列出会话")
    p_dm_ls.add_argument("--json", action="store_true")
    p_dm_r = dm_sub.add_parser("read", help="查看指定会话")
    p_dm_r.add_argument("target", help="会话 token、列表序号或对方 UID")
    p_dm_r.add_argument("--before", type=int, default=None, help="加载更早消息的 oldest_id")
    p_dm_r.add_argument("-n", "--limit", type=int, default=40)
    p_dm_r.add_argument("--json", action="store_true")
    p_dm_s = dm_sub.add_parser("send", help="发送私信")
    p_dm_s.add_argument("target", help="会话 token 或对方 UID")
    p_dm_s.add_argument("content", nargs="+", help="私信内容")
    p_dm_s.add_argument("--reply-to", type=int, default=None, help="引用的消息 ID")
    p_dm_s.add_argument("--json", action="store_true")
    p_dm_pin = dm_sub.add_parser("pin", help="置顶/取消置顶会话")
    p_dm_pin.add_argument("target", help="会话 token")
    p_dm_pin.add_argument("--off", action="store_true", help="取消置顶")
    dm_sub.add_parser("read-all", help="全部私信标为已读")
    p_dm.add_argument("--json", action="store_true", help="输出 JSON")
    p_dm.set_defaults(func=cmd_dm)

    # checkin
    p_chk = sub.add_parser("checkin", help="每日签到（支持官方端接口，会员应用将提示网页签到地址）")
    p_chk.add_argument("-m", "--message", default="", help="签到留言")
    p_chk.add_argument("--crit-card", action="store_true", help="使用暴击卡")
    p_chk.add_argument("--status", dest="status_only", action="store_true", help="仅查看签到状态")
    p_chk.add_argument("--json", action="store_true", help="输出 JSON")
    p_chk.set_defaults(func=cmd_checkin)

    # login / logout
    p_login = sub.add_parser("login", help="导入浏览器 Cookie/cURL 登录（默认）或使用 OIDC PKCE 登录")
    p_login.add_argument("--cookie", default="", help="直接传入浏览器 Cookie 或 Copy as cURL 文本")
    p_login.add_argument("--curl", action="store_true", help="交互粘贴浏览器 Copy as cURL (bash)")
    p_login.add_argument("--oidc", action="store_true", help="使用官方 OpenID Connect (PKCE) 授权登录")
    p_login.add_argument("--client-id", default="", help="OIDC 应用 Client ID（https://sb.sb/settings/developer/）")
    p_login.add_argument("--client-secret", default="", help="机密客户端 Secret（公开客户端留空）")
    p_login.add_argument("--port", type=int, default=0, help=f"本地回调端口（默认 {DEFAULT_REDIRECT_PORT}）")
    p_login.add_argument("--scopes", default="", help="自定义 OIDC scopes")
    p_login.add_argument("--no-messages", action="store_true", help="不申请 api:messages 私信权限")
    p_login.add_argument("--manual", action="store_true", help="无头服务器模式：手动粘贴回调链接或 code")
    p_login.add_argument("--no-browser", action="store_true", help="不自动打开系统浏览器")
    p_login.add_argument("--token", default="", help="直接设置 Bearer Token / API Key")
    p_login.set_defaults(func=cmd_login)

    p_logout = sub.add_parser("logout", help="登出并清除本地 Cookie 与令牌")
    p_logout.set_defaults(func=cmd_logout)

    # categories / forums
    p_cat = sub.add_parser("categories", aliases=["forums", "cats"], help="列出烧饼论坛全部版块与专题")
    p_cat.add_argument("--json", action="store_true", help="输出 JSON")
    p_cat.set_defaults(func=cmd_categories)

    # watch
    p_watch = sub.add_parser("watch", help="持续监控新帖")
    p_watch.add_argument("-f", "--forum", default="", help="限定版块")
    p_watch.add_argument("-k", "--keyword", default="", help="标题关键词过滤")
    p_watch.add_argument("--interval", type=int, default=60, help="检查间隔秒数（默认 60）")
    p_watch.set_defaults(func=cmd_watch)

    # config
    p_cfg = sub.add_parser("config", help="查看、修改、导入 cURL/Cookie 或清除本地配置")
    cfg_sub = p_cfg.add_subparsers(dest="config_action")
    cfg_sub.add_parser("show", help="查看当前配置")
    cfg_sub.add_parser("import-curl", help="从浏览器 Copy as cURL (bash) 导入 Cookie 与 User-Agent")
    cfg_sub.add_parser("clear", help="清除配置文件")
    p_cfg_set = cfg_sub.add_parser("set", help="修改配置项")
    p_cfg_set.add_argument("--base-url", default=None)
    p_cfg_set.add_argument("--proxy", default=None)
    p_cfg_set.add_argument("--cookie", default=None)
    p_cfg_set.add_argument("--ua", default=None)
    p_cfg_set.add_argument("--client-id", default=None)
    p_cfg_set.add_argument("--token", default=None)
    p_cfg_set.add_argument("--theme", choices=["auto", "light", "dark"], default=None)
    p_cfg_set.add_argument("--sort", choices=["comment", "post"], default=None)
    p_cfg_set.add_argument("--layout", choices=["tree", "flat"], default=None)
    p_cfg_set.add_argument("--image-protocol", choices=list(SUPPORTED_PROTOCOLS), default=None)
    p_cfg_set.add_argument("--redirect-port", type=int, default=None)
    p_cfg.set_defaults(func=cmd_config)

    # update
    p_upd = sub.add_parser("update", help="检查更新并一键升级 sb-cli")
    p_upd.add_argument("--check", action="store_true", help="仅检查是否有新版本")
    p_upd.add_argument("--force", action="store_true", help="强制重新覆盖更新")
    p_upd.add_argument("--json", action="store_true", help="输出 JSON")
    p_upd.set_defaults(func=cmd_update)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        from sb_cli.tui import run_tui

        return run_tui()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
