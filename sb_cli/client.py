"""Official /api/v1/ JSON & RSS HTTP client for sb.sb (烧饼论坛)."""

from __future__ import annotations

import gzip
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from sb_cli.auth import OAuthError, apply_token_bundle, refresh_access_token
from sb_cli.config import Config, save_config
from sb_cli.web import SBWebSession, WebAuthExpiredError, WebSessionError
from sb_cli.parsers import (
    CheckinStatus,
    FloorBox,
    MeProfile,
    MessageConversation,
    MessageItem,
    MessageThread,
    NotificationPage,
    PointsPage,
    PostingNotice,
    ReplyItem,
    SiteInfo,
    TopicDetail,
    TopicListPage,
    TopicSummary,
    UserBrief,
    UserProfile,
    UserReplySummary,
    normalize_forum,
    normalize_kind,
    parse_checkin_status,
    parse_conversations,
    parse_me_profile,
    parse_message_thread,
    parse_notifications,
    parse_points_page,
    parse_posting_notice,
    parse_reply_item,
    parse_rss_feed,
    parse_site_info,
    parse_topic_detail,
    parse_topic_list,
    parse_user_brief,
    parse_user_profile,
    parse_user_replies,
)


class SBError(Exception):
    """Base error for sb.sb CLI operations."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        error_code: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.extra = extra or {}


class AuthRequiredError(SBError):
    """Raised when Bearer token is missing, invalid, or expired."""


class ScopeError(SBError):
    """Raised when token lacks required OIDC scope or first-party access."""


class PostingNoticeRequiredError(SBError):
    """Raised when a first-time poster must acknowledge the 30s posting notice."""

    def __init__(self, message: str, *, notice_url: str = "") -> None:
        super().__init__(message, status=403, error_code="posting_notice_required")
        self.notice_url = notice_url


class RateLimitError(SBError):
    """Raised on HTTP 429 rate_limited or too_soon."""

    def __init__(self, message: str, *, retry_after: int = 0, error_code: str = "rate_limited") -> None:
        super().__init__(message, status=429, error_code=error_code)
        self.retry_after = retry_after


@dataclass
class LoginStatus:
    logged_in: bool
    state: str  # "logged_in" | "unconfigured" | "expired" | "error"
    me: MeProfile | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "logged_in": self.logged_in,
            "state": self.state,
            "me": self.me.to_dict() if self.me else None,
            "message": self.message,
        }


@dataclass
class ActionResult:
    ok: bool
    message: str
    data: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _decode_body(raw_bytes: bytes, content_encoding: str | None) -> str:
    data = raw_bytes
    if content_encoding and "gzip" in content_encoding.lower():
        try:
            data = gzip.decompress(raw_bytes)
        except OSError:
            pass
    return data.decode("utf-8", errors="replace")


class SBClient:
    """Standard urllib-based JSON API & RSS client for sb.sb."""

    def __init__(self, config: Config, *, timeout: int = 15, persist_tokens: bool = True) -> None:
        self.config = config
        self.timeout = timeout
        self.persist_tokens = persist_tokens
        self._opener = self._build_opener()
        self._refresh_lock = threading.Lock()
        self._web = SBWebSession(config, timeout=timeout)

    def _use_cookie_web(self) -> bool:
        return self.config.has_cookie_auth() and not self.config.has_bearer_auth()

    def _call_web(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except WebAuthExpiredError as exc:
            raise AuthRequiredError(str(exc), status=401, error_code="cookie_expired") from exc
        except WebSessionError as exc:
            raise SBError(str(exc)) from exc

    @property
    def base_url(self) -> str:
        return self.config.effective_base_url()

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = []
        proxy = self.config.effective_proxy()
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return urllib.request.build_opener(*handlers)

    def _headers(
        self,
        *,
        include_auth: bool = True,
        json_body: bool = False,
        idempotency_key: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers = {
            "User-Agent": self.config.effective_user_agent(),
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        if include_auth:
            tok = self.config.effective_token()
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if extra:
            headers.update(extra)
        return headers

    def _try_refresh_token(self) -> bool:
        if self.config.has_env_token() or not self.config.refresh_token.strip():
            return False
        with self._refresh_lock:
            try:
                bundle = refresh_access_token(cfg=self.config, timeout=min(15, self.timeout))
            except OAuthError:
                return False
            apply_token_bundle(self.config, bundle)
            if self.persist_tokens:
                try:
                    save_config(self.config)
                except OSError:
                    pass
            return True

    def _raw_request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, str]:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = _decode_body(resp.read(), resp.headers.get("Content-Encoding"))
                return resp.status, resp.headers, body
        except urllib.error.HTTPError as exc:
            body = _decode_body(exc.read(), exc.headers.get("Content-Encoding") if exc.headers else None)
            return exc.code, exc.headers, body
        except urllib.error.URLError as exc:
            raise SBError(f"网络请求失败: {exc.reason}") from exc
        except TimeoutError as exc:
            raise SBError("网络请求超时，请检查网络连接或代理设置。") from exc

    def _api_request(
        self,
        path: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        require_auth: bool = False,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        if require_auth and not self.config.has_bearer_auth():
            raise AuthRequiredError(
                "该操作需要登录烧饼论坛。请先运行 `sb config import-curl`（或在 TUI 输入 `/login` 粘贴 cURL）导入 Cookie，或使用 `sb login --client-id <ID>` 完成 OIDC 授权。",
                status=401,
                error_code="unauthorized",
            )

        # Proactively refresh expiring access token before sending request
        if self.config.has_bearer_auth() and self.config.token_is_expiring():
            self._try_refresh_token()

        norm_path = path if path.startswith("/") else f"/{path}"
        if not norm_path.endswith("/"):
            norm_path += "/"
        url = f"{self.base_url}/api/v1{norm_path}"
        if params:
            clean_params = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"

        body_bytes: bytes | None = None
        if method.upper() != "GET":
            body_bytes = json.dumps(payload if payload is not None else {}, ensure_ascii=False).encode("utf-8")

        idem_key = str(uuid.uuid4()) if idempotent else None

        for attempt in range(2):
            headers = self._headers(
                include_auth=self.config.has_bearer_auth(),
                json_body=(body_bytes is not None),
                idempotency_key=idem_key,
            )
            status, resp_headers, text = self._raw_request(url, method=method, data=body_bytes, headers=headers)
            data: dict[str, Any] = {}
            if text.strip():
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        data = parsed
                except json.JSONDecodeError:
                    data = {}

            if 200 <= status < 300:
                return data

            err_code = str(data.get("error") or "")
            err_desc = str(data.get("error_description") or data.get("message") or "").strip()

            # Retry once after refreshing token on 401
            if status == 401 and attempt == 0 and self._try_refresh_token():
                continue

            self._raise_api_error(status, err_code, err_desc, data, resp_headers)

        raise SBError("请求失败。")

    def _raise_api_error(
        self,
        status: int,
        err_code: str,
        err_desc: str,
        data: dict[str, Any],
        resp_headers: Any,
    ) -> None:
        if status == 401:
            msg = err_desc or "登录状态已失效或未登录，请重新运行 `sb login`。"
            raise AuthRequiredError(msg, status=401, error_code=err_code or "unauthorized", extra=data)

        if status == 403:
            if err_code == "posting_notice_required":
                raise PostingNoticeRequiredError(
                    err_desc or "首次发帖/回复前需先阅读并确认发帖提示。",
                    notice_url=str(data.get("posting_notice") or ""),
                )
            if err_code == "client_not_first_party":
                raise ScopeError(
                    err_desc or "该接口仅限烧饼论坛官方客户端调用（普通会员应用无权调用）。",
                    status=403,
                    error_code=err_code,
                    extra=data,
                )
            if err_code == "insufficient_scope":
                raise ScopeError(
                    err_desc or "当前令牌权限不足（请在 OIDC 应用中勾选对应 api:read / api:write / api:messages 权限并重新登录）。",
                    status=403,
                    error_code=err_code,
                    extra=data,
                )
            if err_code == "paid_action":
                raise ScopeError(
                    err_desc or "该操作需要消耗烧饼，第三方/会员应用不允许执行扣费操作，请在网页端完成。",
                    status=403,
                    error_code=err_code,
                    extra=data,
                )
            raise SBError(err_desc or f"无权执行该操作（{err_code or 'forbidden'}）。", status=403, error_code=err_code, extra=data)

        if status == 429:
            retry_after = 0
            if isinstance(data.get("retry_after"), (int, float)):
                retry_after = int(data["retry_after"])
            elif resp_headers and resp_headers.get("Retry-After"):
                try:
                    retry_after = int(resp_headers.get("Retry-After"))
                except ValueError:
                    pass
            base_msg = err_desc or ("操作过于频繁，请稍后再试" if err_code != "too_soon" else "发帖间隔未到，请稍后重试")
            if retry_after > 0:
                base_msg = f"{base_msg}（需等待 {retry_after} 秒）"
            raise RateLimitError(base_msg, retry_after=retry_after, error_code=err_code or "rate_limited")

        if status == 404:
            raise SBError(err_desc or "目标不存在或不可见（HTTP 404）。", status=404, error_code=err_code or "not_found", extra=data)

        raise SBError(
            err_desc or f"请求失败（HTTP {status}{': ' + err_code if err_code else ''}）。",
            status=status,
            error_code=err_code,
            extra=data,
        )

    # ── Read Endpoints ───────────────────────────────────────────

    def fetch_site(self) -> SiteInfo:
        data = self._api_request("/site/")
        return parse_site_info(data)

    def fetch_rss(self, *, forum: str = "", rss_url: str | None = None) -> list[TopicSummary]:
        if rss_url:
            url = rss_url
        elif forum:
            slug = normalize_forum(forum)
            url = f"{self.base_url}/go/{slug}/rss.xml"
        else:
            url = self.config.effective_rss_url()
        status, _, body = self._raw_request(
            url,
            method="GET",
            headers={
                "User-Agent": self.config.effective_user_agent(),
                "Accept": "application/rss+xml, application/xml, text/xml, */*",
                "Accept-Encoding": "gzip",
            },
        )
        if status != 200:
            raise SBError(f"获取 RSS 失败（HTTP {status}）。", status=status)
        try:
            return parse_rss_feed(body, base_url=self.base_url)
        except Exception as exc:
            raise SBError(f"解析 RSS 失败: {exc}") from exc

    def fetch_topics(
        self,
        *,
        forum: str = "",
        sort: str = "",
        kind: str = "",
        author: int | None = None,
        following: bool = False,
        bookmarked: bool = False,
        cursor: str = "",
        limit: int = 30,
    ) -> TopicListPage:
        f_slug = normalize_forum(forum) if forum else ""
        k_norm = normalize_kind(kind) if kind else ""
        if kind and k_norm is None:
            raise SBError(f"不支持的列表类型 '{kind}'，可选: hot / featured / pinned / redpacket / bounty / poll / prize。")
        params: dict[str, Any] = {
            "limit": max(1, min(50, int(limit))),
        }
        if f_slug:
            params["forum"] = f_slug
        if sort in ("comment", "post"):
            params["sort"] = sort
        if k_norm:
            params["kind"] = k_norm
        if author is not None:
            params["author"] = int(author)
        if following:
            params["following"] = "1"
        if bookmarked:
            params["bookmarked"] = "1"
        if cursor:
            params["cursor"] = cursor

        if following and self._use_cookie_web():
            return self._call_web(self._web.fetch_list_page, cursor or "/following/", source="following")
        if bookmarked and self._use_cookie_web():
            return self._call_web(self._web.fetch_list_page, cursor or "/bookmarks/", source="bookmarked")

        data = self._api_request("/topics/", params=params, require_auth=(following or bookmarked))
        return parse_topic_list(data, forum=f_slug, kind=k_norm or "", base_url=self.base_url)

    def fetch_topic(
        self,
        topic_id: int,
        *,
        layout: str = "",
        order: str = "",
        reply: int | None = None,
        reply_id: int | None = None,
        cursor: str = "",
        limit: int = 30,
    ) -> TopicDetail:
        params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
        if layout in ("tree", "flat"):
            params["layout"] = layout
        if order in ("asc", "desc"):
            params["order"] = order
        if reply is not None:
            params["reply"] = int(reply)
        if reply_id is not None:
            params["reply_id"] = int(reply_id)
        if cursor:
            params["cursor"] = cursor
        data = self._api_request(f"/topics/{int(topic_id)}/", params=params)
        detail = parse_topic_detail(data, base_url=self.base_url)
        if detail.locked and self.config.has_cookie_auth():
            return self._call_web(self._web.fetch_locked_topic, topic_id, reply=reply, reply_id=reply_id)
        return detail

    def sync_topic_actions(self, detail: TopicDetail, previous: TopicDetail | None = None) -> None:
        """The public API omits the viewer's vote and bookmark in Cookie mode."""
        if self._use_cookie_web() and detail.source == "api":
            if previous and previous.topic_id == detail.topic_id:
                detail.my_vote = previous.my_vote
                detail.bookmarked = previous.bookmarked
                return
            try:
                self._web.fetch_topic_actions(detail.topic_id).apply_to(detail)
            except WebSessionError:
                # A failed toolbar lookup should not prevent reading a public post.
                pass

    def fetch_floor_box(
        self,
        topic_id: int,
        floor_no: int,
        *,
        cursor: str = "",
        limit: int = 50,
    ) -> FloorBox:
        params: dict[str, Any] = {"limit": max(1, min(200, int(limit)))}
        if cursor:
            params["cursor"] = cursor
        data = self._api_request(f"/topics/{int(topic_id)}/floors/{int(floor_no)}/", params=params)
        img_counter = [1]
        replies = [
            parse_reply_item(r, base_url=self.base_url, image_counter=img_counter)
            for r in (data.get("replies") or [])
            if isinstance(r, dict)
        ]
        return FloorBox(
            replies=replies,
            total=int(data.get("total") or len(replies)),
            next_cursor=str(data.get("next") or ""),
            prev_cursor=str(data.get("prev") or ""),
            url=f"{self.base_url}/t/{int(topic_id)}/floor/{int(floor_no)}/",
        )

    def search(
        self,
        query: str,
        *,
        field: str = "title",
        forum: str = "",
        cursor: str = "",
        limit: int = 30,
    ) -> tuple[TopicListPage | None, list[UserBrief], str]:
        q = (query or "").strip()
        if len(q) < 2:
            raise SBError("搜索关键词至少需要 2 个字符。")
        fld = field.strip().lower() if field else "title"
        if fld not in ("title", "body", "reply", "user"):
            raise SBError("搜索范围仅支持: title / body / reply / user。")
        f_slug = normalize_forum(forum) if forum else ""
        params: dict[str, Any] = {"q": q, "field": fld, "limit": max(1, min(50, int(limit)))}
        if f_slug:
            params["forum"] = f_slug
        if cursor:
            params["cursor"] = cursor
        if self._use_cookie_web():
            if fld == "user":
                raise SBError("Cookie 网页模式暂仅支持帖子搜索（OIDC 令牌模式支持按用户搜索）。")
            page = self._call_web(self._web.search_web, q)
            return page, [], page.next_cursor
        data = self._api_request("/search/", params=params, require_auth=True)
        next_cur = str(data.get("next") or "")
        if fld == "user":
            users = [parse_user_brief(u, base_url=self.base_url) for u in (data.get("users") or []) if isinstance(u, dict)]
            return None, users, next_cur
        page = parse_topic_list(data, forum=f_slug, source="search", keyword=q, base_url=self.base_url)
        return page, [], next_cur

    def fetch_user(self, uid: int) -> UserProfile:
        data = self._api_request(f"/users/{int(uid)}/")
        prof = parse_user_profile(data, base_url=self.base_url)
        if not prof.message_token and self.config.has_cookie_auth():
            try:
                tok = self._web.fetch_user_message_token(uid)
                if tok:
                    prof.message_token = tok
                    prof.can_message = True
            except WebSessionError:
                pass
        return prof

    def fetch_user_topics(
        self,
        uid: int,
        *,
        forum: str = "",
        cursor: str = "",
        limit: int = 30,
    ) -> TopicListPage:
        """Fetch topics authored by `uid`, including off-topic (水区) posts.

        `/api/v1/topics/?author=<uid>` omits `off-topic` unless `forum=off-topic`
        is explicitly requested. In Cookie web mode, `/u/<uid>/` returns the full
        chronological topic list across all forums with web page cursors. Outside
        Cookie mode (or on web fallback), merge default and `off-topic` API pages.
        """
        f_slug = normalize_forum(forum) if forum else ""
        if f_slug:
            return self.fetch_topics(author=uid, forum=f_slug, sort="post", cursor=cursor, limit=limit)

        uid_i = int(uid)
        if self._use_cookie_web() or cursor.startswith(f"/u/{uid_i}/"):
            path = cursor or f"/u/{uid_i}/"
            try:
                return self._call_web(self._web.fetch_list_page, path, source="user_topics")
            except AuthRequiredError:
                raise
            except SBError:
                if cursor.startswith("/u/"):
                    raise

        if cursor:
            return self.fetch_topics(author=uid_i, sort="post", cursor=cursor, limit=limit)

        base_page = self.fetch_topics(author=uid_i, sort="post", limit=limit)
        try:
            water_page = self.fetch_topics(author=uid_i, forum="off-topic", sort="post", limit=limit)
        except SBError:
            return base_page

        if not water_page.topics:
            return base_page

        merged: dict[int, TopicSummary] = {}
        for item in (*base_page.topics, *water_page.topics):
            merged.setdefault(item.topic_id, item)
        ordered = sorted(merged.values(), key=lambda t: (t.created_ts, t.topic_id), reverse=True)
        total = max(len(ordered), base_page.total + water_page.total)
        return TopicListPage(
            topics=ordered[: max(1, int(limit))],
            sort="post",
            forum="",
            total=total,
            next_cursor=base_page.next_cursor or water_page.next_cursor,
            source=base_page.source,
        )

    def fetch_user_replies(self, uid: int, *, cursor: str = "", limit: int = 20) -> tuple[list[UserReplySummary], int, str]:
        params: dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
        if cursor:
            params["cursor"] = cursor
        data = self._api_request(f"/users/{int(uid)}/replies/", params=params)
        return parse_user_replies(data, base_url=self.base_url)

    def fetch_user_relations(
        self,
        uid: int,
        *,
        kind: str = "followers",
        cursor: str = "",
        limit: int = 30,
    ) -> tuple[list[UserBrief], int, str]:
        if kind not in ("followers", "following"):
            raise SBError("仅支持 followers 或 following。")
        params: dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
        if cursor:
            params["cursor"] = cursor
        data = self._api_request(f"/users/{int(uid)}/{kind}/", params=params)
        users = [parse_user_brief(u, base_url=self.base_url) for u in (data.get("users") or []) if isinstance(u, dict)]
        return users, int(data.get("total") or len(users)), str(data.get("next") or "")

    def fetch_me(self) -> MeProfile:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_me)
        data = self._api_request("/me/", require_auth=True)
        return parse_me_profile(data, base_url=self.base_url)

    def check_login_status(self) -> LoginStatus:
        if not self.config.has_auth():
            return LoginStatus(logged_in=False, state="unconfigured", message="未登录（访客模式）")
        try:
            me = self.fetch_me()
            mode = "Cookie" if self._use_cookie_web() else "OIDC"
            return LoginStatus(logged_in=True, state="logged_in", me=me, message=f"已登录 ({mode})")
        except AuthRequiredError as exc:
            return LoginStatus(logged_in=False, state="expired", message=str(exc))
        except SBError as exc:
            return LoginStatus(logged_in=False, state="error", message=str(exc))

    def fetch_my_points(self, *, cursor: str = "", limit: int = 30) -> PointsPage:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_my_points)
        params: dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
        if cursor:
            params["cursor"] = cursor
        data = self._api_request("/me/points/", params=params, require_auth=True)
        return parse_points_page(data)

    def fetch_bookmarked_replies(self, *, cursor: str = "", limit: int = 20) -> tuple[list[UserReplySummary], int, str]:
        params: dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
        if cursor:
            params["cursor"] = cursor
        data = self._api_request("/me/bookmarks/replies/", params=params, require_auth=True)
        return parse_user_replies(data, base_url=self.base_url)

    def fetch_blocked_users(self) -> list[UserBrief]:
        data = self._api_request("/me/blocked/", require_auth=True)
        return [parse_user_brief(u, base_url=self.base_url) for u in (data.get("users") or []) if isinstance(u, dict)]

    def fetch_mentions(self, *, query: str = "", topic_id: int | None = None, limit: int = 10) -> list[UserBrief]:
        params: dict[str, Any] = {"q": query, "limit": max(1, min(20, int(limit)))}
        if topic_id is not None:
            params["topic_id"] = int(topic_id)
        data = self._api_request("/users/mention/", params=params, require_auth=True)
        return [parse_user_brief(u, base_url=self.base_url) for u in (data.get("users") or []) if isinstance(u, dict)]

    # ── Notifications & Direct Messages ──────────────────────────

    def fetch_notifications(
        self,
        *,
        kinds: list[str] | None = None,
        cursor: str = "",
        limit: int = 30,
    ) -> NotificationPage:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_notifications, kinds=kinds)
        params: dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
        if kinds:
            params["kinds"] = ",".join(k.strip() for k in kinds if k.strip())
        if cursor:
            params["cursor"] = cursor
        data = self._api_request("/notifications/", params=params, require_auth=True)
        return parse_notifications(data, base_url=self.base_url)

    def mark_notifications_read(self) -> ActionResult:
        if self._use_cookie_web():
            res = self._call_web(self._web.mark_notifications_read)
            return ActionResult(ok=True, message=res.get("message", "已将全部通知标记为已读"), data=res)
        data = self._api_request("/notifications/read/", method="POST", require_auth=True)
        return ActionResult(ok=True, message="已将全部通知标记为已读", data=data)

    def fetch_conversations(self) -> list[MessageConversation]:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_conversations)
        data = self._api_request("/messages/", require_auth=True)
        return parse_conversations(data, base_url=self.base_url)

    def fetch_message_thread(self, token: str, *, before: int | None = None, limit: int = 40) -> MessageThread:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_message_thread, token)
        params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
        if before is not None:
            params["before"] = int(before)
        data = self._api_request(f"/messages/{urllib.parse.quote(token, safe='')}/", params=params, require_auth=True)
        return parse_message_thread(token, data, base_url=self.base_url)

    def send_message(self, token: str, content: str, *, reply_to: int | None = None) -> tuple[MessageItem, str]:
        text = (content or "").strip()
        if not text:
            raise SBError("私信内容不能为空。")
        if self._use_cookie_web():
            return self._call_web(self._web.send_message, token, text)
        payload: dict[str, Any] = {"content": text}
        if reply_to is not None:
            payload["reply_to"] = int(reply_to)
        data = self._api_request(
            f"/messages/{urllib.parse.quote(token, safe='')}/",
            method="POST",
            payload=payload,
            require_auth=True,
            idempotent=True,
        )
        msg = MessageItem(
            id=int(data.get("id") or 0),
            from_me=True,
            content=str(data.get("content") or text),
            content_md=str(data.get("content") or text),
            reply_to=int(data["reply_to"]) if data.get("reply_to") is not None else reply_to,
            created_at=str(data.get("created_at") or ""),
            read=bool(data.get("read", False)),
        )
        return msg, str(data.get("message") or "私信已发送")

    def pin_conversation(self, token: str, *, on: bool = True) -> ActionResult:
        data = self._api_request(
            f"/messages/{urllib.parse.quote(token, safe='')}/pin/",
            method="POST",
            payload={"on": bool(on)},
            require_auth=True,
        )
        return ActionResult(ok=True, message="已置顶对话" if data.get("pinned") else "已取消置顶", data=data)

    def mark_messages_read(self) -> ActionResult:
        data = self._api_request("/messages/read/", method="POST", require_auth=True)
        return ActionResult(ok=True, message="已将全部私信标记为已读", data=data)

    # ── Write Endpoints ──────────────────────────────────────────

    def create_topic(self, *, forum: str, title: str, body: str) -> ActionResult:
        f_slug = normalize_forum(forum)
        if not f_slug:
            raise SBError("请指定发帖版块（例如 general / tech / ai / off-topic）。")
        clean_title = (title or "").strip()
        clean_body = (body or "").strip()
        if not clean_title or not clean_body:
            raise SBError("标题和正文不能为空。")
        if self._use_cookie_web():
            res = self._call_web(self._web.create_topic, forum=f_slug, title=clean_title, body_text=clean_body)
            return ActionResult(ok=True, message=str(res.get("message") or "发帖成功"), data=res)
        data = self._api_request(
            "/topics/",
            method="POST",
            payload={"forum": f_slug, "title": clean_title, "body": clean_body},
            require_auth=True,
            idempotent=True,
        )
        msg = str(data.get("message") or "发帖成功")
        return ActionResult(ok=True, message=msg, data=data)

    def edit_topic(self, topic_id: int, *, title: str, body: str) -> ActionResult:
        clean_title = (title or "").strip()
        clean_body = (body or "").strip()
        if not clean_title or not clean_body:
            raise SBError("标题和正文不能为空。")
        data = self._api_request(
            f"/topics/{int(topic_id)}/edit/",
            method="POST",
            payload={"title": clean_title, "body": clean_body},
            require_auth=True,
        )
        return ActionResult(ok=True, message=str(data.get("message") or "主题已更新"), data=data)

    def delete_topic(self, topic_id: int, *, reason: str = "") -> ActionResult:
        payload = {"reason": reason} if reason else {}
        data = self._api_request(
            f"/topics/{int(topic_id)}/delete/",
            method="POST",
            payload=payload,
            require_auth=True,
        )
        return ActionResult(ok=True, message=str(data.get("message") or "主题已删除"), data=data)

    def post_reply(self, topic_id: int, body: str) -> ActionResult:
        clean_body = (body or "").strip()
        if not clean_body:
            raise SBError("回复内容不能为空。")
        if self._use_cookie_web():
            res = self._call_web(self._web.post_reply, topic_id, clean_body)
            return ActionResult(ok=True, message=str(res.get("message") or "回复成功"), data=res)
        data = self._api_request(
            f"/topics/{int(topic_id)}/replies/",
            method="POST",
            payload={"body": clean_body},
            require_auth=True,
            idempotent=True,
        )
        return ActionResult(ok=True, message=str(data.get("message") or "回复成功"), data=data)

    def edit_reply(self, reply_id: int, body: str) -> ActionResult:
        clean_body = (body or "").strip()
        if not clean_body:
            raise SBError("回复内容不能为空。")
        data = self._api_request(
            f"/replies/{int(reply_id)}/edit/",
            method="POST",
            payload={"body": clean_body},
            require_auth=True,
        )
        return ActionResult(ok=True, message=str(data.get("message") or "回复已更新"), data=data)

    def delete_reply(self, reply_id: int, *, reason: str = "") -> ActionResult:
        payload = {"reason": reason} if reason else {}
        data = self._api_request(
            f"/replies/{int(reply_id)}/delete/",
            method="POST",
            payload=payload,
            require_auth=True,
        )
        return ActionResult(ok=True, message=str(data.get("message") or "回复已删除"), data=data)

    def vote_topic(self, topic_id: int, action: str = "up") -> ActionResult:
        act = action.strip().lower()
        if act not in ("up", "down"):
            raise SBError("投票动作仅支持 up（支持）或 down（反对）。")
        if self._use_cookie_web():
            res = self._call_web(self._web.vote_topic, topic_id, act)
            return ActionResult(ok=True, message=str(res.get("message") or "投票成功"), data=res)
        data = self._api_request(
            f"/topics/{int(topic_id)}/vote/",
            method="POST",
            payload={"action": act},
            require_auth=True,
        )
        if not data or data.get("ok") == 0 or data.get("error"):
            raise SBError(str(data.get("message") or data.get("error_description") or "服务器未确认投票，请刷新查看。"))
        verb = "已支持" if act == "up" else "已反对"
        return ActionResult(
            ok=True,
            message=f"{verb}（支持 {data.get('like_count', 0)} / 反对 {data.get('dislike_count', 0)}）",
            data=data,
        )

    def light_reply(self, reply_id: int, action: str = "light", *, topic_id: int | None = None) -> ActionResult:
        act = action.strip().lower()
        if act not in ("light", "unlight"):
            raise SBError("点亮动作仅支持 light（点亮）或 unlight（点灭）。")
        if self._use_cookie_web():
            res = self._call_web(self._web.light_reply, reply_id, topic_id=topic_id, action=act)
            return ActionResult(ok=True, message=str(res.get("message") or "操作成功"), data=res)
        data = self._api_request(
            f"/replies/{int(reply_id)}/light/",
            method="POST",
            payload={"action": act},
            require_auth=True,
        )
        verb = "已点亮" if act == "light" else "已点灭"
        return ActionResult(ok=True, message=f"{verb}（当前点亮 {data.get('light_count', 0)}）", data=data)

    def bookmark_topic(self, topic_id: int, *, on: bool = True) -> ActionResult:
        if self._use_cookie_web():
            res = self._call_web(self._web.bookmark_topic, topic_id, on=on)
            return ActionResult(ok=True, message=str(res.get("message") or "收藏状态已更新"), data=res)
        data = self._api_request(
            f"/topics/{int(topic_id)}/bookmark/",
            method="POST",
            payload={"on": bool(on)},
            require_auth=True,
        )
        msg = f"已收藏主题（总收藏 {data.get('bookmark_count', 0)}）" if data.get("bookmarked") else "已取消收藏"
        return ActionResult(ok=True, message=msg, data=data)

    def bookmark_reply(self, reply_id: int, *, on: bool = True) -> ActionResult:
        data = self._api_request(
            f"/replies/{int(reply_id)}/bookmark/",
            method="POST",
            payload={"on": bool(on)},
            require_auth=True,
        )
        msg = "已收藏该回帖" if data.get("saved") else "已取消收藏回帖"
        return ActionResult(ok=True, message=msg, data=data)

    def follow_user(self, uid: int, *, on: bool = True) -> ActionResult:
        data = self._api_request(
            f"/users/{int(uid)}/follow/",
            method="POST",
            payload={"on": bool(on)},
            require_auth=True,
        )
        msg = str(data.get("message") or ("已关注" if data.get("following") else "已取消关注"))
        return ActionResult(ok=True, message=msg, data=data)

    def block_user(self, uid: int, *, on: bool = True) -> ActionResult:
        data = self._api_request(
            f"/users/{int(uid)}/block/",
            method="POST",
            payload={"on": bool(on)},
            require_auth=True,
        )
        msg = str(data.get("message") or ("已拉黑" if data.get("blocked") else "已解除拉黑"))
        return ActionResult(ok=True, message=msg, data=data)

    def report(self, *, target_type: str, target_id: int, reason: str, detail: str = "") -> ActionResult:
        t = target_type.strip().lower()
        if t not in ("topic", "reply", "user"):
            raise SBError("举报类型仅支持 topic / reply / user。")
        data = self._api_request(
            "/report/",
            method="POST",
            payload={"type": t, "id": int(target_id), "reason": reason.strip(), "detail": detail.strip()},
            require_auth=True,
        )
        return ActionResult(ok=True, message=str(data.get("message") or "举报已提交"), data=data)

    # ── First-Post Notice ────────────────────────────────────────

    def fetch_posting_notice(self) -> PostingNotice:
        data = self._api_request("/me/posting-notice/", require_auth=True)
        return parse_posting_notice(data)

    def start_posting_notice(self) -> dict[str, Any]:
        return self._api_request("/me/posting-notice/start/", method="POST", require_auth=True)

    def acknowledge_posting_notice(self) -> dict[str, Any]:
        return self._api_request("/me/posting-notice/acknowledge/", method="POST", require_auth=True)

    # ── Check-in (official app endpoint; gracefully handles 403) ─

    def fetch_checkin_status(self) -> CheckinStatus:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_checkin_status)
        data = self._api_request("/checkin/", require_auth=True)
        return parse_checkin_status(data)

    def do_checkin(self, *, message: str = "", crit_card: bool = False) -> CheckinStatus:
        if self._use_cookie_web():
            return self._call_web(self._web.fetch_checkin_status)
        payload: dict[str, Any] = {"crit_card": bool(crit_card)}
        if message.strip():
            payload["message"] = message.strip()
        data = self._api_request("/checkin/", method="POST", payload=payload, require_auth=True)
        return parse_checkin_status(data)
