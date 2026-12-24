"""OpenID Connect (Authorization Code + PKCE S256) authentication for sb.sb."""

from __future__ import annotations

import base64
import hashlib
import html
import http.server
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from sb_cli.config import Config, DEFAULT_SCOPES


class OAuthError(Exception):
    """Raised when OIDC discovery, authorization, token exchange, or refresh fails."""


@dataclass
class OIDCEndpoints:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str
    userinfo_endpoint: str


@dataclass
class TokenBundle:
    access_token: str
    refresh_token: str = ""
    expires_in: int = 900
    scope: str = ""
    token_type: str = "Bearer"


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def default_endpoints(base_url: str) -> OIDCEndpoints:
    base = base_url.rstrip("/")
    return OIDCEndpoints(
        issuer=f"{base}/oidc",
        authorization_endpoint=f"{base}/oidc/authorize",
        token_endpoint=f"{base}/oidc/token",
        revocation_endpoint=f"{base}/oidc/revoke",
        userinfo_endpoint=f"{base}/oidc/userinfo",
    )


def _build_opener(cfg: Config) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    proxy = cfg.effective_proxy()
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def discover_oidc(cfg: Config, *, timeout: int = 12) -> OIDCEndpoints:
    base = cfg.effective_base_url()
    fallback = default_endpoints(base)
    url = f"{base}/.well-known/openid-configuration"
    opener = _build_opener(cfg)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": cfg.effective_user_agent(),
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            return fallback
        return OIDCEndpoints(
            issuer=str(data.get("issuer") or fallback.issuer),
            authorization_endpoint=str(data.get("authorization_endpoint") or fallback.authorization_endpoint),
            token_endpoint=str(data.get("token_endpoint") or fallback.token_endpoint),
            revocation_endpoint=str(data.get("revocation_endpoint") or fallback.revocation_endpoint),
            userinfo_endpoint=str(data.get("userinfo_endpoint") or fallback.userinfo_endpoint),
        )
    except Exception:
        return fallback


def build_authorize_url(
    *,
    authorization_endpoint: str,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    scopes: str = DEFAULT_SCOPES,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{authorization_endpoint}?{urllib.parse.urlencode(params)}"


def parse_callback_input(raw: str, *, expected_state: str = "") -> str:
    """Extract authorization code from a pasted callback URL or raw code string."""
    text = (raw or "").strip()
    if not text:
        raise OAuthError("未提供授权回调地址或授权码。")
    if text.startswith(("http://", "https://", "?", "/")) or "code=" in text:
        parsed = urllib.parse.urlparse(text if "://" in text else f"http://localhost/{text.lstrip('/')}")
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("error"):
            err = qs["error"][0]
            desc = qs.get("error_description", [""])[0]
            raise OAuthError(f"授权被拒绝（{err}）{': ' + desc if desc else ''}")
        if expected_state and qs.get("state") and qs["state"][0] != expected_state:
            raise OAuthError("回调 state 校验失败，请重新发起登录。")
        code = (qs.get("code") or [""])[0].strip()
        if not code:
            raise OAuthError("回调链接中未包含 code 参数。")
        return code
    return text


def _post_form(
    url: str,
    form_data: dict[str, str],
    *,
    cfg: Config,
    timeout: int = 15,
) -> tuple[int, dict[str, Any]]:
    opener = _build_opener(cfg)
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "User-Agent": cfg.effective_user_agent(),
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                payload = {}
            return resp.status, payload if isinstance(payload, dict) else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {"error": f"http_{exc.code}", "error_description": raw[:200]}
        return exc.code, payload if isinstance(payload, dict) else {}
    except urllib.error.URLError as exc:
        raise OAuthError(f"网络请求失败: {exc.reason}") from exc
    except TimeoutError as exc:
        raise OAuthError("OAuth 请求超时，请检查网络连接或代理设置。") from exc


def exchange_code_for_token(
    *,
    cfg: Config,
    token_endpoint: str,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    client_secret: str = "",
    timeout: int = 15,
) -> TokenBundle:
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if client_secret:
        form["client_secret"] = client_secret
    status, data = _post_form(token_endpoint, form, cfg=cfg, timeout=timeout)
    if status != 200 or not data.get("access_token"):
        err = data.get("error") or f"HTTP {status}"
        desc = data.get("error_description") or "换取令牌失败"
        raise OAuthError(f"换取访问令牌失败（{err}）：{desc}")
    return TokenBundle(
        access_token=str(data["access_token"]),
        refresh_token=str(data.get("refresh_token") or ""),
        expires_in=int(data.get("expires_in") or 900),
        scope=str(data.get("scope") or ""),
        token_type=str(data.get("token_type") or "Bearer"),
    )


def refresh_access_token(
    *,
    cfg: Config,
    token_endpoint: str | None = None,
    timeout: int = 15,
) -> TokenBundle:
    refresh_tok = cfg.refresh_token.strip()
    client_id = cfg.effective_client_id()
    if not refresh_tok:
        raise OAuthError("缺少 refresh_token，请重新登录。")
    if not client_id:
        raise OAuthError("缺少 client_id，无法刷新令牌，请重新登录。")
    endpoint = token_endpoint or default_endpoints(cfg.effective_base_url()).token_endpoint
    form = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_tok,
    }
    if cfg.client_secret.strip():
        form["client_secret"] = cfg.client_secret.strip()
    status, data = _post_form(endpoint, form, cfg=cfg, timeout=timeout)
    if status != 200 or not data.get("access_token"):
        err = data.get("error") or f"HTTP {status}"
        desc = data.get("error_description") or "令牌已失效或被撤销"
        raise OAuthError(f"刷新登录令牌失败（{err}）：{desc}")
    return TokenBundle(
        access_token=str(data["access_token"]),
        refresh_token=str(data.get("refresh_token") or refresh_tok),
        expires_in=int(data.get("expires_in") or 900),
        scope=str(data.get("scope") or cfg.scopes),
        token_type=str(data.get("token_type") or "Bearer"),
    )


def revoke_token(
    *,
    cfg: Config,
    token: str,
    revocation_endpoint: str | None = None,
    timeout: int = 10,
) -> bool:
    tok = (token or "").strip()
    if not tok:
        return False
    endpoint = revocation_endpoint or default_endpoints(cfg.effective_base_url()).revocation_endpoint
    form: dict[str, str] = {"token": tok}
    cid = cfg.effective_client_id()
    if cid:
        form["client_id"] = cid
    if cfg.client_secret.strip():
        form["client_secret"] = cfg.client_secret.strip()
    try:
        status, _ = _post_form(endpoint, form, cfg=cfg, timeout=timeout)
        return 200 <= status < 300
    except OAuthError:
        return False


def apply_token_bundle(cfg: Config, bundle: TokenBundle) -> None:
    cfg.access_token = bundle.access_token
    if bundle.refresh_token:
        cfg.refresh_token = bundle.refresh_token
    cfg.token_expires_at = time.time() + max(60, int(bundle.expires_in or 900))
    if bundle.scope:
        cfg.scopes = bundle.scope


class LoopbackCallbackServer:
    """Temporary RFC 8252 local HTTP server listening on 127.0.0.1:<port>/callback."""

    def __init__(self, *, port: int, expected_state: str, host: str = "127.0.0.1") -> None:
        self.host = host
        self.port = port
        self.expected_state = expected_state
        self.code: str = ""
        self.error: str = ""
        self._event = threading.Event()
        self._server: http.server.HTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def redirect_uri(self) -> str:
        return f"http://{self.host}:{self.port}/callback"

    def start(self) -> None:
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path not in ("/callback", "/callback/", "/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                if qs.get("error"):
                    err = qs["error"][0]
                    desc = qs.get("error_description", [""])[0]
                    outer.error = f"授权失败（{err}）{': ' + desc if desc else ''}"
                    body_txt = f"<h2>授权失败</h2><p>{html.escape(outer.error)}</p><p>请返回终端查看详情。</p>"
                    status = 400
                elif outer.expected_state and (qs.get("state") or [""])[0] != outer.expected_state:
                    outer.error = "回调 state 校验失败，请重新发起登录。"
                    body_txt = "<h2>校验失败</h2><p>state 不匹配，请返回终端重试。</p>"
                    status = 400
                elif not (qs.get("code") or [""])[0].strip():
                    outer.error = "回调中缺少 code 参数。"
                    body_txt = "<h2>缺少授权码</h2><p>请返回终端重试。</p>"
                    status = 400
                else:
                    outer.code = qs["code"][0].strip()
                    body_txt = (
                        "<h2>烧饼论坛 sb-cli 授权成功</h2>"
                        "<p>已获取授权码，您可以关闭此页面并返回终端。</p>"
                    )
                    status = 200

                page = (
                    "<!doctype html><html lang='zh-Hans'><meta charset='utf-8'>"
                    "<title>sb-cli 登录回调</title>"
                    "<body style='font-family:system-ui,sans-serif;max-width:480px;margin:48px auto;padding:0 16px;'>"
                    f"{body_txt}</body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                outer._event.set()

        class _ReuseHTTPServer(http.server.HTTPServer):
            allow_reuse_address = True

        self._server = _ReuseHTTPServer((self.host, self.port), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def wait(self, timeout: float = 180.0) -> str:
        if not self._event.wait(timeout=timeout):
            raise OAuthError("等待浏览器授权回调超时（请重试或使用 `--manual` 手动粘贴回调链接）。")
        if self.error:
            raise OAuthError(self.error)
        return self.code

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
