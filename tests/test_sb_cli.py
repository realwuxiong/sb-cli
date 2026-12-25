"""Unit tests for sb-cli (烧饼论坛 CLI & TUI)."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sb_cli.auth import (
    OAuthError,
    TokenBundle,
    apply_token_bundle,
    build_authorize_url,
    generate_pkce_pair,
    parse_callback_input,
)
from sb_cli.cli import build_parser, main
from sb_cli.client import (
    AuthRequiredError,
    PostingNoticeRequiredError,
    RateLimitError,
    SBClient,
    SBError,
    ScopeError,
)
from sb_cli.config import (
    Config,
    append_cli_log,
    clear_config,
    extract_headers_from_curl,
    get_total_log_bytes,
    load_config,
    mask_cookie,
    mask_secret,
    merge_cookie_header,
    read_cli_logs,
    save_config,
)
from sb_cli.web import (
    extract_forms_from_html,
    parse_logged_in_user_html,
    parse_web_conversations_html,
    parse_web_dm_thread_html,
    parse_web_topic_html,
    parse_web_topic_list_html,
)
from sb_cli.parsers import (
    extract_topic_id,
    extract_topic_target,
    html_to_markdown,
    normalize_forum,
    normalize_kind,
    normalize_sort,
    parse_me_profile,
    parse_notifications,
    parse_rss_feed,
    parse_topic_detail,
    parse_topic_list,
)
from sb_cli.tui import SBApp, _TerminalInput, detect_env_theme, filter_slash_commands, parse_osc11_theme
from sb_cli.ui import (
    render_me_dashboard,
    render_notifications,
    render_topic_detail,
    render_topic_list,
)
from sb_cli.updater import extract_version_from_init, is_newer_version


class TestConfigAndLogs(unittest.TestCase):
    def test_save_load_clear_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = Config(
                client_id="cid_test",
                access_token="tok_1234567890abcdef",
                refresh_token="ref_1234567890abcdef",
                theme="dark",
                sort_by="post",
                layout="flat",
                redirect_port=19999,
            )
            save_config(cfg, path=cfg_path)
            loaded = load_config(path=cfg_path)
            self.assertEqual(loaded.client_id, "cid_test")
            self.assertEqual(loaded.access_token, "tok_1234567890abcdef")
            self.assertEqual(loaded.theme, "dark")
            self.assertEqual(loaded.sort_by, "post")
            self.assertEqual(loaded.layout, "flat")
            self.assertEqual(loaded.redirect_port, 19999)
            self.assertIn("...", mask_secret(loaded.access_token))
            self.assertTrue(clear_config(path=cfg_path))
            self.assertFalse(cfg_path.exists())

    def test_bounded_log_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "sb.log"
            for i in range(40):
                append_cli_log("test", "ok", f"line-{i}-" + ("x" * 60), path=log_path, max_total_bytes=1024)
            self.assertLessEqual(get_total_log_bytes(log_path=log_path), 1024)
            tail = read_cli_logs(5, path=log_path)
            self.assertTrue(any("line-39" in ln for ln in tail))


class TestOIDCAuth(unittest.TestCase):
    def test_pkce_and_authorize_url(self) -> None:
        v, c = generate_pkce_pair()
        self.assertGreaterEqual(len(v), 43)
        self.assertNotIn("=", c)
        url = build_authorize_url(
            authorization_endpoint="https://sb.sb/oidc/authorize",
            client_id="my-app",
            redirect_uri="http://127.0.0.1:18423/callback",
            code_challenge=c,
            state="st123",
        )
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("client_id=my-app", url)
        self.assertIn("state=st123", url)

    def test_parse_callback_input(self) -> None:
        code = parse_callback_input("http://127.0.0.1:18423/callback?code=abc999&state=st1", expected_state="st1")
        self.assertEqual(code, "abc999")
        self.assertEqual(parse_callback_input("raw_code_only"), "raw_code_only")
        with self.assertRaises(OAuthError):
            parse_callback_input("http://127.0.0.1:18423/callback?code=x&state=wrong", expected_state="st1")
        with self.assertRaises(OAuthError):
            parse_callback_input("http://127.0.0.1:18423/callback?error=access_denied&error_description=no")

    def test_apply_token_bundle(self) -> None:
        cfg = Config()
        bundle = TokenBundle(access_token="at1", refresh_token="rt1", expires_in=900, scope="api:read api:write")
        apply_token_bundle(cfg, bundle)
        self.assertEqual(cfg.access_token, "at1")
        self.assertEqual(cfg.refresh_token, "rt1")
        self.assertGreater(cfg.token_expires_at, time.time() + 800)


class TestParsersAndHTMLToMarkdown(unittest.TestCase):
    def test_normalizers_and_extractors(self) -> None:
        self.assertEqual(normalize_forum("水区"), "off-topic")
        self.assertEqual(normalize_forum("AI"), "ai")
        self.assertEqual(normalize_forum("全部"), "")
        self.assertEqual(normalize_kind("今日热议"), "hot")
        self.assertEqual(normalize_kind("红包"), "redpacket")
        self.assertEqual(normalize_sort("最新发布"), "post")
        self.assertEqual(normalize_sort("reply"), "comment")
        self.assertEqual(extract_topic_id("30606#12"), (30606, 12))
        self.assertEqual(extract_topic_id("https://sb.sb/t/30606/?reply=5"), (30606, 5))

    def test_html_to_markdown(self) -> None:
        sample = (
            '<h2>标题测试</h2>'
            '<p>你好 <strong>烧饼</strong> 和 <a href="/u/1/">@Showfom</a> '
            '<img class="twemoji" alt="🎉" src="https://sb.sb.sb/twemoji/1f389.svg"> '
            '<img class="smoji" alt="狗头" src="https://sb.sb.sb/smoji/doge.webp"></p>'
            '<blockquote><p>引用一句</p></blockquote>'
            '<pre><code class="language-python">print(123)</code></pre>'
            '<p><img src="https://imgcache.net/pic1.webp" alt="截图"></p>'
        )
        md, imgs = html_to_markdown(sample, base_url="https://sb.sb")
        self.assertIn("## 标题测试", md)
        self.assertIn("**烧饼**", md)
        self.assertIn("@Showfom", md)
        self.assertIn("🎉", md)
        self.assertIn("[狗头]", md)
        self.assertIn("> 引用一句", md)
        self.assertIn("```python", md)
        self.assertIn("print(123)", md)
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0].url, "https://imgcache.net/pic1.webp")

    def test_parse_topic_detail_and_render(self) -> None:
        payload = {
            "id": 30606,
            "title": "测试主题",
            "url": "/t/30606/",
            "forum": {"id": 10, "slug": "invest", "name": "投资"},
            "author": {"uid": 1050, "username": "ER", "level": 16, "level_name": "讨论达人"},
            "body_html": "<p>主楼正文内容</p>",
            "created_at": "2026-12-24T01:32:47Z",
            "reply_count": 2,
            "floor_count": 1,
            "view_count": 88,
            "like_count": 5,
            "layout": "tree",
            "floors": [
                {
                    "id": 513025,
                    "no": 1,
                    "author": {"uid": 5555, "username": "早点睡", "level": 14},
                    "body_html": "<p>一楼沙发</p>",
                    "created_at": "2026-12-24T01:33:00Z",
                    "light_count": 3,
                    "is_op": False,
                    "box": {
                        "total": 1,
                        "replies": [
                            {
                                "id": 513060,
                                "no": 2,
                                "parent_no": 1,
                                "root_no": 1,
                                "author": {"uid": 1050, "username": "ER"},
                                "body_html": "<p>楼中楼回复</p>",
                                "created_at": "2026-12-24T01:35:00Z",
                                "is_op": True,
                            }
                        ],
                    },
                }
            ],
        }
        detail = parse_topic_detail(payload)
        self.assertEqual(detail.topic_id, 30606)
        self.assertEqual(len(detail.replies), 1)
        self.assertIsNotNone(detail.replies[0].box)
        self.assertEqual(len(detail.replies[0].box.replies), 1)
        rendered = render_topic_detail(detail)
        self.assertIn("测试主题", rendered)
        self.assertIn("主楼正文内容", rendered)
        self.assertIn("楼中楼回复", rendered)

    def test_parse_rss_feed(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
          <channel>
            <item>
              <title>RSS 测试贴</title>
              <link>https://sb.sb/t/30766/</link>
              <description>简介正文</description>
              <dc:creator>tester</dc:creator>
              <category>水区</category>
              <pubDate>Thu, 24 Dec 2026 05:58:47 +0000</pubDate>
            </item>
          </channel>
        </rss>"""
        items = parse_rss_feed(xml)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].topic_id, 30766)
        self.assertEqual(items[0].forum_slug, "off-topic")
        rendered = render_topic_list(items, show_snippet=True)
        self.assertIn("RSS 测试贴", rendered)


class TestClientAndErrors(unittest.TestCase):
    def test_auto_refresh_on_401(self) -> None:
        cfg = Config(client_id="cid", access_token="old_tok", refresh_token="rt_1")
        client = SBClient(cfg, persist_tokens=False)

        calls: list[str] = []

        def fake_raw(url: str, *, method: str = "GET", data=None, headers=None):
            calls.append(headers.get("Authorization", ""))
            if len(calls) == 1:
                return 401, {}, json.dumps({"error": "invalid_token", "error_description": "expired"})
            return 200, {}, json.dumps({"uid": 42, "username": "wuxiong", "points": 100, "growth": 500})

        with mock.patch.object(client, "_raw_request", side_effect=fake_raw), mock.patch(
            "sb_cli.client.refresh_access_token",
            return_value=TokenBundle(access_token="new_tok", refresh_token="rt_2", expires_in=900),
        ):
            me = client.fetch_me()
            self.assertEqual(me.username, "wuxiong")
            self.assertEqual(cfg.access_token, "new_tok")
            self.assertEqual(cfg.refresh_token, "rt_2")
            self.assertEqual(calls, ["Bearer old_tok", "Bearer new_tok"])

    def test_specific_error_mapping(self) -> None:
        cfg = Config(access_token="tok")
        client = SBClient(cfg, persist_tokens=False)

        with mock.patch.object(
            client,
            "_raw_request",
            return_value=(403, {}, json.dumps({"error": "posting_notice_required", "error_description": "先读提示"})),
        ):
            with self.assertRaises(PostingNoticeRequiredError):
                client.create_topic(forum="off-topic", title="T", body="B")

        with mock.patch.object(
            client,
            "_raw_request",
            return_value=(403, {}, json.dumps({"error": "client_not_first_party", "error_description": "官方专用"})),
        ):
            with self.assertRaises(ScopeError):
                client.do_checkin()

        with mock.patch.object(
            client,
            "_raw_request",
            return_value=(429, {}, json.dumps({"error": "too_soon", "error_description": "太快了", "retry_after": 5})),
        ):
            with self.assertRaises(RateLimitError) as ctx:
                client.post_reply(1, "hi")
            self.assertEqual(ctx.exception.retry_after, 5)


class TestTUIAndCLIHelpers(unittest.TestCase):
    def test_theme_and_slash_filter(self) -> None:
        self.assertEqual(parse_osc11_theme("\x1b]11;rgb:ffff/ffff/ffff\x07"), "light")
        self.assertEqual(parse_osc11_theme("\x1b]11;rgb:1010/1010/1212\x07"), "dark")
        self.assertEqual(detect_env_theme({"COLORFGBG": "0;15"}), "light")
        self.assertEqual(detect_env_theme({"COLORFGBG": "15;0"}), "dark")
        cmds = filter_slash_commands("/for")
        self.assertTrue(any(c.cmd == "/forum" for c in cmds))

    def test_tui_slash_commands_offline(self) -> None:
        app = SBApp(cfg=Config())
        app.execute_input("/help")
        self.assertEqual(app.view, "help")
        app.execute_input("/back")
        self.assertEqual(app.view, "list")
        app.execute_input("/op on")
        self.assertTrue(app.post_only_op)
        app.execute_input("/exit")
        self.assertFalse(app.running)

    def test_tui_render_uses_absolute_rows_no_raw_newlines(self) -> None:
        app = SBApp(cfg=Config())
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch(
            "shutil.get_terminal_size", return_value=os.terminal_size((100, 24))
        ):
            app.render()
        out = buf.getvalue()
        self.assertNotIn("\n", out)
        self.assertIn("\x1b[1;1H", out)
        self.assertIn("\x1b[24;1H", out)
        self.assertIn("╭", out)
        self.assertIn("╮", out)
        self.assertIn("\x1b[?7l", out)
        self.assertIn("\x1b[?7h", out)

    def test_tui_submit_reply_scrolls_to_new_reply_at_bottom(self) -> None:
        from sb_cli.client import ActionResult
        from sb_cli.parsers import ReplyItem, TopicDetail, UserBrief

        app = SBApp(cfg=Config())
        replies = [
            ReplyItem(id=100 + i, no=i, author=UserBrief(uid=i, username=f"u{i}"), body_md=f"回复内容 {i}")
            for i in range(1, 25)
        ]
        detail = TopicDetail(topic_id=999, title="长帖测试", body_md="主楼", replies=replies, reply_count=24)
        app.current_topic = detail
        app.view = "post"
        with mock.patch.object(
            app.client,
            "post_reply",
            return_value=ActionResult(ok=True, message="回复成功", data={"url": "/t/999/?reply=24"}),
        ), mock.patch.object(app.client, "fetch_topic", return_value=detail) as m_fetch:
            app._submit_reply("我刚发的新回复")
            m_fetch.assert_called_once()
            self.assertEqual(m_fetch.call_args.kwargs.get("reply"), 24)
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch(
                "shutil.get_terminal_size", return_value=os.terminal_size((100, 20))
            ):
                app.render()
            self.assertGreater(app.post_scroll, 0)

    def test_terminal_input_handles_split_and_concatenated_sgr_mouse(self) -> None:
        ti = _TerminalInput(-1)
        # Multiple SGR wheel events (vertical + horizontal) and left/right clicks split mid-sequence
        ev1 = ti.feed_bytes(b"\x1b[<65;80;15M\x1b[<65;80;")
        ev2 = ti.feed_bytes(b"15M\x1b[<66;10;5M\x1b[<67;10;5M\x1b[<0;12;5M\x1b[<2;12;5M\x1b[<0;12;5m")
        all_ev = ev1 + ev2
        self.assertEqual(
            all_ev,
            [
                ("key", "WHEEL_DOWN"),
                ("key", "WHEEL_DOWN"),
                ("key", "WHEEL_LEFT"),
                ("key", "WHEEL_RIGHT"),
                ("mouse_click", (12, 5)),
                ("mouse_right_click", (12, 5)),
            ],
        )
        self.assertFalse(any(k == "char" for k, _ in all_ev))

    def test_tui_mouse_click_and_wheel_interactions(self) -> None:
        app = SBApp(cfg=Config())
        from sb_cli.parsers import TopicSummary, UserBrief

        app.topics = [
            TopicSummary(topic_id=100 + i, title=f"帖子 {i}", forum_slug="ai", forum_name="AI", author=UserBrief(uid=10 + i, username=f"u{i}"))
            for i in range(10)
        ]
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((100, 24))):
            app.render()
        # Wheel down moves selection by 3
        app._handle_event("key", "WHEEL_DOWN")
        self.assertEqual(app.list_sel, 3)
        app._handle_event("key", "WHEEL_UP")
        self.assertEqual(app.list_sel, 0)
        # Clicking row 4 (index 0, already selected) opens topic 100
        with mock.patch.object(app, "open_topic") as m_open:
            app._handle_event("mouse_click", (20, 4))
            m_open.assert_called_once_with(100)
        # Right click in subview goes back to list
        app.view = "help"
        app.view_stack = ["list"]
        app._handle_event("mouse_right_click", (10, 10))
        self.assertEqual(app.view, "list")

    def test_tui_inline_image_probe_and_rendering(self) -> None:
        from sb_cli.images import EncodedImage
        from sb_cli.parsers import PostImage, TopicDetail

        ti = _TerminalInput(-1)
        # Kitty APC reply + Sixel DA1 reply
        ev_k = ti.feed_bytes(b"\x1b_Gi=31337;OK\x1b\\")
        ev_s = ti.feed_bytes(b"\x1b[?62;4;22c")
        self.assertEqual(ev_k[0][0], "osc")
        self.assertEqual(ev_s[0][0], "da1")

        app = SBApp(cfg=Config(image_protocol="kitty"))
        img = PostImage(index=1, url="https://imgcache.net/demo.webp", alt="demo", floor="#0 楼主")
        app.current_topic = TopicDetail(
            topic_id=123,
            title="带图测试帖",
            body_md="正文\n\n![demo](https://imgcache.net/demo.webp)",
            images=[img],
        )
        app.view = "post"
        mc, mr = app._inline_image_box(cols=100, rows=30)
        app._inline_images[(img.url, "kitty", mc, mr)] = EncodedImage(
            payload="\x1b_Gf=100;DEMO\x1b\\", cols=20, rows=4, protocol="kitty", fmt="webp", size_bytes=128
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch(
            "shutil.get_terminal_size", return_value=os.terminal_size((100, 30))
        ), mock.patch("sys.stdout.isatty", return_value=True):
            app.render()
        out = buf.getvalue()
        # Native graphics must be emitted AFTER ending DECSET 2026
        self.assertIn("\x1b[?2026l", out)
        self.assertIn("\x1b_Gf=100;DEMO\x1b\\", out)
        self.assertGreater(out.index("\x1b_Gf=100;DEMO\x1b\\"), out.index("\x1b[?2026l"))

        # Verify _probe_osc11 handles bytes returned by terminal_probe_sequences() without TypeError
        app2 = SBApp(cfg=Config(theme="auto", image_protocol="auto"))
        probe_buf = io.StringIO()
        fake_in = mock.MagicMock()
        fake_in.read_events.return_value = []
        with mock.patch("sys.stdout", probe_buf):
            app2._probe_osc11(fake_in)
        self.assertIn("\x1b]11;?\x07", probe_buf.getvalue())
        self.assertIn("\x1b_Gi=31", probe_buf.getvalue())

    def test_updater_version_helpers(self) -> None:
        self.assertEqual(extract_version_from_init('__version__ = "0.2.3"'), "0.2.3")
        self.assertTrue(is_newer_version("0.2.0", "0.1.9"))
        self.assertFalse(is_newer_version("0.1.0", "0.1.0"))

    def test_cli_parser_and_dashboard_render(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["list", "-f", "ai", "-k", "hot", "-n", "10"])
        self.assertEqual(args.forum, "ai")
        self.assertEqual(args.kind, "hot")
        self.assertEqual(args.limit, 10)

        me = parse_me_profile(
            {
                "uid": 88,
                "username": "bing",
                "level": 10,
                "level_name": "老烧饼",
                "points": 250,
                "growth": 999,
                "unread_notifications": 2,
                "unread_messages": 1,
                "checkin": {"checked_today": True, "streak": 7},
                "wallets": {"dami": 100, "maodou": 500},
            }
        )
        out = render_me_dashboard(me)
        self.assertIn("bing", out)
        self.assertIn("250", out)
        self.assertIn("大米 100", out)

        np = parse_notifications(
            {
                "unread": 1,
                "total": 1,
                "unread_by_kind": {"reply": 1},
                "notifications": [
                    {
                        "id": 10,
                        "kind": "reply",
                        "kind_label": "回复",
                        "content": "回复了你的主题",
                        "sender": {"uid": 1, "username": "Showfom"},
                        "read": False,
                        "created_at": "2026-12-24T05:00:00Z",
                        "topic": {"id": 30606, "title": "测试", "reply_no": 3},
                    }
                ],
            }
        )
        nout = render_notifications(np)
        self.assertIn("Showfom", nout)
        self.assertIn("测试", nout)


class TestCookieWebMode(unittest.TestCase):
    def test_notification_targets_and_identity_survive_reordering(self) -> None:
        from sb_cli.web import parse_web_notifications_html

        first = (
            '<li class="post-item notification-item notification-unread">'
            '<span class="notification-kind">提及</span>'
            '<a href="/t/123/?view=tree&amp;reply_id=876#reply-19">目标帖子</a>'
            '<time datetime="2026-12-24T01:00:00Z"></time>'
        )
        second = (
            '<li class="post-item notification-item">'
            '<span class="notification-kind">回复</span>'
            '<a href="/t/456/#post-987">另一个帖子</a>'
        )
        item = parse_web_notifications_html(first).notifications[0]
        older, reordered = parse_web_notifications_html(second + first).notifications
        self.assertEqual(item.id, reordered.id)
        self.assertNotEqual(item.id, older.id)
        self.assertEqual((item.topic_id, item.reply_no, item.reply_id), (123, 19, 876))
        self.assertEqual((older.topic_id, older.reply_no, older.reply_id), (456, None, 987))
        self.assertFalse(item.read)
        self.assertTrue(older.read)
        self.assertIn("&reply_id=876", item.topic_url)
        self.assertEqual(extract_topic_target("/t/123?reply_id=876"), (123, None, 876))

        api_page = parse_notifications({
            "notifications": [{"id": 1, "kind": "mention", "topic": {"url": "/t/123/?reply_id=876"}}],
        })
        self.assertEqual((api_page.notifications[0].topic_id, api_page.notifications[0].reply_id), (123, 876))

    def test_locked_topic_keeps_notification_reply_id(self) -> None:
        client = SBClient(Config(cookie="__Host-bbs_session=test"), persist_tokens=False)
        html = """
        <li class="post-item post-entry" id="post-100" data-reply-no="0">
        <li class="post-item post-entry post-highlight" id="post-876" data-reply-no="19">
        <div class="post-content">匹配的回复</div><div class="post-actions"></div>
        """
        url = "https://sb.sb/t/123/?reply_id=876"
        with mock.patch.object(client, "_api_request", return_value={"id": 123, "locked": True}), mock.patch.object(
            client._web, "_request", return_value=(200, url, None, html),
        ) as request:
            detail = client.fetch_topic(123, reply_id=876)
        request.assert_called_once_with("/t/123/?reply_id=876")
        reply = detail.find_reply(reply_id=876)
        self.assertIsNotNone(reply)
        self.assertEqual(reply.no, 19)

    def test_enter_on_mention_focuses_nested_reply_under_op_filter(self) -> None:
        from sb_cli.parsers import FloorBox, NotificationItem, NotificationPage, ReplyItem, TopicDetail

        app = SBApp(cfg=Config(image_protocol="none"))
        app.view = "notify"
        app.post_only_op = True
        app.notify_page = NotificationPage(notifications=[
            NotificationItem(1, "mention", "提及", "", topic_id=123, reply_id=876),
        ])
        target = ReplyItem(id=876, no=19, body_md="这是被提及的回复。\n\n这一段也要显示。")
        detail = TopicDetail(
            topic_id=123, title="测试", body_md="\n\n".join(["主题正文"] * 30),
            replies=[ReplyItem(id=789, no=15, box=FloorBox(replies=[target], total=1))],
        )
        with mock.patch.object(app.client, "fetch_topic", return_value=detail) as fetch:
            app._handle_event("key", "ENTER")
        self.assertEqual(fetch.call_args.kwargs["reply_id"], 876)
        body = "\n".join(app._render_body_lines(90, 18))
        self.assertGreater(app.post_scroll, 0)
        self.assertIn("▸", body)
        self.assertIn("这一段也要显示", body)
        self.assertIn("定位 #19", app.status_msg)
        app._go_back()
        self.assertEqual(app.view, "notify")

    def test_failed_notification_tab_preserves_selection(self) -> None:
        from sb_cli.client import SBError

        app = SBApp(cfg=Config())
        app.view = "notify"
        app.notify_sel = 3
        with mock.patch.object(app.client, "fetch_conversations", side_effect=SBError("offline")):
            app.open_notifications("dm")
        self.assertEqual(app.notify_tab, "all")
        self.assertEqual(app.notify_sel, 3)
        self.assertEqual(app.status_level, "err")

    def test_extract_curl_and_merge_cookies(self) -> None:
        curl_cmd = (
            "curl 'https://sb.sb/' \\\n"
            "  -H 'user-agent: Mozilla/5.0 TestBrowser' \\\n"
            "  -b '__Host-bbs_session=sess123456; __Host-bbs_csrf=oldcsrf'"
        )
        ck, ua = extract_headers_from_curl(curl_cmd)
        self.assertIn("__Host-bbs_session=sess123456", ck)
        self.assertEqual(ua, "Mozilla/5.0 TestBrowser")
        self.assertIn("...", mask_cookie(ck))

        merged = merge_cookie_header(ck, ["__Host-bbs_csrf=newcsrf; Path=/; HttpOnly; Secure"])
        self.assertIn("__Host-bbs_session=sess123456", merged)
        self.assertIn("__Host-bbs_csrf=newcsrf", merged)
        self.assertNotIn("oldcsrf", merged)

        # Raw cookie paste without curl prefix
        ck2, ua2 = extract_headers_from_curl("Cookie: a=1; b=2")
        self.assertEqual(ck2, "a=1; b=2")
        self.assertEqual(ua2, "")

    def test_form_extractor_and_web_parsers(self) -> None:
        sample_html = """
        <script>window.BBS_UID=1050;</script>
        <div class="nav-user"><span class="nav-user-name">ER</span><span class="notify-badge">3</span></div>
        <div class="card sidebar-card user-card"><div><div>
          <a class="user-name" href="/u/1050/">ER</a>
          <span class="level-badge-n">Lv.16</span>
          <div class="user-stats">
            <span class="user-stat-label">烧饼</span><span class="user-stat-value">1271</span>
            <span class="user-stat-label">成长值</span><span class="user-stat-value">1870</span>
          </div>
        </div></div></div>
        <form id="reply-form" method="post" action="/t/30606/reply/">
          <input type="hidden" name="_csrf" value="tok_xyz">
          <textarea name="body"></textarea>
        </form>
        """
        me = parse_logged_in_user_html(sample_html)
        self.assertIsNotNone(me)
        assert me is not None
        self.assertEqual(me.uid, 1050)
        self.assertEqual(me.username, "ER")
        self.assertEqual(me.level, 16)
        self.assertEqual(me.points, 1271)
        self.assertEqual(me.growth, 1870)
        self.assertEqual(me.unread_notifications, 3)

        forms = extract_forms_from_html(sample_html)
        self.assertEqual(len(forms), 1)
        self.assertEqual(forms[0].action, "/t/30606/reply/")
        self.assertEqual(forms[0].fields["_csrf"], "tok_xyz")
        self.assertIn("body", forms[0].textareas)

        list_html = """
        <li class="post-item"><div class="post-body">
          <a class="post-title" href="/t/30606/">测试搜索结果</a>
          <span class="post-meta-author"><a href="/u/1050/">ER</a></span>
          <a class="post-forum-badge" href="/go/invest/">投资</a>
          <span class="post-meta-views">99</span>
          <span class="post-meta-replies">12</span>
        </div></li>
        """
        page = parse_web_topic_list_html(list_html)
        self.assertEqual(len(page.topics), 1)
        self.assertEqual(page.topics[0].topic_id, 30606)
        self.assertEqual(page.topics[0].forum_slug, "invest")
        self.assertEqual(page.topics[0].view_count, 99)

        dm_html = """
        <a class="dm-conv" href="/messages/tok_abc/" data-dm-name="Showfom">
          <span class="dm-conv-name">Showfom</span>
          <span class="dm-conv-preview">你好</span>
          <span class="dm-unread">2</span>
        </a>
        """
        convs = parse_web_conversations_html(dm_html)
        self.assertEqual(len(convs), 1)
        self.assertEqual(convs[0].token, "tok_abc")
        self.assertEqual(convs[0].unread, 2)

        thread_html = """
        <a class="dm-conv is-active" href="/messages/tok_abc/" data-dm-name="liolilin"></a>
        <div class="dm-row dm-in" data-id="101" data-quote="你好" data-quote-name="liolilin">
          <div class="dm-bubble"><p>你好</p></div>
          <time datetime="2026-10-18T03:48:35Z"></time>
        </div>
        <div class="dm-row dm-out" data-id="102" data-quote="收到" data-quote-name="我">
          <div class="dm-bubble"><p>收到</p></div>
          <span data-dm-status="read">已读</span>
          <time datetime="2026-10-18T04:00:00Z"></time>
        </div>
        <form data-chat-form method="post" action="/messages/tok_abc/"><textarea name="content"></textarea></form>
        """
        th = parse_web_dm_thread_html("tok_abc", thread_html)
        self.assertEqual(th.other.username if th.other else "", "liolilin")
        self.assertEqual(len(th.messages), 2)
        self.assertFalse(th.messages[0].from_me)
        self.assertTrue(th.messages[1].from_me)
        self.assertTrue(th.messages[1].read)
        self.assertTrue(th.can_send)

    def test_client_routes_cookie_mode_to_web_session(self) -> None:
        cfg = Config(cookie="__Host-bbs_session=test_sess")
        client = SBClient(cfg, persist_tokens=False)
        self.assertEqual(cfg.auth_mode(), "cookie")
        with mock.patch.object(
            client._web,
            "post_reply",
            return_value={"ok": True, "message": "回复成功", "url": "/t/30606/"},
        ) as m_post:
            res = client.post_reply(30606, "前排支持")
            self.assertTrue(res.ok)
            self.assertEqual(res.message, "回复成功")
            m_post.assert_called_once_with(30606, "前排支持")

    def test_web_mark_notifications_read_uses_data_seen_csrf(self) -> None:
        cfg = Config(cookie="__Host-bbs_session=test_sess")
        client = SBClient(cfg, persist_tokens=False)
        client._web._cached_me = parse_logged_in_user_html(
            '<div class="card sidebar-card user-card"><a class="user-name" href="/u/65/">MrBurger</a></div>'
        )
        seen_reqs: list[tuple[str, str]] = []

        class _FakeResp:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=15):
            seen_reqs.append((req.full_url, req.get_header("X-csrf-token") or ""))
            return _FakeResp()

        notif_html = '<body data-seen="/notifications/seen/" data-seen-csrf="csrf_tok_99"></body>'
        with mock.patch.object(client._web, "_request", return_value=(200, "https://sb.sb/u/65/notifications/", {}, notif_html)), mock.patch.object(
            client._web._opener, "open", side_effect=fake_open
        ):
            res = client.mark_notifications_read()
            self.assertTrue(res.ok)
            self.assertEqual(seen_reqs, [("https://sb.sb/notifications/seen/", "csrf_tok_99")])

    def test_web_points_parses_level_progress_and_daily_growth(self) -> None:
        from sb_cli.web import parse_web_points_html

        html = """
        <div class="points-counter"><span class="points-counter-label">可用烧饼</span><span class="points-counter-value">3896</span></div>
        <div class="points-counter"><span class="points-counter-label">成长值</span><span class="points-counter-value">7719</span></div>
        <div class="points-level-block">
          <span class="points-progress-pct">83%</span>
          <div class="points-progress" aria-valuenow="83"></div>
          <p class="points-progress-note">距离 Lv.35 内容能手 还差 <b>71</b> 成长值（7719 / 7790）
        </div>
        <div class="points-daily">
          <div class="points-daily-head"><span class="points-daily-total"><b>69</b> / 279</span></div>
          <ul class="points-daily-list">
            <li class="points-daily-item"><div class="points-daily-row"><span class="points-daily-label">发主题</span> <span class="points-daily-num">0 / 5 次 · +0 / 10</span></div><div class="points-progress" aria-valuenow="0"></div>
            <li class="points-daily-item"><div class="points-daily-row"><span class="points-daily-label">签到</span> <span class="points-daily-num">+54 / ∞</span></div><div class="points-progress" aria-valuenow="100"></div>
          </ul>
        </div>
        <table class="list points-ledger">
          <tr><th>时间<th>项目<th>烧饼<th>成长值<th>余额
          <tr><td><time datetime="2026-12-24T05:00:00Z">05:00</time><td>签到<span class="points-note">连签7天</span><td>+54<td>+54<td>3896
        </table>
        """
        page = parse_web_points_html(html)
        self.assertEqual(page.points, 3896)
        self.assertEqual(page.growth, 7719)
        self.assertEqual(page.level_progress_pct, 83)
        self.assertIn("距离 Lv.35 内容能手", page.level_progress_note)
        self.assertEqual(page.daily_growth_total, "69 / 279")
        self.assertEqual(len(page.daily_growth_items), 2)
        self.assertEqual(page.daily_growth_items[1]["label"], "签到")
        self.assertEqual(page.daily_growth_items[1]["pct"], 100)
        self.assertEqual(len(page.entries), 1)

    def test_web_create_topic_parses_unclosed_option_tags_and_matches_forum(self) -> None:
        from sb_cli.web import WebSessionError, extract_forms_from_html

        html = (
            '<form method="POST" action="/t/new/">'
            '<input type="hidden" name="_csrf" value="tok123">'
            '<select name="forum_id">'
            '<option value="1" selected>综合'
            '<option value="2">AI'
            '<option value="15">水区'
            '<option value="10">投资'
            '</select>'
            '<input name="title" value="">'
            '<textarea name="body"></textarea>'
            '</form>'
        )
        forms = extract_forms_from_html(html)
        self.assertEqual(len(forms), 1)
        self.assertEqual(
            forms[0].selects["forum_id"],
            [("1", "综合"), ("2", "AI"), ("15", "水区"), ("10", "投资")],
        )

        web = SBClient(Config(cookie="__Host-bbs_session=test"), persist_tokens=False)._web
        submitted: list[dict[str, str]] = []

        def fake_submit(form, *, overrides, page_url, ajax=True):
            submitted.append(dict(overrides))
            return 200, "https://sb.sb/t/30865/", {"ok": True, "redirect": "/t/30865/", "message": "发帖成功"}, ""

        with mock.patch.object(web, "_request", return_value=(200, "https://sb.sb/t/new/?forum=off-topic", {}, html)), mock.patch.object(
            web, "_submit_form", side_effect=fake_submit
        ):
            res = web.create_topic(forum="off-topic", title="测试标题", body_text="测试正文")
            self.assertTrue(res["ok"])
            self.assertEqual(res["id"], 30865)
            self.assertEqual(submitted[-1]["forum_id"], "15")

            with self.assertRaises(WebSessionError):
                web.create_topic(forum="games", title="测试标题", body_text="测试正文")

    def test_unread_messages_does_not_bleed_from_notification_badge(self) -> None:
        html_only_notif = """
        <script>window.BBS_UID=65;</script>
        <div class="nav-user">
          <a class="nav-user-item" href="/u/65/notifications/#tabs">我的通知<span class="notify-badge">1</span></a>
          <a class="nav-user-item" href="/messages/">我的私信</a>
        </div>
        <div class="mobile-menu">
          <a class="mobile-menu-link" href="/u/65/notifications/#tabs">我的通知<span class="notify-badge">1</span></a>
          <a class="mobile-menu-link" href="/messages/">我的私信</a>
        </div>
        """
        me1 = parse_logged_in_user_html(html_only_notif)
        self.assertIsNotNone(me1)
        assert me1 is not None
        self.assertEqual(me1.unread_notifications, 1)
        self.assertEqual(me1.unread_messages, 0)

        html_only_dm = """
        <script>window.BBS_UID=65;</script>
        <div class="nav-user">
          <a class="nav-user-item" href="/u/65/notifications/#tabs">我的通知</a>
          <a class="nav-user-item" href="/messages/">我的私信<span class="notify-badge">2</span></a>
        </div>
        """
        me2 = parse_logged_in_user_html(html_only_dm)
        self.assertIsNotNone(me2)
        assert me2 is not None
        self.assertEqual(me2.unread_notifications, 0)
        self.assertEqual(me2.unread_messages, 2)

        html_embedded_json = """
        <script>window.BBS_UID=65;</script>
        <a href="/messages/">我的私信</a>
        <script>{"messageURL":"/messages/","messages":0,"name":"MrBurger","noticeURL":"/u/65/notifications/#tabs","notices":3}</script>
        """
        me3 = parse_logged_in_user_html(html_embedded_json)
        self.assertIsNotNone(me3)
        assert me3 is not None
        self.assertEqual(me3.unread_notifications, 3)
        self.assertEqual(me3.unread_messages, 0)

    def test_tui_header_hides_version_and_version_command_shows_it(self) -> None:
        from sb_cli import __version__

        app = SBApp(cfg=Config(image_protocol="none"))
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch(
            "shutil.get_terminal_size", return_value=os.terminal_size((100, 24))
        ):
            app.render()
        rendered = buf.getvalue()
        self.assertIn("烧饼论坛 sb.sb", rendered)
        self.assertNotIn(f"v{__version__}", rendered)

        app._execute_slash("/version")
        self.assertIn(f"sb-cli v{__version__}", app.status_msg)
        app.status_msg = ""
        app._execute_slash("/v")
        self.assertIn(f"sb-cli v{__version__}", app.status_msg)

    def test_tui_reclicking_active_tab_refreshes_with_status_hint(self) -> None:
        from sb_cli.parsers import TopicListPage, TopicSummary, UserBrief

        app = SBApp(cfg=Config(image_protocol="none"))
        page = TopicListPage(
            topics=[
                TopicSummary(topic_id=1, title="测试帖", forum_slug="general", forum_name="综合", author=UserBrief(uid=1, username="u1")),
            ],
            next_cursor="",
        )
        with mock.patch.object(app.client, "fetch_topics", return_value=page) as m_fetch:
            # Re-clicking currently active tab 0 (全部) triggers refresh with ok hint
            app._select_tab(0)
            self.assertEqual(app.status_level, "ok")
            self.assertIn("已刷新 全部", app.status_msg)

            # Switching to another tab (e.g. tab 1) is a normal switch, not a refresh
            app._select_tab(1)
            self.assertEqual(app.status_level, "info")
            self.assertNotIn("已刷新", app.status_msg)

            # Clicking tab 1 again triggers refresh with ok hint
            app._select_tab(1)
            self.assertEqual(app.status_level, "ok")
            self.assertIn("已刷新", app.status_msg)
            self.assertEqual(m_fetch.call_count, 3)

    def test_tui_home_total_pages_and_direct_offset_jump(self) -> None:
        import base64
        from sb_cli.parsers import TopicListPage, TopicSummary, UserBrief

        def enc(off: int) -> str:
            return base64.urlsafe_b64encode(f"o{off}".encode()).decode().rstrip("=")

        app = SBApp(cfg=Config(image_protocol="none"))
        seen_cursors: list[str] = []

        def fake_fetch(**kw):
            cur = kw.get("cursor", "")
            seen_cursors.append(cur)
            if cur == "":
                return TopicListPage(
                    topics=[TopicSummary(topic_id=1, title="P1", author=UserBrief(uid=1, username="a"))],
                    total=12192,
                    next_cursor=enc(30),
                )
            if cur == enc(2970):
                return TopicListPage(
                    topics=[TopicSummary(topic_id=100, title="P100", author=UserBrief(uid=1, username="a"))],
                    total=12192,
                    next_cursor=enc(3000),
                )
            if cur == enc(12180):
                return TopicListPage(
                    topics=[TopicSummary(topic_id=407, title="P407", author=UserBrief(uid=1, username="a"))],
                    total=12192,
                    next_cursor="",
                )
            raise AssertionError(f"Unexpected cursor: {cur!r}")

        with mock.patch.object(app.client, "fetch_topics", side_effect=fake_fetch):
            app.load_topic_list(reset_pages=True)
            self.assertEqual(app._list_total_pages(), 407)
            self.assertIn("第 1/407 页", app.status_msg)

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch(
                "shutil.get_terminal_size", return_value=os.terminal_size((110, 24))
            ):
                app.render()
            rendered = buf.getvalue()
            self.assertIn("[1/407]", rendered)
            self.assertIn("第 1/407 页", rendered)

            # Direct O(1) jump to page 100 in a single fetch_topics call
            app._execute_slash("/page 100")
            self.assertEqual(app.list_page_idx, 99)
            self.assertEqual(app.topics[0].title, "P100")
            self.assertEqual(seen_cursors[-1], enc(2970))
            self.assertIn("第 100/407 页", app.status_msg)

            # Direct O(1) jump to last page via /last
            app._execute_slash("/last")
            self.assertEqual(app.list_page_idx, 406)
            self.assertEqual(app.topics[0].title, "P407")
            self.assertEqual(seen_cursors[-1], enc(12180))
            self.assertEqual(len(seen_cursors), 3)

    def test_display_times_use_beijing_utc_plus_8(self) -> None:
        from sb_cli.parsers import format_abs_time, parse_iso_timestamp

        ts = parse_iso_timestamp("2026-12-24T13:11:00Z")
        self.assertEqual(format_abs_time(ts), "2026-12-24 21:11")

    def test_tui_status_view_single_back_and_clean_prompt(self) -> None:
        from sb_cli.client import LoginStatus
        from sb_cli.parsers import CheckinStatus, MeProfile, PointEntry, PointsPage, UserProfile
        from sb_cli.tui import SBApp

        app = SBApp(cfg=Config(cookie="__Host-bbs_session=test_cookie"))
        me = MeProfile(
            uid=65,
            username="MrBurger",
            level=34,
            level_name="资深创作者",
            points=3896,
            growth=7719,
            online=True,
            email_verified=True,
            can_speak=True,
            unread_notifications=2,
            unread_messages=1,
            wallets={"dami": 0, "maodou": 104600, "game_coins": 18996, "mantou": {"available": 4333, "frozen": 0}},
        )
        prof = UserProfile(
            uid=65,
            username="MrBurger",
            level=34,
            level_name="资深创作者",
            uid_vanity=True,
            topic_count=303,
            reply_count=2943,
            following_count=1,
            follower_count=5,
            created_at="2026-08-24T03:23:17Z",
        )
        chk = CheckinStatus(checked_today=True, streak=7, message="今日已签到")
        pts = PointsPage(
            points=3896,
            growth=7719,
            total=1,
            level_progress_pct=83,
            level_progress_note="距离 Lv.35 内容能手 还差 71 成长值（7719 / 7790）",
            daily_growth_total="69 / 279",
            daily_growth_items=[{"label": "签到", "num": "+54 / ∞", "pct": 100}],
            entries=[PointEntry(points=54, growth=54, reason="checkin", reason_label="签到", note="连签7天", balance_points=3896, created_at="2026-12-24T05:00:00Z")],
        )

        with mock.patch.object(app.client, "check_login_status", return_value=LoginStatus(logged_in=True, state="logged_in", me=me)), mock.patch.object(
            app.client, "fetch_user", return_value=prof
        ), mock.patch.object(app.client, "fetch_checkin_status", return_value=chk), mock.patch.object(
            app.client, "fetch_my_points", return_value=pts
        ):
            app._execute_slash("/status")

        self.assertEqual(app.view, "status")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((120, 36))):
            app.render()
        out = buf.getvalue()
        plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out)
        self.assertIn("‹ 返回 │ 账号状态与个人详情", plain)
        self.assertNotIn("[←返回]", plain)
        self.assertNotIn("sb>", plain)
        self.assertIn("MrBurger", plain)
        self.assertIn("Lv.34 资深创作者", plain)
        self.assertIn("距离 Lv.35 内容能手", plain)
        self.assertIn("104600", plain)
        self.assertIn("18996", plain)
        self.assertIn("4333", plain)
        self.assertIn("连续签到 7 天", plain)
        self.assertIn("69 / 279", plain)
        self.assertIn("连签7天", plain)
        self.assertIn("╭─ 账号状态与个人详情", plain)
        self.assertIn("│ › ", plain)
        self.assertIn("╰─", plain)

    def test_tui_post_replies_show_uid_and_boxed_input(self) -> None:
        from sb_cli.parsers import FloorBox, ReplyItem, TopicDetail, UserBrief
        from sb_cli.tui import SBApp

        app = SBApp(cfg=Config())
        app.current_topic = TopicDetail(
            topic_id=30029,
            title="测试评论展示 UID",
            forum_slug="tech",
            forum_name="技术",
            author=UserBrief(uid=1, username="Showfom", level=30),
            body_md="正文内容",
            reply_count=2,
            replies=[
                ReplyItem(
                    id=501230,
                    no=1,
                    author=UserBrief(uid=696, username="thunnny", level=50),
                    body_md="一楼回复",
                    box=FloorBox(
                        total=1,
                        replies=[
                            ReplyItem(
                                id=501231,
                                no=2,
                                author=UserBrief(uid=153, username="DoDo", level=23),
                                to_user=UserBrief(uid=696, username="thunnny"),
                                body_md="楼中楼回复",
                            )
                        ],
                    ),
                )
            ],
        )
        app.view = "post"
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((110, 32))):
            app.render()
        out = buf.getvalue()
        plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out)
        self.assertIn("thunnny (UID 696) Lv.50", plain)
        self.assertIn("DoDo (UID 153)", plain)
        self.assertIn("╭─ 输入回复直接回车发送，或输入 / 命令", plain)
        self.assertIn("│ › 说点什么...", plain)
        self.assertIn("点击楼层/Tab @回复", plain)
        self.assertNotIn("sb>", plain)

    def test_tui_page_command_jumps_forward_and_back_on_list_and_post(self) -> None:
        from sb_cli.parsers import TopicDetail, TopicListPage, TopicSummary, UserBrief
        from sb_cli.tui import SBApp

        app = SBApp(cfg=Config())
        pages = {
            "": TopicListPage(topics=[TopicSummary(topic_id=1, title="P1", author=UserBrief(uid=1, username="a"))], next_cursor="c2"),
            "c2": TopicListPage(topics=[TopicSummary(topic_id=2, title="P2", author=UserBrief(uid=1, username="a"))], next_cursor="c3"),
            "c3": TopicListPage(topics=[TopicSummary(topic_id=3, title="P3", author=UserBrief(uid=1, username="a"))], next_cursor="c4"),
            "c4": TopicListPage(topics=[TopicSummary(topic_id=4, title="P4", author=UserBrief(uid=1, username="a"))], next_cursor=""),
        }
        with mock.patch.object(app.client, "fetch_topics", side_effect=lambda **kw: pages[kw.get("cursor", "")]):
            app.load_topic_list(reset_pages=True)
            self.assertEqual(app.list_page_idx, 0)
            self.assertEqual(app.topics[0].title, "P1")
            app._execute_slash("/page 2")
            self.assertEqual(app.list_page_idx, 1)
            self.assertEqual(app.topics[0].title, "P2")
            app._execute_slash("/p 1")
            self.assertEqual(app.list_page_idx, 0)
            self.assertEqual(app.topics[0].title, "P1")
            app._execute_slash("/page 4")
            self.assertEqual(app.list_page_idx, 3)
            self.assertEqual(app.topics[0].title, "P4")

        # Post view /page 2 and /page 1
        post_pages = {
            "": TopicDetail(topic_id=100, title="T", author=UserBrief(uid=1, username="a"), next_cursor="pc2"),
            "pc2": TopicDetail(topic_id=100, title="T", author=UserBrief(uid=1, username="a"), next_cursor=""),
        }
        with mock.patch.object(app.client, "fetch_topic", side_effect=lambda tid, **kw: post_pages[kw.get("cursor", "")]):
            app.open_topic(100)
            self.assertEqual(app.post_page_idx, 0)
            app._execute_slash("/page 2")
            self.assertEqual(app.post_page_idx, 1)
            app._execute_slash("/p 1")
            self.assertEqual(app.post_page_idx, 0)

    def test_tui_bookmarks_back_button_and_esc(self) -> None:
        from sb_cli.parsers import TopicListPage, TopicSummary, UserBrief
        from sb_cli.tui import SBApp

        app = SBApp(cfg=Config())
        home_page = TopicListPage(topics=[TopicSummary(topic_id=1, title="Home", author=UserBrief(uid=1, username="a"))])
        bm_page = TopicListPage(topics=[TopicSummary(topic_id=9, title="Bookmarked", author=UserBrief(uid=2, username="b"))])

        def fake_fetch(**kw):
            return bm_page if kw.get("bookmarked") else home_page

        with mock.patch.object(app.client, "fetch_topics", side_effect=fake_fetch):
            app.load_topic_list(reset_pages=True)
            app._push_view("status")
            app._execute_slash("/bookmarks")
            self.assertEqual(app.view, "list")
            self.assertEqual(app.special_mode, "bookmarked")
            self.assertEqual(app.topics[0].title, "Bookmarked")

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((110, 30))):
                app.render()
            plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", buf.getvalue())
            self.assertIn("‹ 返回 │ ★ 我的收藏", plain)

            # Pressing Esc exits bookmarks back to normal topic list
            app._handle_key("ESC")
            self.assertEqual(app.view, "list")
            self.assertEqual(app.special_mode, "")
            self.assertEqual(app.topics[0].title, "Home")

            # Re-enter bookmarks and click top-left header_back region
            app._execute_slash("/bookmarks")
            self.assertEqual(app.special_mode, "bookmarked")
            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2), mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((110, 30))):
                app.render()
            app._handle_mouse_click(3, 1)
            self.assertEqual(app.special_mode, "")
            self.assertEqual(app.topics[0].title, "Home")

            # Re-enter bookmarks and right-click to exit
            app._execute_slash("/bookmarks")
            self.assertEqual(app.special_mode, "bookmarked")
            app._handle_event("mouse_right_click", (20, 10))
            self.assertEqual(app.special_mode, "")
            self.assertEqual(app.topics[0].title, "Home")

    def test_fetch_user_topics_includes_off_topic_and_paginates(self) -> None:
        from sb_cli.parsers import TopicListPage, TopicSummary

        # 1) Cookie mode: routes to /u/<uid>/ web page (which includes off-topic)
        cfg_cookie = Config(cookie="__Host-bbs_session=tok123")
        client_cookie = SBClient(cfg_cookie)
        page1 = TopicListPage(
            topics=[
                TopicSummary(topic_id=30996, title="又是周五，舒服了", forum_slug="off-topic", forum_name="水区", created_ts=200.0),
                TopicSummary(topic_id=26449, title="还没下班", forum_slug="jobs", forum_name="职场", created_ts=150.0),
            ],
            next_cursor="/u/65/topics/page/2/#tabs",
            source="user_topics",
        )
        page2 = TopicListPage(
            topics=[
                TopicSummary(topic_id=25485, title="快过年了", forum_slug="off-topic", forum_name="水区", created_ts=100.0),
            ],
            next_cursor="",
            source="user_topics",
        )
        with mock.patch.object(client_cookie._web, "fetch_list_page", side_effect=[page1, page2]) as web_mock:
            res1 = client_cookie.fetch_user_topics(65)
            self.assertEqual([t.topic_id for t in res1.topics], [30996, 26449])
            self.assertEqual(res1.next_cursor, "/u/65/topics/page/2/#tabs")
            res2 = client_cookie.fetch_user_topics(65, cursor=res1.next_cursor)
            self.assertEqual([t.topic_id for t in res2.topics], [25485])
            self.assertEqual(web_mock.call_args_list[0].args[0], "/u/65/")
            self.assertEqual(web_mock.call_args_list[1].args[0], "/u/65/topics/page/2/#tabs")

        # 2) Non-Cookie mode: merges default /topics/?author=uid with forum=off-topic
        cfg_api = Config(access_token="oidc_tok", token_expires_at=time.time() + 3600)
        client_api = SBClient(cfg_api)

        def _fake_fetch_topics(**kwargs):
            if kwargs.get("forum") == "off-topic":
                return TopicListPage(
                    topics=[
                        TopicSummary(topic_id=30996, title="水区新帖", forum_slug="off-topic", forum_name="水区", created_ts=300.0),
                        TopicSummary(topic_id=26449, title="重复帖", forum_slug="jobs", forum_name="职场", created_ts=150.0),
                    ],
                    total=239,
                )
            return TopicListPage(
                topics=[
                    TopicSummary(topic_id=26449, title="职场帖", forum_slug="jobs", forum_name="职场", created_ts=150.0),
                ],
                total=75,
                next_cursor="next_tok",
            )

        with mock.patch.object(client_api, "fetch_topics", side_effect=_fake_fetch_topics):
            merged = client_api.fetch_user_topics(65, limit=30)
            self.assertEqual([t.topic_id for t in merged.topics], [30996, 26449])
            self.assertEqual(merged.topics[0].forum_slug, "off-topic")
            self.assertEqual(merged.total, 314)

    def test_tui_user_profile_shows_water_topics_and_paginates(self) -> None:
        from sb_cli.parsers import TopicListPage, TopicSummary, UserProfile
        from sb_cli.tui import SBApp

        app = SBApp(cfg=Config(cookie="__Host-bbs_session=tok123"))

        prof = UserProfile(uid=65, username="MrBurger", topic_count=314, reply_count=3159, online=True)
        p1 = TopicListPage(
            topics=[
                TopicSummary(topic_id=30996, title="水区帖1", forum_slug="off-topic", forum_name="水区", created_ts=300.0, last_reply_ts=300.0),
                TopicSummary(topic_id=30995, title="水区帖2", forum_slug="off-topic", forum_name="水区", created_ts=290.0, last_reply_ts=290.0),
            ],
            next_cursor="/u/65/topics/page/2/#tabs",
            source="user_topics",
        )
        p2 = TopicListPage(
            topics=[
                TopicSummary(topic_id=25485, title="第二页水区帖", forum_slug="off-topic", forum_name="水区", created_ts=100.0, last_reply_ts=100.0),
            ],
            next_cursor="",
            source="user_topics",
        )
        calls: list[str] = []

        def _fake_user_topics(uid: int, *, forum: str = "", cursor: str = "", limit: int = 30):
            calls.append(cursor)
            return p2 if "page/2" in cursor else p1

        with (
            mock.patch.object(app.client, "fetch_user", return_value=prof),
            mock.patch.object(app.client, "fetch_user_topics", side_effect=_fake_user_topics),
            mock.patch.object(app.client, "fetch_user_replies", return_value=([], 0, "")),
        ):
            app.open_user(65)
            self.assertEqual(app.view, "user")
            self.assertEqual([t.topic_id for t in app.user_topics], [30996, 30995])
            self.assertEqual(app.user_topics_next_cursor, "/u/65/topics/page/2/#tabs")

            # Render and verify clickable next-page button is registered
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((110, 30))):
                app.render()
            next_regs = [r for r in app._click_regions if r.action == "user_next"]
            self.assertEqual(len(next_regs), 1)

            # Click next page
            app._handle_mouse_click(next_regs[0].col_start, next_regs[0].row)
            self.assertEqual(app.user_topics_page_idx, 1)
            self.assertEqual([t.topic_id for t in app.user_topics], [25485])

            # /prev returns to page 1
            app._page_prev()
            self.assertEqual(app.user_topics_page_idx, 0)
            self.assertEqual([t.topic_id for t in app.user_topics], [30996, 30995])

            # /page 2 jumps directly to /u/65/topics/page/2/#tabs
            app._handle_page_cmd("2")
            self.assertEqual(app.user_topics_page_idx, 1)
            self.assertEqual([t.topic_id for t in app.user_topics], [25485])
            self.assertIn("/u/65/topics/page/2/#tabs", calls)


if __name__ == "__main__":
    unittest.main()
