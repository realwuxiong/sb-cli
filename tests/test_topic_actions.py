"""Regression tests for the sb.sb post toolbar and its Cookie forms."""

from __future__ import annotations

import io
import json
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs

from sb_cli.cli import main
from sb_cli.client import AuthRequiredError, SBError
from sb_cli.config import Config
from sb_cli.parsers import ReplyItem, TopicDetail
from sb_cli.tui import SBApp, _TerminalInput
from sb_cli.web import parse_web_topic_html


BOOKMARK = """
<form method="post" action="/t/42/bookmark/">
  <input name="_csrf" value="save-token"><input name="bookmark" value="1">
  <input name="from" value="block">
  <button class="topic-action topic-action--save"><span class="topic-action-label">收藏 4</span></button>
</form>
"""
UNVOTED = f"""
<div class="topic-actions">{BOOKMARK}
  <form method="post" action="/t/42/like/">
    <input name="_csrf" value="down-token"><input name="action" value="down">
    <button class="topic-action topic-action--down"><span class="topic-action-label">反对</span></button>
  </form>
  <form method="post" action="/t/42/like/">
    <input name="_csrf" value="up-token"><input name="action" value="up">
    <button class="topic-action topic-action--up"><span class="topic-action-label">支持 8</span></button>
  </form>
</div>
"""
VOTED = f"""
<div class="topic-actions">{BOOKMARK}
  <span class="topic-action topic-action--up is-on is-off" title="已支持，不可取消">
    <svg></svg><span class="topic-action-label">支持 9</span>
  </span>
  <span class="topic-action topic-action--down is-off" title="已支持，不能再反对">
    <span class="topic-action-label">反对</span>
  </span>
</div>
"""


def page(html: str):
    return 200, "https://sb.sb/t/42/", {}, html


def result(**data):
    return 200, "https://sb.sb/t/42/", {}, json.dumps({"ok": 1, **data})


def render(app: SBApp) -> str:
    with mock.patch("sys.stdout", io.StringIO()) as buf, mock.patch(
        "shutil.get_terminal_size", return_value=os.terminal_size((110, 24))
    ):
        app.render()
        return buf.getvalue()


class TestTopicActions(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(cookie="session=test", image_protocol="off")
        self.app = SBApp(cfg=self.cfg)
        self.client = self.app.client
        self.request = self.enter_mock(mock.patch.object(self.client._web, "_request"))
        self.api = self.enter_mock(mock.patch.object(self.client, "_api_request", return_value={
            "id": 42, "title": "测试", "like_count": 8, "body_html": "<p>正文</p>" * 40,
        }))

    def enter_mock(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_mouse_vote_uses_right_csrf_and_keeps_scroll_status_and_count(self):
        self.request.side_effect = [page(UNVOTED), page(UNVOTED), result(html=VOTED, message="已支持")]
        self.app.open_topic(42)
        self.app.post_scroll = 10
        self.assertIn("👍支持", render(self.app))
        button = next(r for r in self.app._click_regions if r.payload == "/vote up")
        click = (button.col_start + 3, button.row)
        self.app._handle_event("mouse_click", click)
        self.assertEqual(self.request.call_count, 3)
        post = self.request.call_args
        self.assertEqual(post.args, ("/t/42/like/",))
        self.assertEqual(post.kwargs["method"], "POST")
        self.assertEqual(parse_qs(post.kwargs["data"].decode()), {"_csrf": ["up-token"], "action": ["up"]})
        self.assertEqual((self.app.status_level, self.app.status_msg), ("ok", "已支持"))
        self.assertEqual(self.app.current_topic.like_count, 9)
        self.assertIn("👍已支持", render(self.app))
        self.assertEqual(self.app.post_scroll, 10)
        self.app._handle_event("mouse_click", click)
        self.assertIn("已支持", self.app.status_msg)
        self.assertEqual(self.request.call_count, 3)
        self.api.assert_called_once()

    def test_reopening_voted_topic_shows_state_and_does_not_submit(self):
        self.request.return_value = page(VOTED.replace('name="bookmark" value="1"', 'name="bookmark" value="0"'))
        self.app.open_topic(42)
        toolbar = render(self.app)
        self.assertIn("已支持", toolbar)
        self.assertIn("已藏", toolbar)
        self.app.execute_input("/vote")
        self.request.assert_called_once_with("/t/42/")
        self.assertEqual(self.client.vote_topic(42).data["like_count"], 9)
        with self.assertRaisesRegex(SBError, "不能再反对"):
            self.client.vote_topic(42, "down")
        self.assertTrue(all(not c.kwargs for c in self.request.call_args_list))

    def test_downvote_and_named_submit_buttons(self):
        html = """
        <form method="post" action="/t/999/like/"><input name="action" value="down"></form>
        <form method="post" action="/t/42/like/">
          <input name="_csrf" value="tok">
          <button name="action" value="up">支持</button>
          <button name="action" value="down">反对</button>
        </form>"""
        self.request.side_effect = [page(html), result(dislike_count=2)]
        res = self.client.vote_topic(42, "down")
        self.assertEqual(res.data["my_vote"], -1)
        self.assertEqual(self.request.call_args.args, ("/t/42/like/",))
        self.assertEqual(parse_qs(self.request.call_args.kwargs["data"].decode())["action"], ["down"])

    def test_expired_cookie_disabled_button_and_failed_ajax(self):
        self.request.return_value = page("<script>window.BBS_UID=0;</script>")
        with self.assertRaises(AuthRequiredError):
            self.client.vote_topic(42)
        self.request.return_value = page('<span class="topic-action--up is-off" title="无投票权限"></span>')
        with self.assertRaisesRegex(SBError, "无投票权限"):
            self.client.vote_topic(42)
        for response in [page("<html>异常</html>"), result(ok=0, message="操作过于频繁")]:
            with self.subTest(response=response):
                self.request.side_effect = [page(UNVOTED), response]
                self.app.view = "post"
                self.app.current_topic = TopicDetail(42, "测试")
                self.app.execute_input("/vote up")
                self.assertEqual(self.app.status_level, "err")
                self.assertEqual(self.app.current_topic.my_vote, 0)

    def test_cookie_bookmark_respects_explicit_on_and_off(self):
        saved = BOOKMARK.replace('name="bookmark" value="1"', 'name="bookmark" value="0"')
        self.request.side_effect = [page(BOOKMARK), page(saved), page(saved), result()]
        self.assertFalse(self.client.bookmark_topic(42, on=False).data["bookmarked"])
        self.assertTrue(self.client.bookmark_topic(42, on=True).data["bookmarked"])
        self.assertFalse(self.client.bookmark_topic(42, on=False).data["bookmarked"])
        post = self.request.call_args
        self.assertEqual(post.args, ("/t/42/bookmark/",))
        self.assertEqual(parse_qs(post.kwargs["data"].decode()), {
            "bookmark": ["0"], "_csrf": ["save-token"], "from": ["block"],
        })

    def test_cookie_light_fetches_selected_reply_including_pinned(self):
        self.request.side_effect = [page("""
          <form method="post" action="/reply/900/light/"><input name="action" value="light"></form>
        """), result(html='<span class="reply-light-count">3</span>')]
        self.app.view = "post"
        reply = ReplyItem(900, 66)
        self.app.current_topic = TopicDetail(42, "测试", pinned_replies=[reply])
        self.app.execute_input("/light #66")
        self.assertEqual(self.request.call_args_list[0].args, ("/t/42/?reply_id=900",))
        self.assertEqual(self.request.call_args.args, ("/reply/900/light/",))
        self.assertEqual(reply.light_count, 3)
        with mock.patch("sb_cli.cli.load_config", return_value=self.cfg), mock.patch(
            "sb_cli.cli.SBClient", return_value=self.client
        ), mock.patch("sys.stdout", io.StringIO()):
            self.request.side_effect = [page("""
              <form method="post" action="/reply/900/light/"><input name="action" value="light"></form>
              <form method="post" action="/reply/900/light/">
                <input name="action" value="unlight"><input name="_csrf" value="dim">
              </form>
            """), result()]
            self.assertEqual(main(["light", "900", "unlight", "--topic-id", "42"]), 0)
        self.assertEqual(parse_qs(self.request.call_args.kwargs["data"].decode()), {"action": ["unlight"], "_csrf": ["dim"]})

    def test_locked_html_omitted_li_and_nested_body(self):
        detail = parse_web_topic_html(f"""
        <li class="post-item post-entry" id="post-42">
          <div class="post-content"><p>开头<div>正文</div>结尾</div>
        <li class="post-item post-actions-row">{VOTED}
        <li class="post-item post-entry" id="post-1001" data-reply-no="1">
          <div class="post-content">回复</div><div class="post-sig">签名</div>
        """, 42)
        self.assertIn("结尾", detail.body_md)
        self.assertNotIn("支持", detail.body_md)
        self.assertEqual(detail.replies[0].body_md, "回复")
        self.assertEqual((detail.my_vote, detail.like_count, detail.bookmark_count), (1, 9, 4))

    def test_oidc_uses_api_and_no_cookie_forms(self):
        app = SBApp(cfg=Config(access_token="test"))
        with mock.patch.object(app.client, "_api_request", return_value={"like_count": 7}) as api, mock.patch.object(
            app.client._web, "_request", side_effect=AssertionError("unexpected Cookie request")
        ):
            app.current_topic = TopicDetail(42, "测试")
            app.view = "post"
            app.execute_input("/vote up")
            api.assert_called_once_with("/topics/42/vote/", method="POST", payload={"action": "up"}, require_auth=True)
            self.assertEqual((app.current_topic.my_vote, app.current_topic.like_count), (1, 7))

    def test_paging_reuses_personal_state_and_refresh_checks_again(self):
        self.request.side_effect = [page(VOTED), page(VOTED)]
        self.app.open_topic(42)
        self.app.current_topic.next_cursor = "next"
        self.app.execute_input("/next")
        self.assertEqual(self.app.current_topic.my_vote, 1)
        self.request.assert_called_once()
        self.app.execute_input("/refresh")
        self.assertEqual(self.request.call_count, 2)

    def test_no_action_after_leaving_post_or_on_missing_target(self):
        self.app.current_topic = TopicDetail(42, "测试")
        self.app.view = "list"
        for text in ("/vote", "/bookmark", "/reply 你好", "/light #1"):
            self.app.execute_input(text)
            self.assertEqual(self.app.status_level, "warn")
        self.app.view = "post"
        self.app.execute_input("/reply #66 你好")
        self.assertIn("未发送", self.app.status_msg)
        self.request.assert_not_called()
        self.api.assert_not_called()
        with mock.patch("sb_cli.cli.SBClient", return_value=self.client), mock.patch(
            "sb_cli.cli.load_config", return_value=self.cfg
        ), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(main(["reply", "12345", "你好", "--to", "66"]), 1)
            self.request.assert_not_called()


class TestTerminalInput(unittest.TestCase):
    def test_split_utf8_paste(self):
        text = "楼中楼回复 👍"
        data = text.encode() + b"\x1b[201~"
        for split in range(1, len(data)):
            terminal = _TerminalInput(-1)
            self.assertEqual(terminal.feed_bytes(b"\x1b[200~" + data[:split]), [])
            self.assertEqual(terminal.feed_bytes(data[split:]), [("paste", text)])

    def test_login_masks_cookie_and_empty_enter_cancels(self):
        app = SBApp(cfg=Config())
        app.execute_input("/login")
        app._handle_event("paste", "session=secret")
        self.assertNotIn("secret", render(app))
        app._handle_key("CTRL_U")
        app._handle_key("ENTER")
        self.assertFalse(app.awaiting_login_paste)
        self.assertIn("已取消", app.status_msg)
