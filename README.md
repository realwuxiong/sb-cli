# sb-cli

轻量级、零第三方依赖（纯 Python 3 标准库）的 **烧饼论坛 (`sb.sb`)** 命令行 & 全屏交互客户端（支持鼠标单击与滚轮）。

基于烧饼论坛官方 `/api/v1/` JSON 接口与 OpenID Connect (PKCE S256) 构建，免登录即可浏览全部公开版块、今日热议、精华、红包与帖子回复；授权登录后支持发帖、回复（含楼中楼）、编辑、点赞/点亮、收藏、全站搜索、通知中心、私信对话、烧饼明细与钱包查询。

## 核心特性

- **全屏交互界面（直接输入 `sb` 启动）**：
  - 顶部状态栏实时显示登录账号（用户名、`Lv.N`、`N饼`）与可点击的未读提醒（`🔔 N未读`、`💬 M私信`）
  - 顶部版块与专题标签栏：全部、今日热议、综合、AI、主机、域名、优惠、交易、拼车、分享、技术、硬件、游戏、投资、水区、公告、精华、红包，支持 `←`/`→` 或鼠标单击切换
  - 底部常驻输入框 + 输入 `/` 实时弹出斜杠命令补全菜单（`↑`/`↓` 选择，`Tab` 补全）
  - 支持鼠标滚轮滚动、单击选帖/双击打开、帖子页 `Tab` 轮流选中楼层快速填入 `@作者 #楼层 `
- **原生支持楼中楼与简洁版双布局**：
  - 支持 `tree`（楼中楼，自动缩进展示每层 `box` 回复，`/floor <#楼层>` 或 `--floor` 展开全部楼中楼）与 `flat`（简洁版），以及正序/倒序、只看楼主、置顶回帖与亮了回帖高亮
- **Markdown 富文本终端渲染 + 原生高清看图**：
  - 自动将帖子 HTML 转为富文本 Markdown（标题、粗斜体、删除线、行内代码、代码块边框、引用块、列表、Unicode 表格、OSC 8 可点击链接）
  - 支持 Kitty / iTerm2 / Sixel 原生终端图片协议预览正文图片（一键安装脚本默认在隔离环境中安装 `Pillow` 解码 WebP/JPEG/GIF/PNG，也可加 `--no-pillow` 保持零依赖）
- **官方 OIDC + PKCE 授权登录（自动续期）**：
  - 无需复制 Cookie、无 CSRF 烦恼；支持本地 `127.0.0.1` 自动回调与无头服务器 `--manual` 手动粘贴回调模式
  - 访问令牌到期自动通过 `refresh_token` 无感刷新，登出自动调用 `/oidc/revoke` 吊销令牌
  - 内置首次发帖 30 秒发帖提示（`/api/v1/me/posting-notice/`）交互确认流程
- **通知中心 & 私信 & 烧饼明细**：
  - TUI 内默认每 60 秒后台轮询未读通知与私信（支持响铃提醒 `/notify bell`），也支持命令行 `sb notify --watch --desktop` 实时监听
  - 完整支持私信列表、查看对话、发送与引用回复私信（需勾选 `api:messages` 权限）
- **一键安装 & 自更新**：
  - 提供 `install.sh` 一键安装/升级/卸载脚本，内置 `sb update` 与 TUI 启动静默更新检查

## 一键安装

支持 Linux / macOS（自动复用系统 Python 3.10+ 或按需安装隔离便携版 Python，并在隔离环境中安装 `Pillow`；附加 `--no-pillow` 可保持纯标准库零依赖）：

```bash
curl -fsSL https://raw.githubusercontent.com/realwuxiong/sb-cli/master/install.sh | bash
```

升级与卸载：

```bash
sb update --check                                                                                 # 检查更新
sb update                                                                                         # 一键更新
curl -fsSL https://raw.githubusercontent.com/realwuxiong/sb-cli/master/install.sh | bash -s -- --uninstall          # 卸载（保留本地配置）
curl -fsSL https://raw.githubusercontent.com/realwuxiong/sb-cli/master/install.sh | bash -s -- --uninstall --purge  # 彻底卸载
```

## 快速开始

### 1. 直接启动全屏交互界面

```bash
sb
```

常用快捷键：
- `↑` / `↓` / 鼠标滚轮：选帖或滚动正文/回复/命令菜单
- `←` / `→`：首页切版块与专题；帖子页翻页；通知与用户页切标签
- `PgUp` / `PgDn`：翻页或大步滚动
- `Enter`：首页打开选中帖（有输入则搜索）；帖子/私信页直接发送输入框内容
- `Tab`：斜杠命令补全；帖子页循环选中楼层填入 `@作者 #楼层 `
- `Esc`：清空输入 / 返回上一级
- `Ctrl+R`：刷新当前页

内置斜杠命令（输入 `/` 弹出菜单）：

| 命令 | 说明 |
| --- | --- |
| `/open <ID或编号>[#楼层]` | 打开指定主题（支持 `#楼层` 定位） |
| `/new [版块]` | 调用 `$EDITOR` 编写并发布新主题 |
| `/reply [#楼层] <内容>` | 在当前帖子发表回复（也可直接输入回车） |
| `/edit [#楼层]` | 编辑自己的主题或指定楼层回复 |
| `/vote [up\|down]` | 支持或反对当前主题。投票后不可更改，工具栏会显示“已支持”或“已反对” |
| `/light <#楼层> [unlight]` | 点亮或点灭指定楼层回复 |
| `/bookmark [off]` | 收藏或取消收藏当前主题 |
| `/floor <#楼层>` | 展开指定一级楼层的全部楼中楼 |
| `/layout [tree\|flat]` | 切换楼中楼 / 简洁版布局 |
| `/order [asc\|desc]` | 切换回复正序 / 倒序 |
| `/op [on\|off]` | 只看楼主开关 |
| `/forum <版块\|all>` | 切换版块（如 `/forum ai`、`/forum 水区`） |
| `/kind <hot\|featured\|redpacket\|...>` | 切换专题流（热议/精华/红包/悬赏/投票/抽奖） |
| `/sort [comment\|post]` | 切换排序（最新回复 / 最新发布） |
| `/search [关键词]` | 全站搜索（未登录时筛选当前页） |
| `/user <UID>` | 查看用户主页、主题与回帖 |
| `/notify [read\|bell]` | 打开通知中心 / 全部标已读 / 开关响铃 |
| `/dm [token\|UID]` | 打开私信列表或进入指定对话 |
| `/points` | 查看烧饼收支明细与余额 |
| `/bookmarks` / `/following` | 查看我收藏的主题 / 我关注的人的主题 |
| `/image [编号\|协议]` | 原生终端图片协议预览图片或切换协议 |
| `/next` / `/prev` / `/refresh` | 翻页与刷新 |
| `/theme [light\|dark\|auto]` | 切换白底 / 黑底 / 自动主题 |
| `/update [now]` | 检查版本更新或立即升级 |
| `/back` / `/home` / `/help` / `/exit` | 返回 / 首页 / 帮助 / 退出 |

### 2. 登录配置（支持浏览器 Cookie / Copy as cURL，也支持官方 OIDC）

#### 方式一：浏览器 Cookie / Copy as cURL（推荐，和 nodeseek-cli 相同，无账号等级/注册天数限制）

1. 在浏览器打开 `https://sb.sb` 并登录。
2. 按 `F12` 打开开发者工具 -> `Network`，刷新页面，右键任意 `sb.sb` 请求 -> **Copy -> Copy as cURL (bash)**。
3. 在 `sb` 全屏交互界面中输入 `/login`，直接粘贴（支持多行粘贴）后按 `Enter`，即可自动提取 Cookie 和 User-Agent 并立即刷新顶部登录状态。
   （也可以在终端直接运行 `sb login` 或 `sb config import-curl` 导入。）

#### 方式二：官方 OIDC + PKCE 授权登录（可选，需账号已验证邮箱、注册满 30 天且 ≥ Lv.3）

1. 登录后直接访问 **`https://sb.sb/settings/developer/`**（个人设置 → 开发者应用），创建**公开客户端（Public）**，勾选同意《开发者条款》。
2. 回调地址填写：`http://127.0.0.1:18423/callback`（也可通过 `--port` 指定其他端口），权限勾选 `api:read`、`api:write`（需要私信再勾 `api:messages`）。
3. 在终端执行登录（后续可在 `https://sb.sb/settings/developer/apps/` 随时撤销授权）：

```bash
sb login --client-id <你的ClientID>            # 本机浏览器自动回调登录
sb login --client-id <你的ClientID> --manual   # 无头 SSH 服务器：手动粘贴回调链接或 code
```

> 关于每日签到：根据烧饼论坛官方接口规范，`/api/v1/checkin/` 仅对网页端与官方手机 App 开放（会员自建应用调用会返回 `403 client_not_first_party`）。执行 `sb checkin` 时会自动提示并给出网页签到地址 `https://sb.sb/checkin/`。

### 3. 非交互命令行用法

```bash
sb list                                # 浏览首页帖子
sb list -f ai -s post                  # 按最新发布查看 AI 版块
sb list -k hot                         # 查看今日热议
sb list -k redpacket                   # 查看红包帖
sb list --rss -f tech                  # 使用 RSS 源拉取技术版块
sb post 30606                          # 查看主题详情与楼中楼
sb post 30606 --layout flat --only-op  # 简洁版布局且只看楼主
sb post 30606 --floor 2                # 展开第 2 楼的全部楼中楼
sb post 30606 --images                 # 原生终端协议预览正文图片
sb search vps --field title -f hosting # 全站搜索主机区标题
sb search Showfom --field user         # 搜索用户
sb new -f off-topic -t "标题" "正文"    # 发布新主题（支持 --file / -e）
sb reply 30606 "前排支持"               # 回复主题
sb reply 30606 --to 2 "同意楼上"        # 回复 2 楼（自动进入楼中楼）
sb edit 30606 -e                       # 用 $EDITOR 编辑自己的主题
sb vote 30606 up                       # 支持主题
sb light 513025 light --topic-id 30606 # 点亮回帖（Cookie 模式需指定主题 ID）
sb bookmark 30606                      # 收藏主题
sb user 1 -t topics                    # 查看 UID 1 用户资料与主题
sb user 1 -t replies                   # 查看 UID 1 历史回帖
sb whoami                              # 查看当前登录账号、烧饼与钱包
sb points                              # 查看烧饼明细
sb notify                              # 查看通知中心
sb notify --read                       # 全部通知标为已读
sb notify --watch --desktop            # 后台监听新通知并桌面提醒
sb dm list                             # 查看私信会话列表
sb dm read 1                           # 查看第 1 个私信会话
sb dm send 1 你好                      # 给指定 UID 或 token 发送私信
sb watch -f trade -k vps               # 持续监控交易区新帖
sb categories                          # 查看全部版块与专题
sb config show                         # 查看当前配置
sb update --check                      # 检查更新
```
