# 韩信服务端（hanxin-server）

[English](README.md)

用 iPhone 指挥你 Mac 上的 Claude Code。

韩信 = 一个 iPhone App + 这个跑在你自己 Mac 上的小服务端。你在手机上和一个持续的 Claude Code
对话聊天，它用你 Mac 上的文件、工具和你自己的 Claude Code 登录来回答。费时的活会变成后台任务，
你不在电脑前时也在 Mac 上跑，做完或需要你回答时推送到手机。有风险的动作（推代码、部署、发邮件）
会被拦下，等你在手机上点「批准」。

除了推送通知，什么都不在云上：服务端就在你的 Mac 上，只回应局域网或 Tailscale 里你的手机。

## 需要什么

- 一台装着较新 macOS 的 Mac，用的时候要开着。
- Python 3.9 以上：苹果命令行工具自带的就够（没装过就运行 `xcode-select --install`）。
- 这台 Mac 上装好 [Claude Code](https://claude.com/claude-code) **并已登录**（在终端运行一次 `claude` 登录）。
- 韩信 iPhone App：加入 TestFlight 测试 <https://testflight.apple.com/join/3cMe7sUc>。
- 可选：Mac 和手机都装 [Tailscale](https://tailscale.com)，出门在外也能连（没有的话手机要和 Mac 在同一个 Wi-Fi）。

## 安装

```bash
curl -fsSL https://jamesai.dev/hanxin/install.sh | bash
```

安装器会逐项检查（缺什么就用一句话告诉你），装到 `~/.hanxin`，启动两个后台服务，然后打开一个带二维码的页面。

## 配对手机

打开韩信 App，扫二维码。随时可以再显示一次：

```bash
~/.hanxin/bin/hanxin pair
```

二维码里是一个链接，形如 `hanxin://pair?u=http%3A%2F%2F100.x.y.z%3A8790&t=<令牌>`：
Mac 的地址（有 Tailscale 用 Tailscale 的，否则用局域网地址）加访问令牌。

## 常用命令

```bash
~/.hanxin/bin/hanxin status      # 在不在跑、地址是什么、有几个任务
~/.hanxin/bin/hanxin logs -f     # 看服务端日志（加 --worker 看后台任务的）
~/.hanxin/bin/hanxin restart     # 重启两个服务
~/.hanxin/bin/hanxin pair        # 再显示配对二维码
```

聊天里还可以发 `/new`（新对话）、`/tasks`、`/model sonnet`、`/plan <任务>` 再 `/go`，
以及 `#12 你的话`（回复 12 号后台任务）。`/help` 列出全部。

## 团队看板（可选）

团队用 [Orbit](https://orbitboard.app) 的话，韩信可以用你的身份往上面写。还没有 Orbit 账号？在 [orbitboard.app](https://orbitboard.app) 用邮箱收验证码就能注册，免费，进去就有一块自己的看板可以试。

1. 在 Orbit 打开 `orbitboard.app/settings/agents`，「做一把新钥匙」。
2. App 里：设置 → 团队看板 → 粘贴钥匙 → 连接。（或者在 Mac 上 `hanxin team connect <钥匙>`，再 `hanxin restart`。）
3. 长按任意一条消息 →「发到团队」。韩信找到对应的卡，以你的名义留言；要别人拍板的事写成交给那个人的待定。
4. 派活给队友：说一句「让阿青周五前把筛选做了」，韩信拟好卡片（标题、做完长什么样、截止、交给谁），App 里出现草稿和「建卡」按钮。你点了才写进看板、通知阿青；卡片做完韩信会告诉你。一段话拆出好几张卡，可以一键全建。

韩信需要时会读看板，但只在你开口时才写。你的对话留在你自己的 Mac 上，你没让发的一个字都不会到团队。`hanxin team disconnect` 删掉钥匙。


回答团队的事之前，韩信会先读项目说明（现在在哪、每个队友的近况、已定的事）。卡片链接在 App 里打开成完整的卡片页（说明、清单、留言、经过）。

## 每一条都能点开看全

在 App 里点任意一个 Claude Code 窗口，可以一页页往前翻整段对话：说了什么、它跑了哪些步骤（命令、读改了哪些文件）、哪里报错。

## 怎么运作

| 部分 | 做什么 |
|---|---|
| `server.py` | 给 App 的 HTTP 接口，端口 8790；每条聊天跑一轮 `claude -p --resume` 并实时推给手机 |
| `worker.py` | 跑后台任务（在任务的目录里跑 `claude -p`），最多同时 3 个 |
| `guard.py` | Claude Code 钩子，拦下高风险动作，等你批准 |
| `tasks.db` | 本地 SQLite 任务台账 |
| 推送中转 | 把通知转给苹果；只经手通知文字，不存任何东西 |

文件位置：代码 `~/.hanxin/app`，设置 `~/.hanxin/config.json`，对话和任务 `~/.hanxin/state`，
日志 `~/.hanxin/logs`。launchd 服务：`dev.jamesai.hanxin.server`、`dev.jamesai.hanxin.worker`。

`config.json` 里可以改的（改完 `hanxin restart`）：`workdir`（主对话在哪个目录跑，默认你的家目录）、
`model`、`quiet_hours`（默认 22:00–08:30 只推紧急的）、`max_parallel`、`language`（`en`、`zh-Hans` 或 `zh-Hant`，安装时按 macOS 首选语言设好；
服务端自己写的少量提示用哪种语言）、`openai_api_key`（可选：让 App 用 OpenAI 的声音朗读回答；不填就用手机自带的声音）。

## 安全

- **令牌**：安装时随机生成（`secrets.token_urlsafe(32)`），每个请求都要带。只存在
  `~/.hanxin/config.json`（只有你能读）和 App 里。拿到令牌的人就能指挥你 Mac 上的 Claude Code：
  别把二维码给别人看。要换令牌：删掉 `config.json` 里的 `token` 一行，重新运行安装命令，再配对一次。
- **网络**：来自公网地址的请求一律拒绝，只服务本机、私有局域网和 Tailscale（100.64.0.0/10）。
  不要做端口转发。局域网里是明文 HTTP，在不信任的网络上请用 Tailscale（加密）。
- **高风险动作拦截**：Claude Code 以跳过权限确认的方式运行，才能无人值守地干活。一个 PreToolUse
  钩子会拦下 `git push`、合并 PR、生产部署（Vercel、Cloudflare、Netlify、Firebase、Fly）、发布软件包、
  通过工具发邮件 / 消息、Stripe 写操作和 `rm -rf ~`。被拦的动作会在 App 里出现「批准」按钮；批准只放行
  原样那一条、一次、一小时内有效。语音输入和锁屏回复永远不能批准；钩子也不让 Claude Code 读韩信自己的令牌、任务台账和配对页，所以它没法自己批准自己被拦的动作。这是减速带不是沙盒：刻意改写的命令
  可能绕过规则。只把它接到你在电脑前也信得过的 Claude Code 上。
- **推送**：通知经过一个持有苹果推送密钥的中转服务。它收到通知文字和你的设备令牌，转给苹果，不保存。
- **用你自己的登录**：一切以你的身份、用你自己的 Claude Code 订阅或 API key 运行。服务端不附带任何密钥。

## 卸载

```bash
~/.hanxin/bin/hanxin uninstall
```

停掉两个服务、从 launchd 移除，并删除 `~/.hanxin`（要你输入 `yes` 确认）。App 设置里的服务器也删掉。

## 常见问题

- **手机连不上**：在同一个 Wi-Fi 吗（或两边都开了 Tailscale）？运行 `hanxin status`。macOS 问「是否允许
  python3 接受传入连接」时选允许。
- **macOS 问能否访问「文稿 / 桌面」**：是 Claude Code 替你读那里的文件；想让它在那些目录干活就允许。
- **一直等不到回答**：在终端运行 `claude` 看是否已登录；看 `hanxin logs`。

## 开发

```bash
python3 -m pytest -q          # 测试（只有开发时需要 pytest）
HANXIN_SRC=$PWD HANXIN_HOME=/tmp/hx-test bash install.sh --no-launchd --port 8799 --no-open
```

服务端只用 Python 标准库，必须一直能在 Python 3.9 上跑。

## 许可

MIT。二维码库（`hanxin/qrcode.js`）© Kazuhiko Arase，MIT。
