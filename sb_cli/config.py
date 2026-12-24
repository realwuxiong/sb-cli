"""Configuration, OAuth token storage, cache, and bounded log helpers for sb-cli."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://sb.sb"
DEFAULT_RSS_URL = "https://sb.sb/rss.xml"
DEFAULT_REDIRECT_PORT = 18423
DEFAULT_SCOPES = "openid profile api:read api:write api:messages offline_access"
DEFAULT_USER_AGENT = "sb-cli/0.1.1 (+https://github.com/realwuxiong/sb-cli)"
MAX_TOTAL_LOG_BYTES = 20 * 1024 * 1024  # Hard cap (20 MiB) across all CLI logs


def get_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base) / "sb-cli"
    return Path.home() / ".config" / "sb-cli"


def get_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base) / "sb-cli"
    return Path.home() / ".cache" / "sb-cli"


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


def get_log_path() -> Path:
    return get_config_dir() / "sb.log"


def get_list_cache_path() -> Path:
    return get_cache_dir() / "last_list.json"


@dataclass
class Config:
    base_url: str = DEFAULT_BASE_URL
    rss_url: str = DEFAULT_RSS_URL
    user_agent: str = DEFAULT_USER_AGENT
    proxy: str = ""
    # OIDC / Bearer token credentials
    client_id: str = ""
    client_secret: str = ""
    redirect_port: int = DEFAULT_REDIRECT_PORT
    access_token: str = ""
    refresh_token: str = ""
    token_expires_at: float = 0.0
    scopes: str = ""
    # Display & interaction preferences
    theme: str = "auto"  # "auto" | "light" | "dark"
    sort_by: str = ""  # "" (server/user default) | "comment" | "post"
    layout: str = ""  # "" (server/user default) | "tree" | "flat"
    notify_bell: bool = True
    notify_interval: int = 60  # Seconds (0 disables background polling)
    image_protocol: str = "auto"  # "auto" | "kitty" | "iterm2" | "sixel" | "off"

    def effective_base_url(self) -> str:
        val = (os.environ.get("SB_BASE_URL", "").strip() or self.base_url or DEFAULT_BASE_URL).rstrip("/")
        return val or DEFAULT_BASE_URL

    def effective_rss_url(self) -> str:
        env_base = os.environ.get("SB_BASE_URL", "").strip().rstrip("/")
        if env_base:
            return f"{env_base}/rss.xml"
        return self.rss_url.strip() or f"{self.effective_base_url()}/rss.xml"

    def effective_user_agent(self) -> str:
        return (
            os.environ.get("SB_UA", "").strip()
            or os.environ.get("SB_USER_AGENT", "").strip()
            or self.user_agent.strip()
            or DEFAULT_USER_AGENT
        )

    def effective_proxy(self) -> str:
        return os.environ.get("SB_PROXY", "").strip() or self.proxy.strip()

    def effective_client_id(self) -> str:
        return os.environ.get("SB_CLIENT_ID", "").strip() or self.client_id.strip()

    def effective_token(self) -> str:
        return os.environ.get("SB_TOKEN", "").strip() or self.access_token.strip()

    def has_env_token(self) -> bool:
        return bool(os.environ.get("SB_TOKEN", "").strip())

    def has_auth(self) -> bool:
        return bool(self.effective_token() or self.refresh_token.strip())

    def token_is_expiring(self, margin_seconds: int = 45) -> bool:
        if self.has_env_token():
            return False
        if not self.access_token.strip():
            return bool(self.refresh_token.strip())
        if self.token_expires_at <= 0:
            return False
        return time.time() >= (self.token_expires_at - margin_seconds)

    def effective_theme(self) -> str:
        val = (os.environ.get("SB_THEME", "").strip() or self.theme or "auto").lower()
        return val if val in ("auto", "light", "dark") else "auto"

    def effective_sort_by(self) -> str:
        env_val = os.environ.get("SB_SORT", "").strip().lower()
        for candidate in (env_val, self.sort_by):
            if candidate in ("comment", "post"):
                return candidate
        return "comment"

    def effective_layout(self) -> str:
        env_val = os.environ.get("SB_LAYOUT", "").strip().lower()
        for candidate in (env_val, self.layout):
            if candidate in ("tree", "flat"):
                return candidate
        return "tree"

    def effective_notify_bell(self) -> bool:
        env_val = os.environ.get("SB_NOTIFY_BELL", "").strip().lower()
        if env_val in ("0", "false", "no", "off"):
            return False
        if env_val in ("1", "true", "yes", "on"):
            return True
        return bool(self.notify_bell)

    def effective_notify_interval(self) -> int:
        env_val = os.environ.get("SB_NOTIFY_INTERVAL", "").strip()
        val = self.notify_interval
        if env_val:
            try:
                val = int(env_val)
            except ValueError:
                pass
        if val <= 0:
            return 0
        return max(15, min(3600, int(val)))

    def effective_image_protocol(self) -> str:
        val = (
            os.environ.get("SB_IMAGE_PROTOCOL", "").strip()
            or self.image_protocol
            or "auto"
        ).lower()
        return val if val in ("auto", "kitty", "iterm2", "sixel", "off") else "auto"

    def effective_redirect_port(self) -> int:
        try:
            p = int(self.redirect_port)
        except (TypeError, ValueError):
            p = DEFAULT_REDIRECT_PORT
        return p if 1024 <= p <= 65535 else DEFAULT_REDIRECT_PORT


def load_config(path: Path | None = None) -> Config:
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return Config()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Config()
    if not isinstance(data, dict):
        return Config()

    raw_theme = str(data.get("theme", "auto") or "auto").lower()
    raw_sort = str(data.get("sort_by", "") or "").lower().strip()
    raw_layout = str(data.get("layout", "") or "").lower().strip()
    raw_img = str(data.get("image_protocol", "auto") or "auto").lower().strip()
    try:
        raw_port = int(data.get("redirect_port", DEFAULT_REDIRECT_PORT))
    except (TypeError, ValueError):
        raw_port = DEFAULT_REDIRECT_PORT
    if not (1024 <= raw_port <= 65535):
        raw_port = DEFAULT_REDIRECT_PORT
    try:
        raw_exp = float(data.get("token_expires_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        raw_exp = 0.0
    try:
        raw_interval = int(data.get("notify_interval", 60))
    except (TypeError, ValueError):
        raw_interval = 60
    raw_interval = max(15, min(3600, raw_interval)) if raw_interval > 0 else 0

    return Config(
        base_url=str(data.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/"),
        rss_url=str(data.get("rss_url", DEFAULT_RSS_URL) or DEFAULT_RSS_URL),
        user_agent=str(data.get("user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT),
        proxy=str(data.get("proxy", "") or ""),
        client_id=str(data.get("client_id", "") or ""),
        client_secret=str(data.get("client_secret", "") or ""),
        redirect_port=raw_port,
        access_token=str(data.get("access_token", "") or ""),
        refresh_token=str(data.get("refresh_token", "") or ""),
        token_expires_at=raw_exp,
        scopes=str(data.get("scopes", "") or ""),
        theme=raw_theme if raw_theme in ("auto", "light", "dark") else "auto",
        sort_by=raw_sort if raw_sort in ("comment", "post") else "",
        layout=raw_layout if raw_layout in ("tree", "flat") else "",
        notify_bell=bool(data.get("notify_bell", True)),
        notify_interval=raw_interval,
        image_protocol=raw_img if raw_img in ("auto", "kitty", "iterm2", "sixel", "off") else "auto",
    )


def save_config(cfg: Config, path: Path | None = None) -> Path:
    cfg_path = path or get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n"
    cfg_path.write_text(content, encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return cfg_path


def clear_config(path: Path | None = None) -> bool:
    cfg_path = path or get_config_path()
    if cfg_path.exists():
        cfg_path.unlink()
        return True
    return False


def mask_secret(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return "(未设置)"
    if len(raw) <= 10:
        return raw[:2] + "***"
    return f"{raw[:6]}...{raw[-4:]}"


def _trim_log_file_to_bytes(path: Path, max_bytes: int) -> None:
    if not path.exists():
        return
    try:
        raw = path.read_bytes()
    except OSError:
        return
    if len(raw) <= max_bytes:
        return
    if max_bytes <= 0:
        path.write_bytes(b"")
        return
    tail = raw[-max_bytes:]
    nl = tail.find(b"\n")
    if nl != -1 and nl + 1 < len(tail):
        tail = tail[nl + 1 :]
    else:
        tail = tail.decode("utf-8", errors="ignore").encode("utf-8")[-max_bytes:]
    path.write_bytes(tail)


def get_total_log_bytes(*, log_path: Path | None = None) -> int:
    primary = log_path or get_log_path()
    files: list[Path] = [primary]
    if log_path is None:
        for base_dir in (get_config_dir(), get_cache_dir()):
            if base_dir.exists():
                for p in sorted(base_dir.glob("*.log")):
                    if p != primary:
                        files.append(p)
    total = 0
    seen: set[Path] = set()
    for p in files:
        rp = p.resolve() if p.exists() else p
        if rp in seen:
            continue
        seen.add(rp)
        try:
            if p.exists():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def enforce_total_log_limit(
    *,
    max_total_bytes: int = MAX_TOTAL_LOG_BYTES,
    log_path: Path | None = None,
) -> int:
    total = get_total_log_bytes(log_path=log_path)
    if total <= max_total_bytes:
        return total
    primary = log_path or get_log_path()
    target = max(0, int(max_total_bytes * 0.8))
    if primary.exists():
        _trim_log_file_to_bytes(primary, target)
    return get_total_log_bytes(log_path=log_path)


def append_cli_log(
    category: str,
    status: str,
    message: str,
    *,
    path: Path | None = None,
    max_total_bytes: int = MAX_TOTAL_LOG_BYTES,
) -> Path:
    log_path = path or get_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +0800")
    clean_msg = " ".join(str(message).splitlines()).strip()
    line = f"{ts} [{category}] [{status}] {clean_msg}\n"
    line_bytes = line.encode("utf-8")
    if len(line_bytes) > max_total_bytes:
        line_bytes = line_bytes[: max(0, max_total_bytes - 1)] + b"\n"
    with log_path.open("ab") as fh:
        fh.write(line_bytes)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    enforce_total_log_limit(max_total_bytes=max_total_bytes, log_path=log_path)
    return log_path


def read_cli_logs(lines: int = 30, *, path: Path | None = None) -> list[str]:
    log_path = path or get_log_path()
    if not log_path.exists():
        return []
    try:
        raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    n = max(1, int(lines))
    return [ln for ln in raw_lines[-n:] if ln.strip()]


def format_byte_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def save_list_cache(items: list[dict[str, Any]], path: Path | None = None) -> None:
    cache_path = path or get_list_cache_path()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "items": items,
    }
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_list_cache(path: Path | None = None) -> list[dict[str, Any]]:
    cache_path = path or get_list_cache_path()
    if not cache_path.exists():
        return []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        items = data.get("items", []) if isinstance(data, dict) else []
        return items if isinstance(items, list) else []
    except (OSError, json.JSONDecodeError):
        return []
