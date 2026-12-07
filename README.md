<p align="center"><img src="assets/logo.png" width="160" alt="小金同学"></p>

<h1 align="center">Claude 全局设置工具</h1>

<p align="center">打开一次、设置一次，之后对 Claude Code 的<b>所有项目、所有对话（包括正在进行的）</b>永久生效。</p>

## 下载使用

**Windows**：到 [Releases](https://github.com/Jinkra/claude-global-memory/releases) 下载 **`ClaudeGlobalSetup.exe`**，双击打开即可——单个文件、内置运行环境、**独立窗口**（不打开浏览器），不用装 Python。

**macOS / Linux / 虚拟机**：下载 `claude_global_setup.py`，运行 `python3 claude_global_setup.py`（只用 Python 标准库；装了 `pywebview` 就用独立窗口，否则用浏览器打开）。

第一次打开是三步向导：**选择规则 → 检查全局记忆 → 应用并验证**。点“应用”后会直接运行刚装好的钩子逐项检查，并用动画展示结果；之后再打开就是带左侧导航的控制面板。

## 能做什么

| 功能 | 说明 |
|---|---|
| 强制回复语言 | 默认简体中文，包括思考过程和工具说明。写进全局 `CLAUDE.md`（只占自己的一段，其他内容一字不动），并设置官方 `language` 选项 |
| 每轮提醒 | 每条消息附带一句规则提醒，长对话也不会“忘” |
| 禁止 Claude 署名 | 关闭官方 Co-Authored-By / PR 署名，并拦截带 Claude 署名的 `git commit/merge/tag`、`gh pr/release/issue` |
| 全局记忆 | 保存在 `~/.claude/global-memory/`，所有项目都生效：**新对话**开始时自动加载，**进行中的对话**在下一条消息时自动补发最新内容（每次改动只补发一次） |
| 自带默认提示词 | 始终简体中文、编码四原则、陌生功能先调研开源（第一次使用时导入，可随意修改删除） |
| Windows ↔ 虚拟机同步 | 放在两边都能访问的共享文件夹里，任一端改完，另一端下一条消息或新对话时自动合并 |
| 小小克通知中文 | 针对 Ubuntu Workspace 的桌面助手小小克：拦截非中文的 `uw-notify`（只对本机生效，不同步） |
| 自动更新 | 打开时检查 GitHub Releases，有新版本就在顶部提示；点“立即更新”会下载、校验 SHA-256、替换自身并重新打开 |

为什么需要它：Claude Code 自带的记忆按**工作目录**分开保存，在 A 目录里记下的偏好，到 B 目录就看不到；系统提示里的默认行为（英文思考、给提交加署名）也经常盖过你写的要求。

## 工作方式

- 钩子全部是纯 bash（Windows 上由 Claude Code 本来就需要的 Git Bash 运行），**不依赖 Python，也不依赖工具所在的文件夹**；平时每条消息不启动任何外部程序，只有另一端改过设置时才调用一次工具同步。
- 规则和提醒预先写成文件（`~/.claude/global-memory/.render/`），每个对话看过哪个版本记在 `.sessions/` 里，内容一变就在下一条消息补发。
- 所有改动只写进 `~/.claude`；修改 `settings.json`、`CLAUDE.md` 前自动备份（各保留最近 5 份）；可随时“撤销全部”（记忆文件保留）。
- 「生效内容 → 完整全局提示词」按新对话首轮预览本机原有的 `CLAUDE.md`、工具追加的规则、开场记忆和每轮提醒。工具的补充提示词与原有提示词冲突时，以原有提示词为准。项目规则、引用文件和实际会话上下文由 Claude Code 加载。
- 独立窗口使用 Windows 的 Edge WebView2。点标题栏「×」或页面的「完成并关闭」都会退出程序并停止本地服务。服务只监听 127.0.0.1，带随机令牌。没有 WebView2 时改用浏览器，点「完成并关闭」即可退出，直接关掉网页后则由服务在心跳超时后自动退出。

## Windows 与虚拟机同步（可选）

1. 把 `ClaudeGlobalSetup.exe` 和 `claude_global_setup.py` 放在**同一个**共享文件夹里（例如 VMware 共享文件夹：Windows 桌面 ↔ 虚拟机 `/mnt/hgfs/...`），旁边会自动生成 `同步数据/`。
2. 两端各打开一次并点“应用”。
3. 之后任一端改规则或记忆，另一端在下一条消息或新对话开始时自动合并：对方新增/修改的拿过来，本机新增/修改的保留并推回去，对方删除的在本机备份后删除（备份在 `~/.claude/global-memory-backup/`）。共享目录没挂载时同步静默跳过，本机设置照常生效。

总览左侧显示 Windows 本地环境，右侧显示 Ubuntu 工作空间。Windows exe 版优先通过 Ubuntu Workspace 已保存的 SSH 连接读取对端状态，并使用该工作区记录的主机指纹核对身份。Ubuntu 端无需打开本工具。SSH 状态读取只检查已有配置和记忆数量。连接不可用时仍可显示共享目录中已有的上报记录。点「刷新状态」可重新读取。

## 命令行

```
ClaudeGlobalSetup.exe [选项]        （或 python3 claude_global_setup.py [选项]）
  （无参数）        打开设置窗口
  --apply           按上次的选项直接应用
  --verify          检查真实安装是否生效
  --selftest        在临时目录里跑完整自测（不碰真实配置）
  --check-update    检查新版本      --update   下载并更新
  --uninstall       撤销本机设置（保留记忆文件）
  --status / --version
```

## 自测

`--selftest`（或 `python3 selftest.py`）在临时目录里检查全新安装、钩子实际运行与耗时、署名与小小克拦截、带 BOM 的已有配置、重复应用、撤销、双机同步（含删除与冲突）、新对话与进行中对话、工具文件夹不可用时的兜底、设置页面接口（含双端状态）和自动更新（本地模拟 GitHub，含 SHA-256 校验失败、运行中 exe 自我替换）。

## 自己打包

Windows 上运行 `python build.py`：在项目旁建独立虚拟环境 `.venv-build`，装入 PyInstaller、pywebview 和 Paramiko，输出 `dist/ClaudeGlobalSetup.exe` 和发布清单 `dist/latest.json`。

打包后可运行 `powershell -ExecutionPolicy Bypass -File .\_close_test.ps1`。测试使用临时用户目录和隐藏窗口，验证两种关闭方式都能结束程序及其 WebView2 子进程，并关闭本地端口。

## 说明

- Windows 版 Claude Code 通过 Git Bash 运行钩子，需要安装 Git for Windows（Claude Code 本身也需要）。
- 权限请求等 Claude Code 自带的英文提示是程序内置的，改不了。
- 思考语言靠规则约束，能大幅提高遵守率，但无法从程序层面 100% 强制。
- LOGO 形象为作者的个人 IP「小金同学」，橙色火花为致敬 Claude 风格的原创绘制，并非 Anthropic 官方标志；本工具与 Anthropic 无关。
