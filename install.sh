#!/usr/bin/env bash
set -euo pipefail

REPO="${SB_REPO:-realwuxiong/sb-cli}"
BRANCH="${SB_BRANCH:-master}"
STANDALONE_PY_VER="${SB_PYTHON_VER:-3.12.16}"
STANDALONE_PY_TAG="${SB_PYTHON_TAG:-20261215}"

UNINSTALL=0
PURGE=0
FORCE_STANDALONE_PY=0
INSTALL_PILLOW="${SB_INSTALL_PILLOW:-1}"
CUSTOM_INSTALL_DIR=""
CUSTOM_BIN_DIR=""
PYTHON_BIN=""
INSTALLED_METHOD=""

info()  { printf "\033[1;36m==>\033[0m %s\n" "$*"; }
ok()    { printf "\033[1;32m✓\033[0m %s\n" "$*"; }
warn()  { printf "\033[1;33m!\033[0m %s\n" "$*"; }
err()   { printf "\033[1;31m✗\033[0m %s\n" "$*" >&2; }

usage() {
    cat <<EOF
烧饼论坛 (sb.sb) CLI 一键安装 / 升级 / 卸载脚本

用法:
  curl -fsSL https://raw.githubusercontent.com/${REPO}/${BRANCH}/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/${REPO}/${BRANCH}/install.sh | bash -s -- [选项]

选项:
  --dir <路径>          指定安装目录（root 默认 /opt/sb-cli，普通用户默认 ~/.local/share/sb-cli）
  --bin-dir <路径>      指定可执行命令目录（root 默认 /usr/local/bin，普通用户默认 ~/.local/bin）
  --branch <分支>       指定安装分支（默认 ${BRANCH}）
  --standalone-python   强制使用隔离便携版 Python（不修改系统 Python）
  --no-pillow           跳过默认安装 Pillow（保持零第三方依赖，仅纯标准库）
  --uninstall           卸载 sb-cli（保留本地配置与令牌）
  --purge               配合 --uninstall，同时彻底删除本地配置、令牌、日志与缓存
  -h, --help            显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dir)
            CUSTOM_INSTALL_DIR="${2:-}"
            shift 2
            ;;
        --bin-dir)
            CUSTOM_BIN_DIR="${2:-}"
            shift 2
            ;;
        --branch)
            BRANCH="${2:-master}"
            shift 2
            ;;
        --standalone-python)
            FORCE_STANDALONE_PY=1
            shift
            ;;
        --no-pillow)
            INSTALL_PILLOW=0
            shift
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        --purge)
            PURGE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            err "未知参数: $1"
            usage
            exit 1
            ;;
    esac
done

detect_default_dirs() {
    if [[ "$(id -u)" -eq 0 ]]; then
        DEFAULT_INSTALL_DIR="/opt/sb-cli"
        DEFAULT_BIN_DIR="/usr/local/bin"
    else
        DEFAULT_INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/sb-cli"
        DEFAULT_BIN_DIR="$HOME/.local/bin"
    fi

    if [[ -z "$CUSTOM_INSTALL_DIR" ]]; then
        local existing_bin=""
        if [[ -n "$CUSTOM_BIN_DIR" && -f "$CUSTOM_BIN_DIR/sb" ]]; then
            existing_bin="$CUSTOM_BIN_DIR/sb"
        elif [[ -f "$DEFAULT_BIN_DIR/sb" ]]; then
            existing_bin="$DEFAULT_BIN_DIR/sb"
        elif command -v sb >/dev/null 2>&1; then
            existing_bin="$(command -v sb)"
        fi
        if [[ -n "$existing_bin" && -f "$existing_bin" ]]; then
            local detected_dir
            detected_dir="$(sed -n 's/^sys\.path\.insert(0, "\([^"]*\)")/\1/p' "$existing_bin" 2>/dev/null | head -n 1 || true)"
            if [[ -n "$detected_dir" && -d "$detected_dir/sb_cli" ]]; then
                DEFAULT_INSTALL_DIR="$detected_dir"
            fi
        fi
    fi

    INSTALL_DIR="${CUSTOM_INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
    BIN_DIR="${CUSTOM_BIN_DIR:-$DEFAULT_BIN_DIR}"
}

download_file() {
    local url="$1"
    local out="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$out"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$out" "$url"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import urllib.request, sys; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$url" "$out"
    else
        err "未找到 curl / wget，无法下载文件: $url"
        return 1
    fi
}

is_python_310_plus() {
    local py="$1"
    [[ -n "$py" && -x "$py" ]] || return 1
    "$py" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

find_existing_python() {
    local cand path
    if is_python_310_plus "${INSTALL_DIR}/.python/bin/python3"; then
        PYTHON_BIN="${INSTALL_DIR}/.python/bin/python3"
        return 0
    fi
    if [[ "$FORCE_STANDALONE_PY" -eq 1 ]]; then
        return 1
    fi
    if is_python_310_plus "${INSTALL_DIR}/.venv/bin/python3"; then
        PYTHON_BIN="${INSTALL_DIR}/.venv/bin/python3"
        return 0
    fi
    for cand in python3 python3.13 python3.12 python3.11 python3.10; do
        path="$(command -v "$cand" 2>/dev/null || true)"
        if [[ -n "$path" ]] && is_python_310_plus "$path"; then
            PYTHON_BIN="$path"
            return 0
        fi
    done
    for path in /opt/homebrew/bin/python3 /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3.10; do
        if is_python_310_plus "$path"; then
            PYTHON_BIN="$path"
            return 0
        fi
    done
    return 1
}

try_install_system_python() {
    local sudo_cmd=""
    if [[ "$(id -u)" -ne 0 ]]; then
        if command -v brew >/dev/null 2>&1; then
            info "尝试通过 Homebrew 安装 python3 ..."
            brew install python@3.12 >/dev/null 2>&1 || brew install python3 >/dev/null 2>&1 || return 1
            return 0
        fi
        if command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
            sudo_cmd="sudo"
        else
            return 1
        fi
    fi

    if command -v apt-get >/dev/null 2>&1; then
        info "尝试通过 apt-get 安装 python3 ..."
        $sudo_cmd apt-get update -qq >/dev/null 2>&1 || true
        $sudo_cmd env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 >/dev/null 2>&1 || return 1
    elif command -v dnf >/dev/null 2>&1; then
        $sudo_cmd dnf install -y -q python3 >/dev/null 2>&1 || return 1
    elif command -v yum >/dev/null 2>&1; then
        $sudo_cmd yum install -y -q python3 >/dev/null 2>&1 || return 1
    elif command -v apk >/dev/null 2>&1; then
        $sudo_cmd apk add --no-cache python3 >/dev/null 2>&1 || return 1
    elif command -v pacman >/dev/null 2>&1; then
        $sudo_cmd pacman -Sy --noconfirm --needed python >/dev/null 2>&1 || return 1
    else
        return 1
    fi
    return 0
}

detect_standalone_triple() {
    local os arch libc
    os="$(uname -s)"
    arch="$(uname -m)"
    case "$arch" in
        x86_64|amd64) arch="x86_64" ;;
        aarch64|arm64) arch="aarch64" ;;
        *) return 1 ;;
    esac
    case "$os" in
        Linux)
            libc="gnu"
            if [[ -f /etc/alpine-release ]] || (ldd --version 2>&1 | grep -qi musl); then
                libc="musl"
            fi
            echo "${arch}-unknown-linux-${libc}"
            ;;
        Darwin)
            echo "${arch}-apple-darwin"
            ;;
        *) return 1 ;;
    esac
}

install_standalone_python() {
    local triple
    triple="$(detect_standalone_triple)" || {
        err "当前架构 ($(uname -s)/$(uname -m)) 暂不支持自动下载便携版 Python，请手动安装 Python 3.10+ 后重试。"
        return 1
    }
    local filename="cpython-${STANDALONE_PY_VER}+${STANDALONE_PY_TAG}-${triple}-install_only_stripped.tar.gz"
    local url="https://github.com/astral-sh/python-build-standalone/releases/download/${STANDALONE_PY_TAG}/cpython-${STANDALONE_PY_VER}%2B${STANDALONE_PY_TAG}-${triple}-install_only_stripped.tar.gz"
    local py_dir="${INSTALL_DIR}/.python"
    local tmp_dir
    tmp_dir="$(mktemp -d)"

    info "未找到系统 Python 3.10+，正在安装隔离便携版 Python ${STANDALONE_PY_VER} 到 ${py_dir} ..."
    if ! download_file "$url" "$tmp_dir/${filename}"; then
        rm -rf "$tmp_dir"
        err "下载便携版 Python 失败: ${url}"
        return 1
    fi
    mkdir -p "$tmp_dir/extract"
    tar -xzf "$tmp_dir/${filename}" -C "$tmp_dir/extract"
    mkdir -p "$INSTALL_DIR"
    rm -rf "$py_dir"
    mv "$tmp_dir/extract/python" "$py_dir"
    rm -rf "$tmp_dir"
    PYTHON_BIN="${py_dir}/bin/python3"
    ok "已安装隔离便携版 Python: $("${PYTHON_BIN}" --version 2>&1)"
}

ensure_python() {
    if find_existing_python; then
        ok "检测到可用 Python: ${PYTHON_BIN} ($("${PYTHON_BIN}" --version 2>&1))"
        return 0
    fi
    if [[ "$FORCE_STANDALONE_PY" -ne 1 ]]; then
        if try_install_system_python && find_existing_python; then
            ok "已通过系统包管理器准备 Python: ${PYTHON_BIN}"
            return 0
        fi
    fi
    install_standalone_python
}

has_pillow() {
    local py="$1"
    [[ -n "$py" && -x "$py" ]] || return 1
    if "$py" -c 'from PIL import Image' >/dev/null 2>&1; then
        return 0
    fi
    if [[ -d "${INSTALL_DIR}/.deps" ]]; then
        PYTHONPATH="${INSTALL_DIR}/.deps${PYTHONPATH:+:$PYTHONPATH}" "$py" -c 'from PIL import Image' >/dev/null 2>&1 && return 0
    fi
    return 1
}

pip_install_pillow_into_py() {
    local py="$1"
    if ! "$py" -m pip --version >/dev/null 2>&1; then
        "$py" -m ensurepip --upgrade >/dev/null 2>&1 || return 1
    fi
    "$py" -m pip install --quiet --disable-pip-version-check --prefer-binary "Pillow>=10.0" >/dev/null 2>&1 \
        || "$py" -m pip install --quiet --disable-pip-version-check --prefer-binary Pillow >/dev/null 2>&1
}

ensure_pillow() {
    if [[ "$INSTALL_PILLOW" -eq 0 ]]; then
        info "已跳过 Pillow 安装（--no-pillow），仅使用纯标准库。"
        return 0
    fi
    if has_pillow "$PYTHON_BIN"; then
        ok "检测到已安装 Pillow（支持终端内联图片全格式解码）"
        return 0
    fi
    info "正在安装 Pillow（用于终端内联图片 WebP/JPEG/GIF/PNG 高清解码）..."
    case "$PYTHON_BIN" in
        "${INSTALL_DIR}/.python/"*|"${INSTALL_DIR}/.venv/"*)
            if pip_install_pillow_into_py "$PYTHON_BIN" && has_pillow "$PYTHON_BIN"; then
                ok "已在隔离环境中安装 Pillow"
                return 0
            fi
            warn "自动安装 Pillow 失败（sb-cli 仍可正常使用）。"
            return 0
            ;;
    esac
    local venv_dir="${INSTALL_DIR}/.venv"
    local venv_py="${venv_dir}/bin/python3"
    if ! is_python_310_plus "$venv_py"; then
        rm -rf "$venv_dir"
        "${PYTHON_BIN}" -m venv "$venv_dir" >/dev/null 2>&1 || rm -rf "$venv_dir"
    fi
    if is_python_310_plus "$venv_py" && pip_install_pillow_into_py "$venv_py" && has_pillow "$venv_py"; then
        PYTHON_BIN="$venv_py"
        ok "已在隔离虚拟环境 ${venv_dir} 中安装 Pillow"
        return 0
    fi
    rm -rf "$venv_dir"
    if "${PYTHON_BIN}" -m pip --version >/dev/null 2>&1; then
        local deps_dir="${INSTALL_DIR}/.deps"
        mkdir -p "$deps_dir"
        if "${PYTHON_BIN}" -m pip install --quiet --disable-pip-version-check --prefer-binary --target "$deps_dir" Pillow >/dev/null 2>&1 \
            && has_pillow "$PYTHON_BIN"; then
            ok "已在隔离依赖目录 ${deps_dir} 中安装 Pillow"
            return 0
        fi
        rm -rf "$deps_dir"
    fi
    warn "自动安装 Pillow 失败（sb-cli 仍可正常使用，仅部分 WebP/JPEG 图片回退链接显示）。"
    return 0
}

do_uninstall() {
    info "正在卸载 sb-cli ..."
    rm -f "${BIN_DIR}/sb" "${BIN_DIR}/sbcli"
    ok "已移除命令入口: ${BIN_DIR}/sb, ${BIN_DIR}/sbcli"
    if [[ -d "$INSTALL_DIR" && -d "$INSTALL_DIR/sb_cli" ]]; then
        rm -rf "$INSTALL_DIR"
        ok "已移除安装目录: ${INSTALL_DIR}"
    fi
    if [[ "$PURGE" -eq 1 ]]; then
        rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/sb-cli" "${XDG_CACHE_HOME:-$HOME/.cache}/sb-cli"
        ok "已彻底清除本地配置、令牌、日志与缓存目录"
    else
        warn "本地配置与令牌已保留（如需彻底清除请加 --purge）。"
    fi
    ok "卸载完成。"
}

install_from_git() {
    local repo_url="https://github.com/${REPO}.git"
    if [[ -e "$INSTALL_DIR/.git" ]]; then
        info "检测到已有 Git 安装目录，正在拉取最新代码: ${INSTALL_DIR}"
        if ! git -C "$INSTALL_DIR" fetch "$repo_url" "$BRANCH" 2>/dev/null; then
            git -C "$INSTALL_DIR" fetch origin "$BRANCH" || return 1
        fi
        git -C "$INSTALL_DIR" checkout --quiet --force -B "$BRANCH" FETCH_HEAD || return 1
    else
        info "正在从 GitHub 克隆 ${REPO} (${BRANCH}) 到 ${INSTALL_DIR} ..."
        mkdir -p "$(dirname "$INSTALL_DIR")"
        rm -rf "$INSTALL_DIR"
        git clone --depth=1 --branch "$BRANCH" "$repo_url" "$INSTALL_DIR"
    fi
    INSTALLED_METHOD="git"
}

install_from_tarball() {
    local tar_url="https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
    local tmp_dir
    tmp_dir="$(mktemp -d)"
    info "正在下载源码包 ${tar_url} ..."
    if ! download_file "$tar_url" "$tmp_dir/src.tar.gz"; then
        rm -rf "$tmp_dir"
        exit 1
    fi
    tar -xzf "$tmp_dir/src.tar.gz" -C "$tmp_dir"
    local extracted
    extracted="$(find "$tmp_dir" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    if [[ -z "$extracted" || ! -d "$extracted/sb_cli" ]]; then
        rm -rf "$tmp_dir"
        err "解压源码包失败，未找到 sb_cli 目录。"
        exit 1
    fi
    mkdir -p "$INSTALL_DIR"
    rm -rf "$INSTALL_DIR/sb_cli" "$INSTALL_DIR/tests"
    cp -R "$extracted/sb_cli" "$INSTALL_DIR/"
    [[ -d "$extracted/tests" ]] && cp -R "$extracted/tests" "$INSTALL_DIR/"
    for f in README.md pyproject.toml install.sh .gitignore; do
        [[ -f "$extracted/$f" ]] && cp "$extracted/$f" "$INSTALL_DIR/"
    done
    rm -rf "$tmp_dir"
    INSTALLED_METHOD="tarball"
}

write_tarball_meta() {
    [[ "$INSTALLED_METHOD" == "tarball" ]] || return 0
    "${PYTHON_BIN}" - "$REPO" "$BRANCH" "$INSTALL_DIR" <<'PY'
import json, sys, urllib.request
from datetime import datetime, timezone
from pathlib import Path

repo, branch, inst_dir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
commit = ""
try:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits/{branch}",
        headers={"User-Agent": "sb-cli-installer", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
        commit = str(data.get("sha") or "")
except Exception:
    pass
meta = {
    "repo": repo,
    "branch": branch,
    "commit": commit,
    "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "method": "tarball",
}
(inst_dir / ".install_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
PY
}

write_launchers() {
    mkdir -p "$BIN_DIR"
    local use_deps=0
    if [[ -d "${INSTALL_DIR}/.deps" ]]; then
        case "$PYTHON_BIN" in
            "${INSTALL_DIR}/.python/"*|"${INSTALL_DIR}/.venv/"*) ;;
            *) use_deps=1 ;;
        esac
    fi
    local installed_names=()
    for name in sb sbcli sb-cli; do
        local target="${BIN_DIR}/${name}"
        # Never follow or clobber a foreign symlink/binary (e.g. sing-box's /usr/local/bin/sb)
        if [[ "$name" == "sb" ]] && { [[ -L "$target" ]] || [[ -e "$target" ]]; }; then
            if ! grep -q "sb_cli\.cli" "$target" 2>/dev/null; then
                warn "检测到 ${target} 已存在且属于其他程序（如 sing-box），已保留原命令；请使用 sbcli 或 sb-cli 启动烧饼论坛。"
                continue
            fi
        fi
        rm -f "$target"
        {
            printf '#!%s\n' "${PYTHON_BIN}"
            printf 'import sys\n\n'
            printf 'sys.path.insert(0, "%s")\n' "${INSTALL_DIR}"
            if [[ "$use_deps" -eq 1 ]]; then
                printf 'sys.path.insert(1, "%s/.deps")\n' "${INSTALL_DIR}"
            fi
            printf '\nfrom sb_cli.cli import main\n\n'
            printf 'if __name__ == "__main__":\n'
            printf '    raise SystemExit(main())\n'
        } > "$target"
        chmod +x "$target"
        installed_names+=("${target}")
    done
    ok "已安装命令入口: ${installed_names[*]}"
}

main() {
    detect_default_dirs
    if [[ "$UNINSTALL" -eq 1 ]]; then
        do_uninstall
        exit 0
    fi
    if command -v git >/dev/null 2>&1; then
        install_from_git || {
            warn "git 克隆失败，自动回退为源码压缩包安装..."
            install_from_tarball
        }
    else
        install_from_tarball
    fi
    ensure_python
    ensure_pillow
    write_tarball_meta
    write_launchers

    local ver
    ver="$("${BIN_DIR}/sb" --version 2>/dev/null || echo "sb-cli")"
    ok "安装完成！当前版本: ${ver}"
    echo ""
    echo "常用命令:"
    echo "  sb                       # 启动全屏交互界面"
    echo "  sb login                 # 官方 OIDC PKCE 授权登录"
    echo "  sb list -k hot           # 查看今日热议"
    echo "  sb update                # 检查并一键更新"
}

main "$@"
