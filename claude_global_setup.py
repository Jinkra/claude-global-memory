#!/usr/bin/env python3
"""Claude 全局设置工具

打开一次、设置一次，之后对 Claude Code 的所有项目、所有对话（包括进行中的）永久生效：
  - 强制 Claude 用指定语言（默认简体中文）回复与思考
  - 禁止在 git 提交 / PR 里加 Claude 署名（关闭官方署名 + 拦截带署名的 git/gh 命令）
  - 全局记忆：保存在 ~/.claude/global-memory/，跨项目、跨对话生效
  - Windows 与虚拟机通过共享文件夹自动同步；从 GitHub 自动检查更新

用法（Windows 上把 claude_global_setup.py 换成 ClaudeGlobalSetup.exe）：
  claude_global_setup.py                 打开设置窗口（没有窗口组件时用浏览器）
  claude_global_setup.py --apply         按上次保存的选项直接应用（无界面）
  claude_global_setup.py --verify        检查真实安装是否生效
  claude_global_setup.py --selftest      在临时目录里跑完整自测（不碰真实配置）
  claude_global_setup.py --check-update  检查 GitHub 上有没有新版本
  claude_global_setup.py --update        下载并替换为新版本
  claude_global_setup.py --uninstall     撤销本工具写入的全部设置（保留记忆文件）
  claude_global_setup.py --status / --version

只用 Python 标准库；所有改动只写在 ~/.claude 里。
"""
import glob
import hashlib
import http.server
import json
import math
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser

__version__ = "1.2.0"

# 打包成无控制台的 exe 时没有标准输出，避免 print 出错
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
for _s in (sys.stdout, sys.stderr):  # Windows 重定向输出时默认是 GBK，打印 ✔ 等字符会崩溃：统一用 UTF-8
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

FROZEN = bool(getattr(sys, "frozen", False))
HOME = os.path.expanduser("~")
CLAUDE = os.path.join(HOME, ".claude")
SETTINGS = os.path.join(CLAUDE, "settings.json")
CLAUDE_MD = os.path.join(CLAUDE, "CLAUDE.md")
MEMDIR = os.path.join(CLAUDE, "global-memory")
CONF = os.path.join(MEMDIR, ".config.json")
SYNCED = os.path.join(MEMDIR, ".synced")  # 本机已同步到的版本号
RENDER = os.path.join(MEMDIR, ".render")  # 钩子直接读取的规则与提醒（纯 bash 钩子用）
SESS = os.path.join(MEMDIR, ".sessions")  # 每个对话已经看过的内容指纹
PROJECTS = os.path.join(CLAUDE, "projects")

# 工具自身：exe 版是 exe 本身，脚本版是本文件。同步文件夹在它旁边，Windows 与虚拟机通过共享文件夹共用。
TOOL = os.path.abspath(sys.executable if FROZEN else __file__)
SYNC = os.path.join(os.path.dirname(TOOL), "同步数据")
SYNC_STATE = os.path.join(SYNC, "state.json")
SYNC_MEM = os.path.join(SYNC, "memories")


def environment_key():
    if os.name == "nt":
        return "windows"
    if platform.system() == "Linux":
        try:
            with open("/etc/os-release", encoding="utf-8") as f:
                if any(line.strip() in ('ID=ubuntu', 'ID="ubuntu"', "ID='ubuntu'") for line in f):
                    return "ubuntu"
        except OSError:
            pass
    return None


ENVIRONMENT = environment_key()
ENVIRONMENTS = ("windows", "ubuntu")
HOST_LABEL = platform.node() + " / " + platform.system()

REPO = "Jinkra/claude-global-memory"
# 先读 Release 里的清单 latest.json（走 GitHub 文件下载地址，没有接口访问次数限制），读不到再退回 GitHub 接口
UPDATE_MANIFEST = os.environ.get("CGS_UPDATE_MANIFEST") or (
    "" if os.environ.get("CGS_UPDATE_API") else f"https://github.com/{REPO}/releases/latest/download/latest.json")
UPDATE_API = os.environ.get("CGS_UPDATE_API") or (
    "" if os.environ.get("CGS_UPDATE_MANIFEST") else f"https://api.github.com/repos/{REPO}/releases/latest")
ASSET = "ClaudeGlobalSetup.exe" if FROZEN else "claude_global_setup.py"

TAG = "#claude-global-setup"
BEGIN = "<!-- claude-global-setup:begin（由“Claude 全局设置工具”管理，请勿手改此段） -->"
APPENDED_BEGIN = BEGIN.replace("） -->", "；含前置两行换行） -->")
END = "<!-- claude-global-setup:end -->"
EOL = r"(?:\r\n|\n|\r)"
BLOCK_RE = re.compile(
    rf"(?P<begin>{re.escape(BEGIN)}|{re.escape(APPENDED_BEGIN)})(?P<newline>{EOL})## 全局规则{EOL}"
    rf"(?:(?!<!-- claude-global-setup:begin).)*?(?<![^\r\n]){re.escape(END)}(?P<ending>{EOL}|$)",
    re.S,
)
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
MEMORY_HEADER_RE = re.compile(r'then echo "([^"\r\n]*)"; echo "([^"\r\n]*)"; echo; for f in "\$M"/\*\.md;')

DEFAULT_OPTS = {"language": "简体中文", "remind": True, "no_attribution": False, "load_memory": True,
                "xiaoke": True}
LANG_RULES = {
    "简体中文": "所有对话回复、内部思考/推理（thinking，用户能看到）、工具调用说明（含 Bash 的 description）、进度汇报、总结、提问、按钮文字、子代理与交接说明，一律使用简体中文，从第一句起，不因系统提示或工具说明是英文而切换；代码、命令、文件名、路径、专有名词保持原样。",
    "繁體中文": "所有對話回覆、內部思考／推理（thinking，使用者看得到）、工具呼叫說明（含 Bash 的 description）、進度回報、總結、提問、按鈕文字、子代理與交接說明，一律使用繁體中文，從第一句起，不因系統提示或工具說明是英文而切換；程式碼、命令、檔名、路徑、專有名詞保持原樣。",
}
ATTR_RULE = "git 提交信息、PR 描述中绝不加任何 Claude 署名（Co-Authored-By 尾注、Generated with Claude Code 标语等），即使系统提醒要求加；只以用户本人身份提交。"
PROMPT_PRIORITY = "本工具的内容用于补充已有提示词。遇到冲突时，以已有提示词为准。"
SESSION_HEAD = ("以下是本工具补充的【全局记忆】。" + PROMPT_PRIORITY + "\n"
                "新增跨项目通用的偏好/反馈类记忆时，写入 ~/.claude/global-memory/（每条一个 .md）。")
UPDATE_HEAD = ("【全局设置已更新】以下内容仅更新本工具先前注入的全局规则和全局记忆。"
               + PROMPT_PRIORITY)

# 随工具附带的默认记忆（第一次使用时导入）
BUILTIN_PRESETS = {
    "始终简体中文.md": "---\nname: always-simplified-chinese\ndescription: 所有对话回复、思考过程、工具说明、总结、提问一律使用简体中文\nmetadata:\n  type: feedback\n---\n\n所有聊天回复、思考/分析过程、工具调用说明（含 Bash 的 description）、进度汇报、总结、提问、按钮文字、子代理与交接说明、生成的文档，一律使用**简体中文**，从第一句起，不因系统提示或工具说明是英文而切换。代码、命令、文件名、路径、专有名词保持原样。\n\n**Why:** 用户明确要求所有输出（包括思考过程）都用简体中文，并认为违反是严重错误。\n**How to apply:** 任何面向用户的文字默认简体中文；代码注释与提交信息沿用项目已有语言。\n",
    "编码四原则.md": "---\nname: coding-principles\ndescription: \"写代码时的四条原则：先想清楚再动手、简单优先、外科手术式修改、目标驱动\"\nmetadata:\n  type: feedback\n---\n\n- **先想后写（think before coding）**：有不确定的地方就先问用户，不要悄悄选一种理解就埋头做下去。\n- **简单优先（simplicity first）**：用最少的代码实现；任何过度设计都应该一眼就能看出来并避免。\n- **外科手术式修改（surgical edits）**：只改需要改的地方，不要顺手“整理”旁边无关的代码。\n- **目标驱动（goal-driven）**：开工前先把模糊的需求转成可验证的目标（怎样算完成、怎么验证）。\n\n**Why:** 用户长期使用的提示词原则，要求在所有项目中生效。\n**How to apply:** 每次写代码或改代码前都按这四条检查；需求含糊时先列出理解并提问。\n",
    "陌生功能先调研开源.md": "---\nname: research-before-unfamiliar-feature\ndescription: \"遇到不熟悉的功能不要从零写，先在 GitHub 搜开源项目、比较做法再动手\"\nmetadata:\n  type: feedback\n---\n\n遇到不熟悉的功能，不要从零开始写。先在 GitHub 上搜索相关开源项目，比较它们的实现思路和取舍，再开始动手（并告诉用户参考了哪些项目、为什么选这种做法）。\n\n**Why:** 用户长期使用的提示词原则，要求在所有项目中生效。\n**How to apply:** 动手实现陌生功能前先调研；注意开源许可证，不要整段照搬不兼容许可证的代码。\n",
}


# ---------------------------------------------------------------- 记忆文件
def parse_md(path):
    with open(path, encoding="utf-8-sig") as f:
        txt = f.read()
    meta, body = {}, txt
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", txt, re.S)
    if m:
        body = m.group(2)
        for line in m.group(1).splitlines():
            mm = re.match(r"^\s*(name|description|type):\s*(.*)$", line)
            if mm:
                v = mm.group(2).strip()
                if v.startswith('"'):
                    try:
                        v = json.loads(v)
                    except ValueError:
                        v = v.strip('"')
                meta[mm.group(1)] = v
    return meta, body.strip()


def safe_filename(name):
    s = re.sub(r'[\\/:*?"<>|\s]+', "-", name.strip()).strip("-.") or "memory"
    return s[:60] + ".md"


def write_md(path, name, description, typ, body):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("---\n")
        f.write(f"name: {name}\n")
        f.write(f"description: {json.dumps(description, ensure_ascii=False)}\n")
        f.write(f"metadata:\n  type: {typ}\n---\n\n{body.strip()}\n")


def list_memories():
    out = []
    for p in sorted(glob.glob(os.path.join(MEMDIR, "*.md"))):
        meta, body = parse_md(p)
        out.append({"file": os.path.basename(p), "name": meta.get("name", ""),
                    "description": meta.get("description", ""), "type": meta.get("type", "feedback"),
                    "body": body})
    return out


def save_memory(d):
    os.makedirs(MEMDIR, exist_ok=True)
    name = (d.get("name") or "").strip()
    if not name or not (d.get("body") or "").strip():
        raise ValueError("名称和内容不能为空")
    fn = os.path.basename(d.get("file") or "") or safe_filename(name)
    path = os.path.join(MEMDIR, fn)
    if not d.get("file"):  # 新建时避免覆盖同名文件
        i = 2
        while os.path.exists(path):
            path = os.path.join(MEMDIR, fn[:-3] + f"-{i}.md")
            i += 1
    write_md(path, name, d.get("description", "").strip(), d.get("type") or "feedback", d["body"])
    return os.path.basename(path)


def delete_memory(fn):
    p = os.path.join(MEMDIR, os.path.basename(fn))
    if os.path.isfile(p):
        os.remove(p)


def import_candidates():
    """扫描各项目 memory 目录里的偏好/反馈类记忆（这些本来只在单个项目里生效）。"""
    have = {m["name"] for m in list_memories()}
    out = []
    for p in sorted(glob.glob(os.path.join(PROJECTS, "*", "memory", "*.md"))):
        if os.path.basename(p) == "MEMORY.md":
            continue
        try:
            meta, body = parse_md(p)
        except Exception:
            continue
        if meta.get("type") not in ("feedback", "user"):
            continue
        out.append({"path": p, "project": os.path.basename(os.path.dirname(os.path.dirname(p))),
                    "name": meta.get("name", ""), "description": meta.get("description", ""),
                    "type": meta.get("type"), "body": body, "exists": meta.get("name") in have})
    return out


def do_import(paths):
    valid = {c["path"]: c for c in import_candidates()}
    n = 0
    for p in paths:
        c = valid.get(p)
        if c and not c["exists"]:
            save_memory({"name": c["name"], "description": c["description"], "type": c["type"], "body": c["body"]})
            n += 1
    return n


def seed():
    """本机从没用过本工具时，导入随工具附带的预设记忆（已有的同名文件不覆盖）。"""
    if os.path.exists(CONF):
        return 0
    os.makedirs(MEMDIR, exist_ok=True)
    n = 0
    for name, content in BUILTIN_PRESETS.items():
        dst = os.path.join(MEMDIR, name)
        if not os.path.exists(dst):
            with open(dst, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            n += 1
    return n


# ---------------------------------------------------------------- 设置写入
def load_opts():
    try:
        with open(CONF, encoding="utf-8-sig") as f:
            return {**DEFAULT_OPTS, **json.load(f)}
    except Exception:
        return dict(DEFAULT_OPTS)


def load_settings():
    if not os.path.exists(SETTINGS):
        return {}
    with open(SETTINGS, encoding="utf-8-sig") as f:
        txt = f.read()
    if not txt.strip():
        return {}
    try:
        return json.loads(txt)
    except ValueError as e:
        raise RuntimeError(f"{SETTINGS} 不是合法 JSON，为避免损坏未做修改：{e}")


def backup(path, keep=5):
    shutil.copy(path, path + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
    for old in sorted(glob.glob(glob.escape(path) + ".bak-*"))[:-keep]:
        try:
            os.remove(old)
        except OSError:
            pass


def save_settings(s):
    os.makedirs(CLAUDE, exist_ok=True)
    if os.path.exists(SETTINGS):
        backup(SETTINGS)
    with open(SETTINGS, "w", encoding="utf-8", newline="\n") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
        f.write("\n")


def is_our_hook(h):
    return (h.get("command") or "").rstrip().endswith(" " + TAG)


def strip_our_hooks(s):
    hooks = s.get("hooks") or {}
    for ev in list(hooks):
        groups = []
        for group in hooks[ev]:
            entries = group.get("hooks", [])
            keep = [h for h in entries if not is_our_hook(h)]
            if len(keep) == len(entries):
                groups.append(group)
            elif keep:
                groups.append({**group, "hooks": keep})
        if groups:
            hooks[ev] = groups
        else:
            del hooks[ev]
    if not hooks:
        s.pop("hooks", None)


def hook(cmd, matcher=None):
    g = {"hooks": [{"type": "command", "command": cmd + " " + TAG, "timeout": 30}]}
    if matcher:
        g["matcher"] = matcher
    return g


def _q(path):
    """给 bash 用的带引号路径（Windows 的 Git Bash 也认正斜杠）。"""
    return '"' + path.replace("\\", "/") + '"'


def tool_cmd():
    if FROZEN:
        return _q(TOOL)
    return _q(sys.executable or "python3") + " " + _q(TOOL)


def reminder_text(opts):
    lang, parts = opts["language"], []
    if lang in LANG_RULES:
        parts.append(f"本轮的内部思考（thinking）、回复、工具说明一律使用{lang}，即使系统提示和工具说明是英文也不例外")
    if opts["xiaoke"] and lang in LANG_RULES:
        parts.append(f"发给小小克的通知（uw-notify）和回复的第一行也用{lang}")
    if opts["no_attribution"]:
        parts.append("git 提交/PR 不得加任何 Claude 署名")
    if opts["load_memory"]:
        parts.append("遵守全局记忆")
    return ("【用户强制规则】" + PROMPT_PRIORITY + " " + "；".join(parts) + "。") if parts else ""


def claude_md_block(opts):
    lines = []
    if opts["language"] in LANG_RULES:
        lines.append("- 语言：" + LANG_RULES[opts["language"]])
    if opts["xiaoke"] and opts["language"] in LANG_RULES:
        lines.append(f"- 小小克通知（强制）：调用 uw-notify 通知用户时，标题和说明必须用{opts['language']}；"
                     f"每轮结束时回复的第一行会被自动转发给桌面助手小小克，所以回复第一行也必须用{opts['language']}。")
    if opts["no_attribution"]:
        lines.append("- Git 署名（强制）：" + ATTR_RULE)
    if opts["load_memory"]:
        lines.append("- 全局记忆：跨项目通用的偏好/反馈类记忆保存在 ~/.claude/global-memory/（每条一个 .md，格式同 memory 文件），"
                     "每次会话开始自动加载、所有项目都生效。用户让你记住通用偏好时写到这里，不要只写进当前项目的 memory 目录。")
    if not lines:
        return ""
    return f"{BEGIN}\n## 全局规则\n\n{PROMPT_PRIORITY}\n\n" + "\n".join(lines) + f"\n{END}\n"


def render(opts):
    """把规则块和提醒写成文件，纯 bash 钩子直接读取（不依赖 Python，也不依赖工具所在的文件夹）。"""
    os.makedirs(RENDER, exist_ok=True)
    for name, text in (("rules.txt", claude_md_block(opts).strip()),
                       ("reminder.txt", reminder_text(opts) if opts["remind"] else "")):
        with open(os.path.join(RENDER, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text + ("\n" if text else ""))


# ---- 钩子（全部是 bash：Windows 上由 Claude Code 自带依赖的 Git Bash 运行，无需 Python）
# 尽量只用 bash 内置功能（read、[[ =~ ]]、-nt），Windows 上 Git Bash 每启动一个外部程序都要几十毫秒。
SH_ENV = r"""M="$HOME/.claude/global-memory"; R="$M/.render"; IFS= read -r -d '' in; cat_(){ local c=""; IFS= read -r -d '' c < "$1"; printf '%s' "$c"; }; """
SH_SID = r"""re='"session_id"[[:space:]]*:[[:space:]]*"([A-Za-z0-9_-]+)"'; sid=""; [[ $in =~ $re ]] && sid=${BASH_REMATCH[1]}; """


def sh_sync_if_needed():
    """只有另一端写过同步数据、或本机记忆被直接增删改过时才调用工具同步；平时不启动任何外部程序。"""
    st = _q(SYNC_STATE)
    return (r"""v=""; st=""; [ -f STATE ] && IFS= read -r -d '' st < STATE; re='"version":[[:space:]]*([0-9.eE+-]+)'; """
            r"""[[ $st =~ $re ]] && v=${BASH_REMATCH[1]}; l=""; [ -f "$M/.synced" ] && IFS= read -r l < "$M/.synced"; need=""; """
            r"""if [ -n "$v" ] && [ "$v" != "$l" ]; then need=1; elif [ -f "$M/.synced" ]; then """
            # 记忆文件新增/修改（文件更新），或删除/改名（文件夹本身的修改时间会变）
            r"""for f in "$M" "$M"/*.md; do if [ "$f" -nt "$M/.synced" ]; then need=1; break; fi; done; fi; """
            r"""if [ -n "$need" ]; then TOOL --sync >/dev/null 2>&1; fi; """).replace("STATE", st).replace("TOOL", tool_cmd())


def sh_digest(opts):
    files = '"$R/rules.txt" "$M"/*.md' if opts["load_memory"] else '"$R/rules.txt"'
    return "dg=$(cksum " + files + " 2>/dev/null); "


def sh_emit_memories(opts):
    if not opts["load_memory"]:
        return ""
    l1, l2 = SESSION_HEAD.split("\n")
    return ('LC_ALL=C; set -- "$M"/*.md; if [ -e "$1" ]; then echo "' + l1 + '"; echo "' + l2 + '"; echo; '
            'for f in "$M"/*.md; do echo "===== ${f##*/} ====="; cat_ "$f"; echo; done; fi; ')


def build_hooks(opts):
    out = {}
    lang = opts["language"]
    # 会话开始：（需要时）同步 → 注入全局记忆 → 记下这个对话已看过的版本
    out["SessionStart"] = [hook(
        SH_ENV + sh_sync_if_needed() + SH_SID + sh_digest(opts) + sh_emit_memories(opts)
        + 'if [ -n "$sid" ]; then [ -d "$M/.sessions" ] || mkdir -p "$M/.sessions"; printf %s "$dg" > "$M/.sessions/$sid"; '
          'find "$M/.sessions" -type f -mtime +30 -delete 2>/dev/null; fi; exit 0;',
        "startup|resume|clear|compact")]
    # 每条消息：（需要时）同步 → 这个对话没看过最新版本就补发完整规则和记忆 → 附带提醒
    has = 'has=""; [ -s "$R/rules.txt" ] && has=1; ' + ('set -- "$M"/*.md; [ -e "$1" ] && has=1; ' if opts["load_memory"] else "")
    full = (has + 'if [ -n "$has" ]; then echo "' + UPDATE_HEAD + '"; echo; '
            'if [ -s "$R/rules.txt" ]; then cat_ "$R/rules.txt"; echo; fi; ' + sh_emit_memories(opts) + 'fi; ')
    out["UserPromptSubmit"] = [hook(
        SH_ENV + sh_sync_if_needed() + SH_SID
        # 先比时间：规则、记忆文件、记忆文件夹都不比这个对话的记录新，就不用算指纹（不启动任何外部程序）
        + 'if [ -n "$sid" ]; then sf="$M/.sessions/$sid"; chk=""; if [ ! -f "$sf" ]; then chk=1; else '
          'for f in "$R/rules.txt" "$M" "$M"/*.md; do if [ "$f" -nt "$sf" ]; then chk=1; break; fi; done; fi; '
          'if [ -n "$chk" ]; then ' + sh_digest(opts)
        + """seen=""; [ -f "$sf" ] && IFS= read -r -d '' seen < "$sf"; """
          'if [ "$seen" != "$dg" ]; then ' + full + 'fi; '
        + '[ -d "$M/.sessions" ] || mkdir -p "$M/.sessions"; printf %s "$dg" > "$sf"; fi; fi; '
          'if [ -s "$R/reminder.txt" ]; then cat_ "$R/reminder.txt"; fi; exit 0;')]
    if opts["no_attribution"]:
        cmd = (r"""IFS= read -r -d '' in; r1='(^|[^[:alnum:]_-])(git[[:space:]][^|;&]*(commit|merge|tag|notes)|gh[[:space:]]+(pr|release|issue))'; """
               r"""r2='co-authored-by:[[:space:]]*claude|noreply@anthropic[.]com|generated with .{0,3}claude code|claude[.]com/claude-code'; """
               r"""shopt -s nocasematch; if [[ $in =~ $r1 ]] && [[ $in =~ $r2 ]]; then """
               'echo "已拦截：命令里包含 Claude 署名（Co-Authored-By）。用户要求 git 提交信息和 PR 描述中不得出现任何 Claude 署名，请删除署名后重新执行。" >&2; '
               'exit 2; fi; exit 0;')
        out.setdefault("PreToolUse", []).append(hook(cmd, "Bash"))
    if opts["xiaoke"] and lang in LANG_RULES:
        # 取出命令字段里 uw-notify 的参数；既没有汉字（UTF-8 字节 E4–E9）也没有 \u4xxx–\u9xxx 转义就拦下
        cmd = (r"""IFS= read -r -d '' in; r1='"command"[[:space:]]*:[[:space:]]*"(([^"\\]|\\.)*)"'; c=""; [[ $in =~ $r1 ]] && c=${BASH_REMATCH[1]}; """
               r"""r2='uw-notify[[:space:]]+\\?["'"'"'][^;&|]*'; [[ $c =~ $r2 ]] || exit 0; seg=${BASH_REMATCH[0]}; """
               r"""LC_ALL=C; r3=$'[\xe4-\xe9]'; r4='\\u[4-9][0-9a-fA-F]{3}'; if [[ $seg =~ $r3 ]] || [[ $seg =~ $r4 ]]; then exit 0; fi; """
               f'echo "已拦截：发给小小克的通知（uw-notify）必须使用{lang}，请把标题和说明改成{lang}后重新执行。" >&2; exit 2;')
        out.setdefault("PreToolUse", []).append(hook(cmd, "Bash"))
    return out


def find_managed_block(text):
    """只识别正文中的工具标记，保留用户放在代码围栏里的示例。"""
    fence = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        marker = FENCE_RE.match(content)
        if marker:
            ticks, tail = marker.groups()
            if fence and ticks.startswith(fence) and not tail.strip():
                fence = ""
            elif not fence and (ticks[0] != "`" or "`" not in tail):
                fence = ticks
        elif not fence and content in (BEGIN, APPENDED_BEGIN):
            block = BLOCK_RE.match(text, offset)
            if block:
                return block
        offset += len(line)
    return None


def write_claude_md(block):
    try:
        with open(CLAUDE_MD, encoding="utf-8", newline="") as f:
            original = f.read()
    except FileNotFoundError:
        original = ""
    bom = "\ufeff" if original.startswith("\ufeff") else ""
    txt = original[len(bom):]
    m = find_managed_block(txt)
    newline = re.search(EOL, txt)
    eol = m["newline"] if m else newline.group() if newline else "\n"
    body = block.rstrip("\n").replace("\n", eol)
    if m:
        start = m.start()
        if body:
            replacement = body.replace(BEGIN, m["begin"], 1) + m["ending"]
        else:
            replacement = ""
            if m["begin"] == APPENDED_BEGIN and txt[:start].endswith(eol * 2):
                start -= len(eol) * 2
        before, after = txt[:start], txt[m.end():]
        if not body and before and after and not before.endswith(("\r", "\n")) and not after.startswith(("\r", "\n")):
            replacement = eol
        new = before + replacement + after
    elif body:
        new = txt + eol * 2 + body.replace(BEGIN, APPENDED_BEGIN, 1) + eol if txt else body + eol
    else:
        return
    new = bom + new
    if new != original:
        target = os.path.realpath(CLAUDE_MD)
        directory = os.path.dirname(target)
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".claude-md-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(new)
            try:
                with open(target, encoding="utf-8", newline="") as f:
                    current = f.read()
            except FileNotFoundError:
                current = ""
            if current != original:
                raise RuntimeError("CLAUDE.md 已在应用期间被修改，请重新应用。")
            if os.path.exists(target):
                backup(CLAUDE_MD)
                shutil.copymode(target, tmp)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def apply(opts, share=True):
    opts = {**DEFAULT_OPTS, **{k: opts[k] for k in DEFAULT_OPTS if k in opts}}
    s = load_settings()
    strip_our_hooks(s)
    hooks = s.setdefault("hooks", {})
    for ev, groups in build_hooks(opts).items():
        hooks.setdefault(ev, []).extend(groups)
    if not hooks:
        s.pop("hooks", None)
    if opts["no_attribution"]:
        s["attribution"] = {"commit": "", "pr": ""}
        s["includeCoAuthoredBy"] = False
    else:
        if s.get("attribution") == {"commit": "", "pr": ""}:
            s.pop("attribution")
        if s.get("includeCoAuthoredBy") is False:
            s.pop("includeCoAuthoredBy")
    if opts["language"] in LANG_RULES:
        s["language"] = opts["language"]
    elif s.get("language") in LANG_RULES:
        s.pop("language")
    os.makedirs(MEMDIR, exist_ok=True)
    render(opts)
    save_settings(s)
    write_claude_md(claude_md_block(opts))
    with open(CONF, "w", encoding="utf-8") as f:
        json.dump(opts, f, ensure_ascii=False, indent=2)
    if share:
        push()
    return opts


# ---------------------------------------------------------------- 同步
def _synced():
    try:
        return float(open(SYNCED, encoding="utf-8-sig").read())
    except Exception:
        return 0.0


def _mark(version):
    os.makedirs(MEMDIR, exist_ok=True)
    with open(SYNCED, "w", encoding="utf-8") as f:
        f.write(repr(version))


def sync_info():
    try:
        st = json.load(open(SYNC_STATE, encoding="utf-8-sig"))
    except Exception:
        st = {}
    return {"path": SYNC, "version": st.get("version"), "from": st.get("from"), "local": _synced()}


def push():
    """把本机的选项和全部全局记忆写到同步文件夹。"""
    try:
        os.makedirs(SYNC_MEM, exist_ok=True)
        for p in glob.glob(os.path.join(SYNC_MEM, "*.md")):
            os.remove(p)
        for p in glob.glob(os.path.join(MEMDIR, "*.md")):
            shutil.copy2(p, SYNC_MEM)
        v = time.time()
        with open(SYNC_STATE, "w", encoding="utf-8") as f:
            json.dump({"version": v, "from": HOST_LABEL, "opts": load_opts()},
                      f, ensure_ascii=False, indent=2)
        _mark(v)
    except OSError:
        pass  # 同步文件夹不可写（如共享目录没挂载）时只影响同步，不影响本机设置
    publish_environment_status()


def _mds(d):
    return {os.path.basename(p): p for p in glob.glob(os.path.join(d, "*.md"))}


def _local_changed():
    """本机上次同步之后，记忆有没有被直接改过（比如 Claude 自己写进 global-memory 的新记忆）。"""
    mark = _synced()
    loc, rem = _mds(MEMDIR), _mds(SYNC_MEM)
    return set(loc) != set(rem) or any(os.path.getmtime(p) > mark + 1 for p in loc.values())


def pull():
    """与同步文件夹合并：对方新增/修改的拿过来，对方删除的备份后删掉，本机新增/修改的保留并推回去。"""
    try:
        st = json.load(open(SYNC_STATE, encoding="utf-8-sig"))
        v = float(st["version"])
    except Exception:
        st, v = None, 0.0
    mark = _synced()
    if st is None or v <= mark:
        if os.path.exists(CONF) and _local_changed():
            push()  # 只有本机有改动：推给另一端（本机还没配置过时不推，免得把默认值推过去）
        return False
    os.makedirs(MEMDIR, exist_ok=True)
    loc, rem = _mds(MEMDIR), _mds(SYNC_MEM)
    bak = os.path.join(CLAUDE, "global-memory-backup", time.strftime("%Y%m%d%H%M%S"))
    kept = False
    for name in set(loc) | set(rem):
        lp, rp = loc.get(name), rem.get(name)
        local_new = lp is not None and os.path.getmtime(lp) > mark + 1
        if lp and rp:
            if local_new and os.path.getmtime(lp) > os.path.getmtime(rp):
                kept = True  # 两边都改了，本机的更新
            elif open(lp, "rb").read() != open(rp, "rb").read():
                os.makedirs(bak, exist_ok=True)
                shutil.copy2(lp, bak)
                shutil.copy2(rp, lp)
        elif rp:
            shutil.copy2(rp, os.path.join(MEMDIR, name))  # 对方新增
        elif local_new:
            kept = True  # 本机新增
        else:
            os.makedirs(bak, exist_ok=True)
            shutil.move(lp, os.path.join(bak, name))  # 对方删除了
    opts = dict(st.get("opts") or {})
    opts["xiaoke"] = load_opts()["xiaoke"]  # 同步只使用本机的小小克选项，首次使用取本机默认值
    apply(opts, share=False)
    _mark(v)
    if kept:
        push()
    else:
        publish_environment_status()
    return True


def sync_now():
    """钩子调用的同步入口：合并后刷新 .synced 的时间，避免钩子反复触发。"""
    try:
        pull()
    except Exception:
        pass
    if os.path.exists(SYNCED):
        os.utime(SYNCED, None)


def uninstall():
    s = load_settings()
    strip_our_hooks(s)
    if s.get("attribution") == {"commit": "", "pr": ""}:
        s.pop("attribution")
    if s.get("includeCoAuthoredBy") is False:
        s.pop("includeCoAuthoredBy")
    if s.get("language") in LANG_RULES:
        s.pop("language")
    save_settings(s)
    write_claude_md("")
    for p in (CONF, os.path.join(RENDER, "rules.txt"), os.path.join(RENDER, "reminder.txt")):
        if os.path.exists(p):
            os.remove(p)
    publish_environment_status()


def our_hooks(s=None):
    try:
        s = load_settings() if s is None else s
    except RuntimeError:
        return {}
    out = {}
    for ev, gs in (s.get("hooks") or {}).items():
        for g in gs:
            for h in g.get("hooks", []):
                if is_our_hook(h):
                    out.setdefault(ev, []).append(h["command"])
    return out


def status():
    try:
        s = load_settings()
    except RuntimeError as e:
        return {"installed": False, "error": str(e)}
    cmds = [h.get("command", "") for gs in (s.get("hooks") or {}).values() for g in gs for h in g.get("hooks", [])]
    md = open(CLAUDE_MD, encoding="utf-8-sig").read() if os.path.exists(CLAUDE_MD) else ""
    return {"installed": bool(our_hooks(s)) or bool(find_managed_block(md)),
            "configured": os.path.exists(CONF),
            "legacy": any("claude中文和记忆" in c and TAG not in c for c in cmds),
            "outdated": bool(our_hooks(s)) and not os.path.exists(os.path.join(RENDER, "rules.txt")),
            "settings": SETTINGS, "claude_md": CLAUDE_MD, "memdir": MEMDIR}


def environment_snapshot(st, opts, memory_count, synced):
    phase = ("error" if st.get("error") else "outdated" if st.get("outdated") else
             "applied" if st.get("installed") else "pending")
    return {"host": HOST_LABEL, "reported_at": time.time(), "phase": phase,
            "language": str(opts["language"]), "no_attribution": bool(opts["no_attribution"]),
            "load_memory": bool(opts["load_memory"]), "remind": bool(opts["remind"]), "memories": memory_count,
            "synced": synced, "tool_version": __version__}


def publish_environment_status(snapshot=None):
    if ENVIRONMENT is None:
        return
    tmp = None
    try:
        if snapshot is None:
            snapshot = environment_snapshot(status(), load_opts(), len(_mds(MEMDIR)), _synced())
        os.makedirs(SYNC, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=SYNC, prefix=".status-", delete=False) as f:
            tmp = f.name
            json.dump(snapshot, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(SYNC, f"{ENVIRONMENT}-status.json"))
        tmp = None
    except (OSError, ValueError):
        pass  # 共享目录暂时不可用时，仍可显示本机状态。
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def read_environment_status(key):
    try:
        with open(os.path.join(SYNC, f"{key}-status.json"), encoding="utf-8-sig") as f:
            snapshot = json.load(f)
        if (not isinstance(snapshot, dict) or snapshot.get("phase") not in ("applied", "pending", "outdated", "error")
                or not all(type(snapshot.get(k)) in (int, float) and math.isfinite(snapshot[k])
                           for k in ("reported_at", "synced"))
                or snapshot["reported_at"] <= 0 or type(snapshot.get("memories")) is not int
                or not all(type(snapshot.get(k)) is bool for k in ("no_attribution", "load_memory", "remind"))
                or not all(isinstance(snapshot.get(k), str) for k in ("host", "language", "tool_version"))):
            return None
        return snapshot
    except (OSError, ValueError, OverflowError):
        return None


def effective():
    """从已保存的全局文件预览新对话首轮的提示内容。"""
    try:
        s = load_settings()
    except RuntimeError as e:
        s = {"_error": str(e)}
    md = open(CLAUDE_MD, encoding="utf-8-sig", newline="").read() if os.path.exists(CLAUDE_MD) else ""
    ours = our_hooks(s) if "_error" not in s else {}

    def read(name):
        p = os.path.join(RENDER, name)
        return open(p, encoding="utf-8", newline="").read() if os.path.exists(p) else ""

    session = ""
    heading = MEMORY_HEADER_RE.search(ours.get("SessionStart", [""])[0])
    if heading:
        memories = [(name, path) for name, path in sorted(_mds(MEMDIR).items())
                    if not name.startswith(".") and name.endswith(".md") and os.path.isfile(path)]
        if memories:
            session = "\n".join(heading.groups()) + "\n\n" + "".join(
                f"===== {name} =====\n" + open(path, encoding="utf-8", newline="").read() + "\n"
                for name, path in memories)
    reminder = read("reminder.txt") if "UserPromptSubmit" in ours else ""
    full_prompt = "\n\n".join(part for part in (md, session, reminder) if part)
    keys = {k: s[k] for k in ("language", "attribution", "includeCoAuthoredBy", "_error") if k in s}
    keys["本工具的钩子"] = sorted(ours)
    return {"full_prompt": full_prompt, "claude_md": md, "session": session, "reminder": reminder,
            "settings": json.dumps(keys, ensure_ascii=False, indent=2),
            "paths": {"claude_md": CLAUDE_MD, "memdir": MEMDIR, "settings": SETTINGS}}


# ---------------------------------------------------------------- 安装验证（应用后自动运行）
def find_bash():
    """Claude Code 运行钩子用的 bash。Windows 上是 Git Bash（不能用 System32 里 WSL 的 bash）。"""
    if os.name != "nt":
        return shutil.which("bash")
    cands = [os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", "")]
    git = shutil.which("git")
    if git:
        root = os.path.dirname(os.path.dirname(git))
        cands += [os.path.join(root, "bin", "bash.exe"), os.path.join(root, "usr", "bin", "bash.exe")]
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", ""),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        if base:
            cands.append(os.path.join(base, "Git", "bin", "bash.exe"))
    return next((c for c in cands if c and os.path.isfile(c)), None)


def run_hook_cmd(bash, cmd, stdin_obj, ascii_json=False):
    fd, sh = tempfile.mkstemp(suffix=".sh")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(cmd)
    env = dict(os.environ)
    if os.name == "nt":
        env["HOME"] = HOME.replace("\\", "/")
    try:
        r = subprocess.run([bash, sh], input=json.dumps(stdin_obj, ensure_ascii=ascii_json).encode("utf-8"),
                           capture_output=True, env=env, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
    finally:
        os.remove(sh)


def verify():
    """检查真实安装：直接运行刚装好的钩子（用临时对话 ID，结束后清理），逐项返回结果。"""
    opts, res = load_opts(), []

    def add(name, ok, detail=""):
        res.append({"name": name, "ok": bool(ok), "detail": detail})

    bash = find_bash()
    add("找到运行钩子的 bash", bash, bash or "Windows 上需要安装 Git for Windows")
    try:
        hk = our_hooks(load_settings())
        add("settings.json 已写入钩子", {"SessionStart", "UserPromptSubmit"} <= set(hk), "、".join(sorted(hk)) or "没有找到")
    except RuntimeError as e:
        add("settings.json 可以读取", False, str(e))
        return res
    block = claude_md_block(opts)
    if block:
        md = open(CLAUDE_MD, encoding="utf-8-sig").read() if os.path.exists(CLAUDE_MD) else ""
        managed = find_managed_block(md)
        add("CLAUDE.md 规则已写入", managed and managed[0].replace(APPENDED_BEGIN, BEGIN).strip() == block.strip(),
            CLAUDE_MD)
    if not bash or "SessionStart" not in hk:
        return res
    sid1, sid2 = "cgs-verify-" + secrets.token_hex(4), "cgs-verify-" + secrets.token_hex(4)
    names = [m["file"] for m in list_memories()]
    try:
        c, o, e = run_hook_cmd(bash, hk["SessionStart"][0], {"session_id": sid1})
        if opts["load_memory"]:
            add(f"新对话：自动加载 {len(names)} 条全局记忆", c == 0 and all(f"===== {n} =====" in o for n in names), e[:200])
        else:
            add("新对话：会话开始钩子运行正常", c == 0, e[:200])
        if "UserPromptSubmit" in hk:
            c, o, e = run_hook_cmd(bash, hk["UserPromptSubmit"][0], {"session_id": sid2})
            add("进行中的对话：下一条消息自动收到最新规则", c == 0 and "全局设置已更新" in o, e[:200])
            c, o2, e = run_hook_cmd(bash, hk["UserPromptSubmit"][0], {"session_id": sid2})
            if opts["remind"] and reminder_text(opts):
                add("每条消息附带规则提醒，且不重复补发", "用户强制规则" in o2 and "全局设置已更新" not in o2, o2[:120])
        pre = hk.get("PreToolUse", [])
        attr = [h for h in pre if "Co-Authored-By" in h]
        if opts["no_attribution"]:
            sig = "Co-Authored-" + "By: Claude <noreply@" + "anthropic.com>"
            c1 = run_hook_cmd(bash, attr[0], {"tool_input": {"command": "git commit -m 'x\n\n" + sig + "'"}})[0] if attr else -1
            c2 = run_hook_cmd(bash, attr[0], {"tool_input": {"command": "git commit -m '修复'"}})[0] if attr else -1
            add("拦截带 Claude 署名的提交，普通提交照常", c1 == 2 and c2 == 0, f"退出码 {c1} / {c2}")
        xk = [h for h in pre if "uw-notify" in h]
        if opts["xiaoke"] and opts["language"] in LANG_RULES:
            c1 = run_hook_cmd(bash, xk[0], {"tool_input": {"command": 'uw-notify "Done" "ok"'}})[0] if xk else -1
            c2 = run_hook_cmd(bash, xk[0], {"tool_input": {"command": 'uw-notify "完成" "好了"'}})[0] if xk else -1
            add("拦截发给小小克的英文通知", c1 == 2 and c2 == 0, f"退出码 {c1} / {c2}")
    finally:
        for s in (sid1, sid2):
            try:
                os.remove(os.path.join(SESS, s))
            except OSError:
                pass
    info = sync_info()
    if info["version"]:
        add("与同步文件夹一致", abs(float(info["version"]) - info["local"]) < 1e-6 or info["local"] > float(info["version"]),
            info["path"])
    return res


# ---------------------------------------------------------------- 自动更新（GitHub Releases）
def _ver(s):
    return tuple(int(x) for x in re.findall(r"\d+", s or "")[:3]) or (0,)


def _get_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json, application/json",
                                               "User-Agent": "claude-global-setup/" + __version__})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8-sig"))


def _why(e):
    code = getattr(e, "code", None)
    if code == 403 or code == 429:
        return f"HTTP {code}，GitHub 接口访问次数超限，稍后再试"
    if code == 404:
        return "HTTP 404，没有找到发布信息"
    if code:
        return f"HTTP {code}"
    return type(e).__name__


def check_update():
    errors = []
    if UPDATE_MANIFEST:  # 发布清单：{"version", "notes", "url", "assets": {文件名: {"url", "size", "sha256"}}}
        try:
            m = _get_json(UPDATE_MANIFEST)
            ver = str(m.get("version") or "")
            a = (m.get("assets") or {}).get(ASSET)
            asset = a and {"url": a.get("url") or f"https://github.com/{REPO}/releases/download/v{ver}/{ASSET}",
                           "size": a.get("size"), "digest": "sha256:" + a["sha256"] if a.get("sha256") else None}
            newer = _ver(ver) > _ver(__version__)
            return {"ok": True, "current": __version__, "latest": ver, "newer": newer and asset is not None,
                    "notes": m.get("notes") or "", "url": m.get("url") or f"https://github.com/{REPO}/releases",
                    "asset": asset}
        except Exception as e:
            errors.append("清单：" + _why(e))
    if UPDATE_API:
        try:
            rel = _get_json(UPDATE_API)
            tag = rel.get("tag_name") or ""
            asset = next((a for a in rel.get("assets") or [] if a.get("name") == ASSET), None)
            newer = _ver(tag) > _ver(__version__)
            return {"ok": True, "current": __version__, "latest": tag.lstrip("vV"), "newer": newer and asset is not None,
                    "notes": rel.get("body") or "", "url": rel.get("html_url") or "",
                    "asset": asset and {"url": asset.get("browser_download_url"), "size": asset.get("size"),
                                        "digest": asset.get("digest")}}
        except Exception as e:
            errors.append("接口：" + _why(e))
    return {"ok": False, "current": __version__, "error": "无法检查更新（" + "；".join(errors) + "）"}


def do_update(restart=True):
    """下载新版本 → 校验大小与 SHA-256 → 替换自身（运行中的 exe 先改名为 .old）→ 重新启动。"""
    info = check_update()
    if not info.get("ok"):
        raise RuntimeError(info.get("error"))
    if not info.get("newer"):
        raise RuntimeError("已经是最新版本")
    a = info["asset"]
    tmp = TOOL + ".download"
    h = hashlib.sha256()
    req = urllib.request.Request(a["url"], headers={"User-Agent": "claude-global-setup/" + __version__})
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
        size = os.path.getsize(tmp)
        if a.get("size") and size != a["size"]:
            raise RuntimeError("下载不完整")
        digest = (a.get("digest") or "").lower()
        if digest.startswith("sha256:") and digest[7:] != h.hexdigest():
            raise RuntimeError("SHA-256 校验失败，已放弃更新")
        with open(tmp, "rb") as f:
            data = f.read()
        if FROZEN:
            if not data.startswith(b"MZ"):
                raise RuntimeError("下载的文件不是有效的程序")
        else:
            compile(data, ASSET, "exec")
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    old = TOOL + ".old"
    if os.path.exists(old):
        try:
            os.remove(old)
        except OSError:
            old = TOOL + f".old-{int(time.time())}"
    os.replace(TOOL, old)  # Windows 不能覆盖正在运行的 exe，但可以改名
    os.replace(tmp, TOOL)
    if restart:
        cmd = [TOOL] if FROZEN else [sys.executable, TOOL]
        kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
        subprocess.Popen(cmd + ["--after-update"], close_fds=True, **kw)
    return info["latest"]


def cleanup_old():
    for p in glob.glob(glob.escape(TOOL) + ".old*"):
        try:
            os.remove(p)
        except OSError:
            pass


# ---------------------------------------------------------------- 完整自测
def run_selftest():
    """在临时目录里跑完整自测（不碰真实配置），返回 (是否全部通过, 输出文本)。"""
    import io
    import contextlib
    import selftest
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok = selftest.main(TOOL, sorted(BUILTIN_PRESETS))
    return ok, buf.getvalue()


# ---------------------------------------------------------------- 设置页面
# 小金同学 × Claude 风格图标（128px PNG）
LOGO_B64 = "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"
PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Claude 全局设置</title>
<link rel="icon" href="data:image/png;base64,{{LOGO}}">
<style>
:root{
  --bg:#f3f1ec;--panel:#fbfaf7;--card:#ffffff;--sunk:#f1eee8;--ink:#1d1b18;--ink2:#46423c;--mute:#8a857d;--line:#e6e2da;
  --acc:#c8633f;--acc2:#e08a5e;--acc-soft:#f7e6dd;--ok:#2b7a4b;--ok-soft:#dff0e5;--warn:#a66a10;--warn-soft:#f8ebd3;--bad:#b4392e;--bad-soft:#f8e0dd;
  --r:16px;--shadow:0 1px 2px rgba(30,20,10,.04),0 8px 24px rgba(30,20,10,.06);
  --mono:ui-monospace,"Cascadia Code","JetBrains Mono",Consolas,"Sarasa Mono SC",monospace;
}
@media(prefers-color-scheme:dark){:root{
  --bg:#151412;--panel:#1b1a17;--card:#22201d;--sunk:#1a1917;--ink:#efede7;--ink2:#c8c3ba;--mute:#8f8a82;--line:#34312c;
  --acc:#e5835d;--acc2:#f0a27c;--acc-soft:#3a2a21;--ok:#68c58f;--ok-soft:#1d3125;--warn:#e2a64c;--warn-soft:#382d1b;--bad:#ec7064;--bad-soft:#3a201d;
  --shadow:0 1px 2px rgba(0,0,0,.35),0 8px 24px rgba(0,0,0,.25);
}}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 system-ui,-apple-system,"PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
button{font:inherit;font-size:14px;border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:10px;padding:8px 15px;cursor:pointer;display:inline-flex;align-items:center;gap:7px;transition:border-color .15s,background .15s,transform .1s}
button:hover{border-color:var(--acc)}button:active{transform:scale(.98)}button:disabled{opacity:.5;cursor:default;transform:none}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
button.pri:hover{filter:brightness(1.06)}button.big{padding:12px 26px;font-size:15px;border-radius:12px}
button.ghost{border-color:transparent;background:transparent;color:var(--ink2)}button.ghost:hover{background:var(--sunk)}
button.danger{color:var(--bad)}button.danger:hover{border-color:var(--bad)}
select,input[type=text],textarea{font:inherit;color:inherit;background:var(--sunk);border:1px solid var(--line);border-radius:10px;padding:9px 12px;width:100%;outline:none;transition:border-color .15s,box-shadow .15s}
select:focus,input:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px var(--acc-soft)}
textarea{resize:vertical;font-size:14px}
.hint{color:var(--mute);font-size:13px;line-height:1.55}
.sw{appearance:none;-webkit-appearance:none;width:44px;height:26px;border-radius:999px;background:var(--line);position:relative;cursor:pointer;flex:none;transition:background .2s;margin:0}
.sw::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.25);transition:transform .2s cubic-bezier(.3,1.4,.6,1)}
.sw:checked{background:var(--acc)}.sw:checked::after{transform:translateX(18px)}
.sw:focus-visible{box-shadow:0 0 0 3px var(--acc-soft)}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow)}
.ico{width:18px;height:18px;flex:none}
@keyframes up{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes fade{from{opacity:0}to{opacity:1}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes pop{0%{transform:scale(.4);opacity:0}70%{transform:scale(1.15)}100%{transform:scale(1);opacity:1}}
@keyframes draw{to{stroke-dashoffset:0}}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 var(--acc-soft)}50%{box-shadow:0 0 0 10px transparent}}
.anim{animation:up .35s ease both}
@media(prefers-reduced-motion:reduce){*{animation-duration:.01s!important;transition-duration:.01s!important}}
.shared-folder-note{display:flex;align-items:flex-start;gap:11px;margin:0 0 16px;padding:12px 16px;border:1px solid var(--line);border-radius:12px;background:var(--panel);color:var(--ink2);font-size:14px}
.shared-folder-note .ico{color:var(--acc);margin-top:3px}
.shared-folder-note code{font:12.5px var(--mono);overflow-wrap:anywhere}

/* ---------- 向导 ---------- */
#wizard{min-height:100%;display:flex;flex-direction:column;align-items:center;padding:40px 20px 120px}
#wizard .shared-folder-note{width:min(860px,100%);margin-bottom:0}
.wz-head{text-align:center;margin-bottom:26px}
.wz-head .logo{margin:0 auto 14px;width:76px;height:76px;border-radius:20px}
.logo{width:52px;height:52px;border-radius:15px;overflow:hidden;box-shadow:var(--shadow);flex:none}
.logo img{width:100%;height:100%;display:block}
.wz-head h1{font-size:26px;margin:0 0 4px}.wz-head p{margin:0;color:var(--mute)}
.stepper{display:flex;align-items:center;gap:10px;margin:22px 0 26px}
.st-i{display:flex;align-items:center;gap:9px;color:var(--mute);font-weight:600;font-size:14px}
.st-i b{width:28px;height:28px;border-radius:50%;display:grid;place-items:center;background:var(--sunk);border:1px solid var(--line);font-size:13px;transition:.25s}
.st-i.on{color:var(--ink)}.st-i.on b{background:var(--acc);border-color:var(--acc);color:#fff;animation:pulse 2s infinite}
.st-i.done b{background:var(--ok);border-color:var(--ok);color:#fff}
.st-line{width:56px;height:2px;background:var(--line);border-radius:2px;overflow:hidden}
.st-line i{display:block;height:100%;width:0;background:var(--ok);transition:width .4s}
.st-line.done i{width:100%}
.wz-card{width:min(860px,100%);padding:28px 30px}
.wz-card h2{margin:0 0 4px;font-size:20px}.wz-card>.hint{margin:0 0 18px}
.wz-foot{position:fixed;left:0;right:0;bottom:0;background:color-mix(in srgb,var(--bg) 85%,transparent);backdrop-filter:blur(10px);border-top:1px solid var(--line)}
.wz-foot>div{width:min(860px,100%);margin:0 auto;padding:14px 20px;display:flex;gap:10px;align-items:center}
.wz-foot .sp{flex:1}
.sum{display:grid;gap:10px;margin:6px 0 20px}
.sum div{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;background:var(--sunk);border-radius:12px}
.sum svg{color:var(--ok);margin-top:3px}

/* ---------- 控制面板 ---------- */
#panel{display:grid;grid-template-columns:236px 1fr;min-height:100%}
@media(max-width:820px){#panel{grid-template-columns:1fr}.side{position:static!important;height:auto!important;flex-direction:row!important;flex-wrap:wrap}.side .grow{display:none}}
.side{position:sticky;top:0;height:100vh;background:var(--panel);border-right:1px solid var(--line);padding:20px 14px;display:flex;flex-direction:column;gap:4px}
.brand{display:flex;gap:11px;align-items:center;padding:4px 8px 18px}
.brand .logo{width:38px;height:38px;border-radius:11px}
.brand b{display:block;font-size:15px}.brand span{font-size:12px;color:var(--mute)}
.nav{display:flex;align-items:center;gap:11px;padding:9px 12px;border-radius:10px;color:var(--ink2);cursor:pointer;border:0;background:transparent;width:100%;font-size:14.5px;position:relative}
.nav:hover{background:var(--sunk)}.nav.on{background:var(--acc-soft);color:var(--ink);font-weight:600}
.nav.on::before{content:"";position:absolute;left:-14px;top:8px;bottom:8px;width:3px;border-radius:3px;background:var(--acc)}
.nav .badge{margin-left:auto;background:var(--acc);color:#fff;font-size:11px;padding:1px 7px;border-radius:999px;font-weight:600}
.grow{flex:1}
.side .ver{font-size:12px;color:var(--mute);padding:8px 12px}
.main{padding:30px 38px 110px;min-width:0}
.page{animation:up .3s ease both;max-width:1000px}
.page>h1{font-size:24px;margin:0 0 4px}.page>.hint{margin:0 0 22px;font-size:14px}
.banner{display:flex;align-items:center;gap:14px;padding:13px 16px;border-radius:14px;background:var(--acc-soft);border:1px solid color-mix(in srgb,var(--acc) 30%,transparent);margin-bottom:22px;animation:up .4s ease both}
.banner b{color:var(--ink)}.banner .sp{flex:1}
.overview-head{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:18px}
.overview-head h1{font-size:24px;margin:0}
.hero{display:flex;gap:26px;align-items:center;padding:28px 30px;margin-bottom:20px}
.ring{width:96px;height:96px;flex:none;position:relative}
.ring svg{width:100%;height:100%}
.hero h2{margin:0 0 4px;font-size:22px}.hero p{margin:0 0 14px;color:var(--ink2);overflow-wrap:anywhere}
@media(max-width:540px){.hero{gap:14px;padding:18px}.ring{width:56px;height:56px}}
.environment-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.environment-grid.single{grid-template-columns:minmax(0,1fr)}
@media(max-width:740px){.environment-grid{grid-template-columns:minmax(0,1fr)}}
.environment{--env-accent:var(--acc);display:flex;flex-direction:column;min-width:0;overflow:hidden;border-top:3px solid var(--env-accent)}
.environment.windows{--env-accent:#527ba7}
@media(prefers-color-scheme:dark){.environment.windows{--env-accent:#85abd5}}
.environment-head{padding:18px 20px 14px}
.environment-context{display:flex;align-items:center;gap:7px;color:var(--ink2);font-size:12px}
.environment-context .ico{color:var(--env-accent);width:15px;height:15px}
.environment h2{font-size:19px;margin:4px 0 0;line-height:1.35}
.environment-host{color:var(--mute);font:12px/1.5 var(--mono);overflow-wrap:anywhere;margin:5px 0 0}
.environment-status{display:flex;align-items:center;gap:7px;font-size:13px;font-weight:650;margin:12px 0 0;color:var(--warn)}
.environment-status::before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor;flex:none}
.environment-status.applied{color:var(--ok)}.environment-status.error{color:var(--bad)}
.environment-details{margin:0;padding:0 20px 10px;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
.environment-details dt,.environment-details dd{margin:0;padding:9px 0;border-top:1px solid var(--line);font-size:13px;overflow-wrap:anywhere}
.environment-details dt{color:var(--ink2);padding-right:8px}
.environment-details dd{text-align:right;font-weight:600}
.environment-foot{margin-top:auto;padding:14px 20px 18px}
.environment-empty{margin:0 20px 20px;padding:14px;background:var(--sunk);border-radius:10px;color:var(--ink2);font-size:13px}
.on-t{color:var(--ok)}.off-t{color:var(--mute)}
.opts .opt{display:flex;align-items:center;gap:18px;padding:16px 20px;border-bottom:1px solid var(--line);cursor:pointer}
.opts .opt:last-child{border:0}.opts .opt .t{flex:1}
.opts .opt .t b{display:block;font-weight:600;margin-bottom:2px}
.opts .opt select{width:160px}
.optico{width:38px;height:38px;border-radius:11px;background:var(--sunk);display:grid;place-items:center;color:var(--acc);flex:none}
.savebar{position:sticky;bottom:16px;margin-top:18px;display:flex;align-items:center;gap:12px;padding:12px 16px;border-radius:14px;background:var(--card);border:1px solid var(--line);box-shadow:var(--shadow)}
.savebar .msg{flex:1;font-size:14px;color:var(--mute)}.savebar .msg.dirty{color:var(--warn);font-weight:600}
.mem{display:grid;grid-template-columns:300px 1fr;min-height:460px;overflow:hidden}
@media(max-width:900px){.mem{grid-template-columns:1fr}}
.mside{border-right:1px solid var(--line);display:flex;flex-direction:column;background:var(--sunk)}
.mlist{flex:1;overflow:auto;max-height:470px;padding:8px}
.mitem{padding:11px 13px;border-radius:11px;cursor:pointer;margin-bottom:3px;border:1px solid transparent;animation:up .3s ease both}
.mitem:hover{background:var(--card)}.mitem.on{background:var(--card);border-color:var(--line);box-shadow:var(--shadow)}
.mitem b{display:flex;align-items:center;gap:7px;font-weight:600;font-size:14px}
.mitem span{color:var(--mute);font-size:12.5px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.tag{font-size:11px;font-weight:600;padding:1px 7px;border-radius:6px;background:var(--acc-soft);color:var(--acc);flex:none}
.tag.user{background:var(--ok-soft);color:var(--ok)}.tag.project,.tag.reference{background:var(--warn-soft);color:var(--warn)}
.mside .ft{display:flex;gap:8px;padding:10px;border-top:1px solid var(--line)}.mside .ft button{flex:1;justify-content:center}
.medit{padding:20px 22px;display:flex;flex-direction:column;gap:12px}
.grid2{display:grid;grid-template-columns:1fr 160px;gap:12px}
.f label{display:block;font-size:12.5px;font-weight:600;color:var(--ink2);margin-bottom:5px}
.mbar{display:flex;gap:8px;align-items:center}.mbar .sp{flex:1}
.empty{color:var(--mute);text-align:center;padding:34px 10px;font-size:14px}
.tabs{display:inline-flex;gap:4px;background:var(--sunk);padding:4px;border-radius:12px;flex-wrap:wrap;margin-bottom:14px}
.tabs button{border:0;background:transparent;color:var(--ink2);padding:7px 14px;border-radius:9px}
.tabs button.on{background:var(--card);color:var(--ink);font-weight:600;box-shadow:var(--shadow)}
pre{margin:0;background:var(--sunk);border:1px solid var(--line);border-radius:12px;padding:15px 17px;max-height:520px;overflow:auto;font:13px/1.65 var(--mono);white-space:pre-wrap;word-break:break-word;color:var(--ink2)}
pre mark{background:var(--acc-soft);color:var(--ink);border-radius:3px}
.cards{display:grid;gap:18px}
.sec{padding:22px 24px}
.sec h3{margin:0 0 4px;font-size:16px;display:flex;align-items:center;gap:9px}.sec h3 svg{color:var(--acc)}
.sec>.hint{margin:0 0 14px}
.kv{display:grid;grid-template-columns:110px 1fr;gap:6px 14px;font-size:14px;margin-bottom:14px}
.kv dt{color:var(--mute)}.kv dd{margin:0;word-break:break-all}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.notes{margin-top:12px;font-size:13.5px}
/* ---------- 弹窗 / 验证动画 ---------- */
.ov{position:fixed;inset:0;background:rgba(20,14,8,.42);backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;z-index:20;padding:20px}
.ov.show{display:flex;animation:fade .2s ease}
.dlg{width:min(560px,100%);max-height:90vh;overflow:auto;padding:26px 28px;animation:up .3s ease both}
.dlg.wide{width:min(720px,100%)}
.dlg h2{margin:0 0 4px;font-size:19px}
.bar{height:6px;border-radius:6px;background:var(--sunk);overflow:hidden;margin:16px 0 14px}
.bar i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--acc),var(--acc2));transition:width .3s ease}
.checks{display:grid;gap:6px}
.ck{display:flex;gap:12px;align-items:flex-start;padding:9px 12px;border-radius:10px;background:var(--sunk);opacity:.35;transition:opacity .25s}
.ck.live{opacity:1}
.ck .st{width:22px;height:22px;flex:none;display:grid;place-items:center;margin-top:1px}
.spin{width:18px;height:18px;border:2.5px solid var(--line);border-top-color:var(--acc);border-radius:50%;animation:spin .7s linear infinite}
.ck .yes,.ck .no{width:22px;height:22px;border-radius:50%;display:grid;place-items:center;color:#fff;animation:pop .35s ease both}
.ck .yes{background:var(--ok)}.ck .no{background:var(--bad)}
.ck .d{font-size:12.5px;color:var(--bad)}
.final{text-align:center;padding:10px 0 4px;animation:up .4s ease both}
.final svg{width:84px;height:84px}
.final circle,.final path{stroke-dasharray:260;stroke-dashoffset:260;animation:draw .8s ease forwards}
.final path{animation-delay:.45s}
.final h3{margin:8px 0 2px;font-size:20px}
.verification-details{margin-top:16px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--sunk);font-size:13px}
.verification-details summary{cursor:pointer;font-weight:600}
.verification-details ul{margin:8px 0 0;padding-inline-start:19px}
.verification-details li+li{margin-top:8px}
.verification-details .hint{overflow-wrap:anywhere}
.dlg .ft{display:flex;gap:10px;justify-content:flex-end;margin-top:18px}
.imp{display:flex;gap:12px;padding:12px 0;border-bottom:1px solid var(--line);cursor:pointer}.imp:last-child{border:0}
.imp input{margin-top:5px;accent-color:var(--acc)}
#toast{position:fixed;left:50%;top:22px;transform:translate(-50%,-12px);background:var(--ink);color:var(--bg);padding:10px 18px;border-radius:11px;opacity:0;transition:.22s;pointer-events:none;font-size:14px;z-index:30;box-shadow:var(--shadow)}
#toast.show{opacity:1;transform:translate(-50%,0)}
.confetti{position:fixed;inset:0;pointer-events:none;z-index:25}
</style></head><body>
<div id="wizard" hidden></div>
<div id="panel" hidden>
  <aside class="side">
    <div class="brand"><div class="logo"><img src="data:image/png;base64,{{LOGO}}" alt="小金同学"></div><div><b>Claude 全局设置</b><span id="sver"></span></div></div>
    <div id="navs"></div>
    <div class="grow"></div>
    <button class="nav" id="quit"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.8 0"/></svg>完成并关闭</button>
  </aside>
  <main class="main"><div id="ban"></div><div id="view"></div></main>
</div>

<div class="ov" id="vov"><div class="card dlg" id="vdlg" role="dialog" aria-modal="true" aria-labelledby="vtitle">
  <div id="vprogress">
    <h2 id="vtitle">正在应用并验证</h2><div class="hint">直接运行真实安装的钩子逐项检查（用临时对话，结束后清理）</div>
    <div class="bar"><i id="vbar"></i></div>
    <div class="checks" id="vlist"></div>
  </div>
  <div id="vresult" hidden>
    <div class="final" id="vfinal"></div>
    <div id="vfailures"></div>
    <div class="ft"><button class="pri" id="vok">完成</button></div>
  </div>
</div></div>
<div class="ov" id="iov"><div class="card dlg wide"><h2>从各项目导入偏好类记忆</h2><div class="hint">这些记忆原本只在各自项目目录里有效，勾选后复制一份到全局记忆。</div>
  <div id="cands" style="max-height:52vh;overflow:auto;margin-top:10px"></div>
  <div class="ft"><button class="ghost" id="icancel">取消</button><button class="pri" id="ido">导入所选</button></div></div></div>
<div class="ov" id="uov"><div class="card dlg" style="text-align:center"><div class="spin" style="width:40px;height:40px;border-width:4px;margin:10px auto 16px"></div><h2 id="utitle">正在下载新版本…</h2><div class="hint" id="usub">下载后会校验 SHA-256，然后替换并重新打开</div></div></div>
<div id="toast"></div>
<canvas class="confetti" id="conf"></canvas>

<script>
const T=new URLSearchParams(location.search).get('t');const $=id=>document.getElementById(id);
async function api(p,b){const r=await fetch('/api/'+p,{method:b?'POST':'GET',headers:{'X-Token':T,'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});
let j=null;try{j=await r.json()}catch{}if(!r.ok)throw new Error((j&&j.error)||('请求失败 '+r.status));return j}
function toast(m){const t=$('toast');t.textContent=m;t.classList.add('show');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),2800)}
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const I={
 home:'<path d="M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/>',
 rules:'<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
 brain:'<path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z"/><path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z"/><path d="M12 5v13"/>',
 eye:'<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>',
 sync:'<path d="M21 12a9 9 0 0 1-15.5 6.2L3 16"/><path d="M3 12a9 9 0 0 1 15.5-6.2L21 8"/><path d="M21 3v5h-5M3 21v-5h5"/>',
 lang:'<path d="m5 8 6 6M4 14l6-6 2-3M2 5h12M7 2h1M22 22l-5-10-5 10M14 18h6"/>',
 bell:'<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
 shield:'<path d="M20 13c0 5-3.5 7.5-7.7 9a1 1 0 0 1-.6 0C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.2-2.7a1.2 1.2 0 0 1 1.6 0C14.5 3.8 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
 chat:'<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/>',
 check:'<path d="M20 6 9 17l-5-5"/>',x:'<path d="M18 6 6 18M6 6l12 12"/>',
 down:'<path d="M12 15V3M7 10l5 5 5-5M5 21h14"/>',test:'<path d="M9 2v6l-5 9a3 3 0 0 0 2.6 4.5h10.8A3 3 0 0 0 20 17l-5-9V2M8 2h8M6.5 15h11"/>',
 trash:'<path d="M3 6h18M8 6V4h8v2M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>',
 copy:'<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
};
const ic=(n,cls='ico')=>`<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${I[n]}</svg>`;
const TYPES={feedback:'偏好',user:'关于我',project:'项目',reference:'参考'};
const OPTS=['remind','no_attribution','load_memory','xiaoke'];
let S=null,draft=null,cur=null,upd=null,page='home',wstep=1,effTab='full_prompt',eff=null;
let ubuntuConnection=null;

/* ---------------- 公共：规则选项 ---------------- */
function optsHTML(){
 const row=(id,icon,title,hint)=>`<label class="opt"><div class="optico">${ic(icon)}</div><div class="t"><b>${title}</b><div class="hint">${hint}</div></div><input type="checkbox" class="sw" data-o="${id}" ${draft[id]?'checked':''}></label>`;
 return `<div class="card opts">
 <div class="opt"><div class="optico">${ic('lang')}</div><div class="t"><b>回复语言</b><div class="hint">对话回复、思考过程、工具说明都用这个语言。写进全局 CLAUDE.md，并设置官方 language 选项。</div></div>
 <select data-o="language"><option ${draft.language==='简体中文'?'selected':''}>简体中文</option><option ${draft.language==='繁體中文'?'selected':''}>繁體中文</option><option value="不限制" ${draft.language==='不限制'?'selected':''}>不限制</option></select></div>
 ${row('remind','bell','每轮提醒','每条消息都附带一句规则提醒，长对话里最容易“忘”，推荐开启。')}
 ${row('no_attribution','shield','禁止 Claude 署名','关闭官方 Co-Authored-By / PR 署名，并拦截任何带 Claude 署名的 git、gh 命令。')}
 ${row('load_memory','brain','全局记忆','新对话开始时自动加载；进行中的对话在下一条消息时自动补发最新内容。')}
 ${row('xiaoke','chat','小小克通知也用中文','发给桌面助手小小克的 uw-notify 通知必须是所选语言，否则拦下。此项只对本机生效，不同步。')}
 </div>`}
function bindOpts(root){root.querySelectorAll('[data-o]').forEach(el=>el.onchange=()=>{const k=el.dataset.o;draft[k]=el.type==='checkbox'?el.checked:el.value;dirty()})}
function isDirty(){return JSON.stringify(draft)!==JSON.stringify(S.opts)}
function dirty(){const m=$('dmsg');if(m){const d=isDirty();m.className='msg'+(d?' dirty':'');m.textContent=d?'● 有未应用的更改':'所有规则已是最新'}}

/* ---------------- 公共：全局记忆 ---------------- */
function memHTML(){return `<div class="card mem"><div class="mside"><div class="mlist" id="mlist"></div>
 <div class="ft"><button id="mnew">＋ 新建</button><button id="mimp">从项目导入</button></div></div>
 <div class="medit"><div class="grid2"><div class="f"><label>名称</label><input type="text" id="m_name" placeholder="例如：提交不加署名"></div>
 <div class="f"><label>类型</label><select id="m_type"><option value="feedback">偏好 / 反馈</option><option value="user">关于我</option><option value="project">项目</option><option value="reference">参考</option></select></div></div>
 <div class="f"><label>一句话说明</label><input type="text" id="m_desc" placeholder="让 Claude 判断什么时候用得上"></div>
 <div class="f" style="flex:1;display:flex;flex-direction:column"><label>内容</label><textarea id="m_body" style="flex:1;min-height:200px" placeholder="写清楚规则本身，最好再写“为什么”和“怎么用”。"></textarea></div>
 <div class="mbar"><span class="hint" id="mfile"></span><span class="sp"></span><button class="ghost danger" id="mdel">${ic('trash')}删除</button><button class="pri" id="msave">保存这条记忆</button></div></div></div>`}
function renderList(){const L=$('mlist');if(!L)return;const ms=S.memories;
 L.innerHTML=ms.length?ms.map((m,i)=>`<div class="mitem ${cur===m.file?'on':''}" data-i="${i}" style="animation-delay:${i*30}ms"><b><span class="tag ${m.type}">${TYPES[m.type]||m.type}</span>${esc(m.name)}</b><span>${esc(m.description||m.body)}</span></div>`).join(''):'<div class="empty">还没有全局记忆<br>点“新建”或“从项目导入”</div>';
 L.querySelectorAll('[data-i]').forEach(e=>e.onclick=()=>editMem(ms[e.dataset.i]))}
function editMem(m){cur=m?m.file:null;$('m_name').value=m?m.name:'';$('m_desc').value=m?m.description:'';$('m_type').value=m?m.type:'feedback';$('m_body').value=m?m.body:'';$('mfile').textContent=m?'文件：'+m.file:'新记忆（未保存）';$('mdel').disabled=!m;renderList()}
function bindMem(){
 $('mnew').onclick=()=>{editMem(null);$('m_name').focus()};
 $('msave').onclick=async()=>{try{const r=await api('memory',{file:cur,name:$('m_name').value,description:$('m_desc').value,type:$('m_type').value,body:$('m_body').value});cur=r.file;await reload();editMem(S.memories.find(m=>m.file===cur));toast('已保存：所有对话下一条消息起生效')}catch(e){toast(e.message)}};
 $('mdel').onclick=async()=>{if(!cur||!confirm('删除这条记忆？'))return;await api('memory/delete',{file:cur});cur=null;await reload();editMem(null);toast('已删除')};
 $('mimp').onclick=openImport;
 editMem(S.memories.find(m=>m.file===cur)||S.memories[0]||null)}
async function openImport(){const c=await api('import');
 $('cands').innerHTML=c.length?c.map(x=>`<label class="imp"><input type="checkbox" value="${esc(x.path)}" ${x.exists?'disabled':''}><div><b>${esc(x.name)}</b>${x.exists?' <span class="hint">（已有同名）</span>':''}<div class="hint">${esc(x.description)}</div><div class="hint">来自 ${esc(x.project)}</div></div></label>`).join(''):'<p class="empty">没找到偏好/反馈类的项目记忆。</p>';
 $('iov').classList.add('show')}
$('icancel').onclick=()=>$('iov').classList.remove('show');
$('ido').onclick=async()=>{const ps=[...document.querySelectorAll('#cands input:checked:not(:disabled)')].map(e=>e.value);$('iov').classList.remove('show');if(!ps.length)return;const r=await api('import',{paths:ps});await reload();renderList();toast(`导入了 ${r.count} 条`)};

/* ---------------- 应用 + 验证动画 ---------------- */
async function applyAndVerify(verifyOnly){
 const ov=$('vov'),dlg=$('vdlg');
 $('vlist').innerHTML='';$('vprogress').hidden=false;$('vresult').hidden=true;$('vbar').style.width='8%';
 $('vtitle').textContent=verifyOnly?'正在验证':'正在应用并验证';dlg.setAttribute('aria-labelledby','vtitle');
 ov.classList.add('show');
 dlg.scrollTop=0;
 let res;try{res=verifyOnly?await api('verify',{}):await api('apply',draft)}catch(e){ov.classList.remove('show');toast(e.message);return}
 const cs=res.checks||[];$('vlist').innerHTML=cs.map((c,i)=>`<div class="ck" id="ck${i}"><div class="st"><div class="spin"></div></div><div><div>${esc(c.name)}</div>${c.ok?'':`<div class="d">${esc(c.detail)}</div>`}</div></div>`).join('');
 for(let i=0;i<cs.length;i++){const el=$('ck'+i);el.classList.add('live');await sleep(260);
  el.querySelector('.st').innerHTML=cs[i].ok?`<div class="yes">${ic('check','ico" style="width:14px;height:14px')}</div>`:`<div class="no">${ic('x','ico" style="width:14px;height:14px')}</div>`;
  $('vbar').style.width=(8+92*(i+1)/cs.length)+'%';await sleep(110)}
 const failed=cs.filter(c=>!c.ok),bad=failed.length;
 $('vfinal').innerHTML=bad?`<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="40" fill="none" stroke="var(--bad)" stroke-width="6"/><path d="M35 35l30 30M65 35L35 65" fill="none" stroke="var(--bad)" stroke-width="7" stroke-linecap="round"/></svg><h3 id="vresult-title">有 ${bad} 项没有通过</h3><div class="hint">修正后可以在「总览」里重新验证</div>`
  :`<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="40" fill="none" stroke="var(--ok)" stroke-width="6"/><path d="M31 52l13 13 26-28" fill="none" stroke="var(--ok)" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/></svg><h3 id="vresult-title">全部生效</h3><div class="hint">新对话会自动加载；进行中的对话在下一条消息时自动收到最新内容</div>`;
 $('vfailures').innerHTML=bad?`<details class="verification-details"><summary>查看失败项</summary><ul>${failed.map(c=>`<li>${esc(c.name)}${c.detail?`<div class="hint">${esc(c.detail)}</div>`:''}</li>`).join('')}</ul></details>`:'';
 $('vprogress').hidden=true;$('vresult').hidden=false;dlg.setAttribute('aria-labelledby','vresult-title');
 dlg.scrollTop=0;$('vok').focus({preventScroll:true});if(!bad)confetti();
 await reload();if(!$('panel').hidden)render()}
$('vok').onclick=()=>{$('vov').classList.remove('show');if(!$('wizard').hidden){$('wizard').hidden=true;$('panel').hidden=false;page='home'}render()};
function confetti(){const c=$('conf'),x=c.getContext('2d');c.width=innerWidth;c.height=innerHeight;const cols=['#c8633f','#e08a5e','#2b7a4b','#68c58f','#e2a64c'];
 const ps=Array.from({length:90},()=>({x:innerWidth/2,y:innerHeight/2-40,vx:(Math.random()-.5)*14,vy:Math.random()*-13-3,r:Math.random()*5+3,c:cols[Math.random()*cols.length|0],a:Math.random()*6}));
 let t=0;(function f(){x.clearRect(0,0,c.width,c.height);ps.forEach(p=>{p.x+=p.vx;p.y+=p.vy;p.vy+=.42;p.a+=.2;x.save();x.translate(p.x,p.y);x.rotate(p.a);x.fillStyle=p.c;x.fillRect(-p.r,-p.r/2,p.r*2,p.r);x.restore()});if(++t<110)requestAnimationFrame(f);else x.clearRect(0,0,c.width,c.height)})()}

/* ---------------- 向导 ---------------- */
function sharedFolderNote(){
 return `<aside class="shared-folder-note" aria-label="共享文件夹提示">${ic('sync')}<div>
 <strong>要同步规则和记忆，请把本工具放在 Windows 和 Ubuntu 两边都能访问的共享文件夹里。</strong>
 <div>在 Windows 中使用时，请打开 <code>ClaudeGlobalSetup.exe</code>。在 Ubuntu 中使用时，请打开 <code>claude_global_setup.py</code>。</div>
 </div></aside>`;
}
function renderWizard(){const W=$('wizard');
 const steps=['选择规则','检查全局记忆','应用并验证'];
 const st=steps.map((n,i)=>`<div class="st-i ${wstep===i+1?'on':wstep>i+1?'done':''}"><b>${wstep>i+1?ic('check','ico" style="width:14px;height:14px'):i+1}</b>${n}</div>${i<2?`<div class="st-line ${wstep>i+1?'done':''}"><i></i></div>`:''}`).join('');
 let body='';
 if(wstep===1)body=`<h2>第一步：选择规则</h2><p class="hint">这些规则会对 Claude Code 的所有项目、所有对话生效，以后随时可以在控制面板里修改。</p>${optsHTML()}`;
 if(wstep===2)body=`<h2>第二步：检查全局记忆</h2><p class="hint">全局记忆在所有项目里都有效。已经帮你放好了 ${S.memories.length} 条默认提示词，可以修改、删除或新建，也能从各项目导入以前记下的偏好。</p>${memHTML()}`;
 if(wstep===3){const o=draft;const items=[
   o.language!=='不限制'&&`回复语言：<b>${o.language}</b>（包括思考过程和工具说明）`,o.remind&&'每条消息附带规则提醒',o.no_attribution&&'禁止 Claude 署名，拦截带署名的提交',
   o.load_memory&&`加载 <b>${S.memories.length}</b> 条全局记忆（新对话自动加载，进行中的对话下一条消息补发）`,o.xiaoke&&'发给小小克的通知也必须用中文',
   `与同步文件夹共享：<span class="hint">${esc(S.sync.path)}</span>`].filter(Boolean);
  body=`<h2>第三步：应用并验证</h2><p class="hint">点下面的按钮后会写入设置，并直接运行刚装好的钩子逐项检查。修改前会自动备份，随时可以撤销。</p>
  <div class="sum">${items.map(t=>`<div>${ic('check')}<span>${t}</span></div>`).join('')}</div>
  <div style="text-align:center"><button class="pri big" id="wapply">${ic('shield')}应用并验证</button></div>`}
 W.innerHTML=`<div class="wz-head anim"><div class="logo"><img src="data:image/png;base64,{{LOGO}}" alt="小金同学"></div><h1>欢迎使用 Claude 全局设置</h1><p>三步完成，之后对所有项目、所有对话永久生效</p></div>
 ${sharedFolderNote()}
 <div class="stepper">${st}</div><div class="card wz-card anim" key="${wstep}">${body}</div>
 <div class="wz-foot"><div><button class="ghost" id="wprev" ${wstep===1?'disabled':''}>上一步</button><span class="sp hint">第 ${wstep} / 3 步</span>${wstep<3?'<button class="pri" id="wnext">下一步</button>':''}</div></div>`;
 if(wstep===1)bindOpts(W);if(wstep===2)bindMem();
 $('wprev').onclick=()=>{wstep--;renderWizard()};if($('wnext'))$('wnext').onclick=()=>{wstep++;renderWizard();scrollTo(0,0)};
 if($('wapply'))$('wapply').onclick=()=>applyAndVerify(false)}

/* ---------------- 控制面板 ---------------- */
const NAV=[['home','home','总览'],['rules','rules','规则'],['mem','brain','全局记忆'],['eff','eye','生效内容'],['sync','sync','同步与更新']];
function renderNav(){$('navs').innerHTML=NAV.map(([k,i,n])=>`<button class="nav ${page===k?'on':''}" data-p="${k}">${ic(i)}${n}${k==='sync'&&upd&&upd.newer?'<span class="badge">新</span>':''}</button>`).join('');
 document.querySelectorAll('[data-p]').forEach(b=>b.onclick=()=>{page=b.dataset.p;render();scrollTo(0,0)});$('sver').textContent='v'+S.version}
function renderBanner(){$('ban').innerHTML=upd&&upd.newer?`<div class="banner">${ic('down')}<div><b>发现新版本 v${esc(upd.latest)}</b><div class="hint">当前 v${esc(upd.current)} · 更新后会自动重新打开并重新应用设置</div></div><span class="sp"></span><button class="ghost" id="bnotes">更新内容</button><button class="pri" id="bupd">立即更新</button></div>`:'';
 if($('bupd')){$('bupd').onclick=doUpdate;$('bnotes').onclick=()=>{page='sync';render()}}}
function fmt(v){if(!v)return '—';const d=new Date(v*1000);return d.toLocaleString()}
function localStatusHero(){const st=S.status,ok=st.installed&&!st.outdated&&!st.error;
 const ring=ok?`<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="42" fill="var(--ok-soft)"/><circle cx="50" cy="50" r="42" fill="none" stroke="var(--ok)" stroke-width="6" stroke-dasharray="264" stroke-dashoffset="264" style="animation:draw .9s ease forwards"/><path d="M33 51l12 12 23-25" fill="none" stroke="var(--ok)" stroke-width="7" stroke-linecap="round" stroke-linejoin="round" stroke-dasharray="80" stroke-dashoffset="80" style="animation:draw .5s .5s ease forwards"/></svg>`
  :`<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="42" fill="var(--warn-soft)"/><path d="M50 28v28" stroke="var(--warn)" stroke-width="8" stroke-linecap="round"/><circle cx="50" cy="70" r="5" fill="var(--warn)"/></svg>`;
 const title=st.error?'设置文件有误':ok?'全部生效中':st.outdated?'需要重新应用':'尚未应用';
 const sub=st.error?esc(st.error):ok?'新对话自动加载；进行中的对话在下一条消息时自动收到最新内容。':'点“应用”把规则写入 Claude Code。';
 return `<section class="card hero" aria-labelledby="local-status-title"><div class="ring" aria-hidden="true">${ring}</div><div>
 <h2 id="local-status-title">${title}</h2><p>${sub}</p><div class="row">
 <button class="pri" id="hver">${ic('shield')}重新验证</button><button id="happly">${ic('sync')}重新应用</button>
 </div></div></section>`;
}
function environmentCard(key,title){
 const local=key===S.environment;
 const live=key==='ubuntu'&&S.environment==='windows'&&ubuntuConnection?.status==='ok';
 const data=local?S.local_environment:live?ubuntuConnection.snapshot:S.peer_environments[key];
 const name='env-'+key;
 const head=`<div class="environment-head">
 <div class="environment-context">${ic(local?'home':'sync')}${local?'当前设备':live?'虚拟机':data?'共享目录中的状态':'远程状态'}</div>
 <h2 id="${name}">${title}</h2>
 ${data?`<p class="environment-host">${esc(data.host)}</p>`:''}
 <p class="environment-status ${data?.phase||''}">${data?{applied:'规则已应用',existing:'已读取 Claude 配置',pending:live?'未发现全局配置':'尚未应用',outdated:'需要重新应用',error:'设置文件有误'}[data.phase]
    :key==='ubuntu'&&ubuntuConnection?.status==='loading'?'正在读取':key==='ubuntu'&&ubuntuConnection?.status==='error'?'暂未读到 Ubuntu 状态':'尚未上报'}</p>
 </div>`;
 if(!data)return `<section class="card environment ${key}" aria-labelledby="${name}">${head}
 <p class="environment-empty">${key==='ubuntu'&&S.environment==='windows'
   ?esc(ubuntuConnection?.detail||'通过 Ubuntu Workspace 已有的 SSH 连接读取。')
   :'在'+title+'打开同一共享目录里的新版工具，状态会显示在这里。'}</p></section>`;
 const configured=['applied','outdated','existing'].includes(data.phase);
 const enabled=v=>configured&&typeof v==='boolean'?(v?'已开启':'已关闭'):'—';
 const sync=!S.sync.version?'无同步记录':Number(S.sync.version)!==data.synced?'待同步':'已同步';
 const rows=[['回复语言',configured&&data.language||'—'],['禁止 Claude 署名',enabled(data.no_attribution)],
   ['全局记忆',data.memories+' 条'+(configured&&data.load_memory===false?' · 自动加载关闭':'')],
   ['每轮提醒',enabled(data.remind)],['共享同步',live&&!data.synced?'无同步记录':sync],
   ['工具版本',data.tool_version?'v'+data.tool_version:'—']];
 return `<section class="card environment ${key}" aria-labelledby="${name}">${head}
 <dl class="environment-details">${rows.map(([label,value])=>`<dt>${label}</dt><dd>${esc(value)}</dd>`).join('')}</dl>
 ${local?'':`<div class="environment-foot hint">${live?'读取时间':'上次上报'} · ${fmt(data.reported_at)}</div>`}</section>`;
}
async function refreshUbuntu(){
 if(S.environment!=='windows'||ubuntuConnection?.status==='loading')return;
 const update=()=>{const card=$('env-ubuntu')?.closest('.environment');
  if(card)card.outerHTML=environmentCard('ubuntu','Ubuntu 工作空间')};
 ubuntuConnection={status:'loading'};update();
 try{ubuntuConnection=await api('workspace-status')}
 catch(e){ubuntuConnection={status:'error',detail:e.message}}
 update();
}
function pageHome(){
 const paired=Boolean(S.environment);
 return `<div class="overview-head"><h1>总览</h1><button id="hrefresh">${ic('sync')}刷新状态</button></div>
 ${sharedFolderNote()}${localStatusHero()}
 <div class="environment-grid ${paired?'':'single'}">${paired?environmentCard('windows','Windows 本地环境')+
 environmentCard('ubuntu','Ubuntu 工作空间'):environmentCard(null,'本地环境')}</div>`;
}
function pageRules(){return `<h1>规则</h1><p class="hint">修改后点“应用”，会自动验证并对所有对话生效</p>${optsHTML()}
 <div class="savebar"><span class="msg" id="dmsg"></span><button class="ghost" id="rreset">还原</button><button class="pri" id="rapply">${ic('shield')}应用并验证</button></div>`}
function pageMem(){return `<h1>全局记忆</h1><p class="hint">在所有项目里都有效。保存后新对话立即生效，进行中的对话在下一条消息时自动收到</p>${memHTML()}`}
const CAPS={full_prompt:()=>'按新对话首轮汇总本机的全局 CLAUDE.md、开场记忆和每轮提醒。项目规则、@ 引用、其他钩子和会话上下文由 Claude Code 按实际会话加载。',
 claude_md:p=>`直接读取 ${p.claude_md}。高亮部分由本工具管理，其余是你或其他程序写的。`,
 session:p=>`对话开始、压缩或清空后注入，内容来自 ${p.memdir}。进行中的对话在内容变化后的下一条消息补发。`,
 reminder:()=>'每条消息都会附带。',settings:p=>`${p.settings} 中与本工具相关的项。`};
function pageEff(){return `<h1>生效内容</h1>
 <div class="tabs" id="etabs">${[['full_prompt','完整全局提示词'],['claude_md','全局 CLAUDE.md'],['session','对话开始注入'],['reminder','每轮提醒'],['settings','设置项']].map(([k,n])=>`<button data-k="${k}" class="${effTab===k?'on':''}">${n}</button>`).join('')}</div>
 <div class="card sec"><div class="row" style="margin-bottom:10px"><span class="hint" id="ecap" style="flex:1"></span><button class="ghost" id="erefresh">${ic('sync')}刷新</button><button class="ghost" id="ecopy" disabled>${ic('copy')}复制</button></div><pre id="epre">加载中…</pre></div>`}
function pageSync(){const y=S.sync;
 return `<h1>同步与更新</h1><p class="hint">Windows 与虚拟机共用设置、检查新版本、完整自测</p><div class="cards">
 <div class="card sec"><h3>${ic('sync')}Windows 与虚拟机同步</h3><p class="hint">把本工具放在两边都能访问的共享文件夹里，任一端修改后，另一端在下一条消息或新对话开始时自动合并。</p>
 <dl class="kv"><dt>同步文件夹</dt><dd>${esc(y.path)}</dd><dt>最近一次</dt><dd>${y.version?esc(y.from)+' · '+fmt(y.version):'还没有同步数据（点“应用”后开始）'}</dd><dt>本工具</dt><dd>${esc(S.tool)}</dd></dl></div>
 <div class="card sec"><h3>${ic('down')}版本更新</h3><p class="hint">从 GitHub Releases 检查新版本；下载后校验 SHA-256，再替换并自动重新打开。</p>
 <dl class="kv"><dt>当前版本</dt><dd>v${esc(S.version)}${S.frozen?'（exe）':'（脚本）'}</dd><dt>最新版本</dt><dd id="ulatest">${upd?(upd.ok?'v'+esc(upd.latest||'?')+(upd.newer?' · 可以更新':' · 已是最新'):esc(upd.error)):'检查中…'}</dd></dl>
 <div class="row"><button id="ucheck">${ic('sync')}检查更新</button>${upd&&upd.newer?`<button class="pri" id="udo">${ic('down')}立即更新到 v${esc(upd.latest)}</button>`:''}</div>
 ${upd&&upd.newer&&upd.notes?`<div class="notes"><pre>${esc(upd.notes)}</pre></div>`:''}</div>
 <div class="card sec"><h3>${ic('test')}完整自测</h3><p class="hint">在临时目录里把所有功能跑一遍（全新安装、钩子、拦截、同步、进行中对话、页面、自动更新），不碰真实配置。约需 1–2 分钟。</p>
 <div class="row"><button id="tdo">${ic('test')}开始完整自测</button><span class="hint" id="tstat"></span></div><pre id="tout" style="margin-top:12px;display:none"></pre></div>
 <div class="card sec"><h3>${ic('chat')}进行中的对话</h3><p class="hint">一般不需要任何操作：进行中的对话在你发下一条消息时会自动收到最新规则和记忆。万一某个对话里钩子被禁用，可以复制这段提示词粘贴进去：</p>
 <div class="row"><button id="lcopy">${ic('copy')}复制备用提示词</button></div></div>
 <div class="card sec"><h3 style="color:var(--bad)">${ic('trash')}撤销</h3><p class="hint">删除本工具写入的钩子、规则块和设置（记忆文件会保留），只影响这台机器。</p><button class="danger" id="uninst">撤销全部设置</button></div>
 </div>`}
const LIVE='【全局设置已更新】请现在用工具读取 ~/.claude/CLAUDE.md 和 ~/.claude/global-memory/ 目录下的全部 .md 文件（Windows 上是 %USERPROFILE%\\.claude\\…），从这条消息起在本对话中严格遵守其中的规则和记忆。读完后只用一句话告诉我加载了哪些规则，不要做别的。';
async function copyText(t){try{await navigator.clipboard.writeText(t);return true}catch{const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();let ok=false;try{ok=document.execCommand('copy')}catch{}a.remove();return ok}}
async function showEff(){
 const pre=$('epre'),copy=$('ecopy');copy.disabled=true;
 document.querySelectorAll('#etabs button').forEach(b=>b.classList.toggle('on',b.dataset.k===effTab));
 try{
  const data=eff||await api('effective');
  if($('epre')!==pre)return;
  eff=data;$('ecap').textContent=CAPS[effTab](data.paths);
  const text=data[effTab];copy.disabled=!text;
  if(!text){pre.textContent='当前没有可预览的内容。';return}
  if(effTab==='claude_md')pre.innerHTML=esc(text).replace(/(&lt;!-- claude-global-setup:begin[\s\S]*?claude-global-setup:end --&gt;)/,'<mark>$1</mark>');
  else pre.textContent=text;
 }catch(e){if($('epre')===pre)pre.textContent=e.message;}
}
function render(){if(!$('panel').hidden){renderNav();renderBanner();const V=$('view');
 V.innerHTML=`<div class="page">${{home:pageHome,rules:pageRules,mem:pageMem,eff:pageEff,sync:pageSync}[page]()}</div>`;
 if(page==='home'){
  if(!ubuntuConnection)refreshUbuntu();
  $('hver').onclick=()=>applyAndVerify(true);
  $('happly').onclick=()=>{draft={...S.opts};applyAndVerify(false)};
  $('hrefresh').onclick=async()=>{const button=$('hrefresh');button.disabled=true;
   refreshUbuntu();
   try{await reload();if(page==='home'){render();$('hrefresh').focus()}}
   catch(e){toast(e.message)}finally{button.disabled=false}};
 }
 if(page==='rules'){bindOpts(V);dirty();$('rapply').onclick=()=>applyAndVerify(false);$('rreset').onclick=()=>{draft={...S.opts};render()}}
 if(page==='mem')bindMem();
 if(page==='eff'){eff=null;showEff();document.querySelectorAll('#etabs button').forEach(b=>b.onclick=()=>{effTab=b.dataset.k;showEff()});
  $('erefresh').onclick=()=>{eff=null;showEff()};
  $('ecopy').onclick=async()=>toast(await copyText(eff&&eff[effTab]||'')?'已复制':'复制失败，请手动选择')}
 if(page==='sync'){$('ucheck').onclick=async()=>{$('ulatest').textContent='检查中…';upd=await api('update');render();toast(upd.ok?(upd.newer?'发现新版本 v'+upd.latest:'已是最新版本'):upd.error)};
  if($('udo'))$('udo').onclick=doUpdate;
  $('lcopy').onclick=async()=>toast(await copyText(LIVE)?'已复制，粘贴到那个对话里发送即可':'复制失败');
  $('uninst').onclick=async()=>{if(!confirm('撤销本工具写入的全部设置？（记忆文件会保留）'))return;await api('uninstall',{});await reload();render();toast('已撤销')};
  $('tdo').onclick=runSelftest}
 }else renderWizard()}
async function runSelftest(){const b=$('tdo'),s=$('tstat'),o=$('tout');b.disabled=true;let n=0;const tm=setInterval(()=>s.textContent=`正在自测… ${++n} 秒`,1000);
 try{const r=await api('selftest',{});o.style.display='block';o.textContent=r.output;s.innerHTML=r.ok?'<b class="on-t">全部通过</b>':'<b style="color:var(--bad)">有失败项，见下方</b>'}catch(e){s.textContent=e.message}
 clearInterval(tm);b.disabled=false}
async function doUpdate(){if(!confirm(`更新到 v${upd.latest}？会下载新版本、校验后替换，并自动重新打开。`))return;$('uov').classList.add('show');
 try{await api('update',{});$('utitle').textContent='已更新到 v'+upd.latest;$('usub').textContent='新版本已在新的浏览器页面打开，可以关闭这个页面了。';document.querySelector('#uov .spin').style.display='none'}
 catch(e){$('uov').classList.remove('show');toast('更新失败：'+e.message)}}
$('quit').onclick=async()=>{if(!$('rapply')||!isDirty()||confirm('还有未应用的更改，确定关闭？')){await api('quit',{});document.body.innerHTML='<div style="display:grid;place-items:center;height:100%;text-align:center"><div><h1>设置已保存</h1><p class="hint">可以关掉这个页面了。新开的和进行中的 Claude 对话都会自动生效。</p></div></div>'}};
async function reload(){const keep=draft&&S&&(!$('wizard').hidden||(page==='rules'&&isDirty()));S=await api('state');if(!keep)draft={...S.opts}}
(async()=>{try{S=await api('state');draft={...S.opts};
 if(S.status.configured){$('panel').hidden=false}else{$('wizard').hidden=false}render();
 api('update').then(u=>{upd=u;if(!$('panel').hidden){
  if(page==='sync')render();else{renderNav();renderBanner()}
 }}).catch(()=>{});
 setInterval(()=>api('ping').catch(()=>{}),30000)}catch(e){toast(e.message)}})();
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    token = ""
    server_ref = None
    window = None
    last_seen = time.time()

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        if self.headers.get("X-Token") != self.token:
            self.send(403, {"error": "无效请求"})
            return False
        Handler.last_seen = time.time()
        return True

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            Handler.last_seen = time.time()
            return self.send(200, PAGE.replace("{{LOGO}}", LOGO_B64).encode("utf-8"), "text/html; charset=utf-8")
        if not self.authed():
            return
        try:
            if path == "/api/state":
                opts, memories, st, sync = load_opts(), list_memories(), status(), sync_info()
                local = environment_snapshot(st, opts, len(memories), sync["local"])
                publish_environment_status(local)
                peers = {key: read_environment_status(key) for key in ENVIRONMENTS if key != ENVIRONMENT}
                return self.send(200, {"opts": opts, "memories": memories, "status": st, "sync": sync,
                                       "version": __version__, "frozen": FROZEN, "tool": TOOL, "host": HOST_LABEL,
                                       "environment": ENVIRONMENT, "local_environment": local, "peer_environments": peers})
            if path == "/api/import":
                return self.send(200, import_candidates())
            if path == "/api/effective":
                return self.send(200, effective())
            if path == "/api/workspace-status":
                if ENVIRONMENT != "windows":
                    return self.send(200, {"status": "unavailable"})
                try:
                    from ubuntu_workspace import workspace_status
                except ImportError:
                    return self.send(200, {"status": "unavailable", "detail": "需要用 Windows exe 版读取 SSH 状态。"})
                return self.send(200, workspace_status(HOME))
            if path == "/api/update":
                return self.send(200, check_update())
            if path == "/api/ping":
                return self.send(200, {"ok": True})
        except Exception as e:
            return self.send(500, {"error": str(e)})
        self.send(404, {"error": "未找到"})

    def do_POST(self):
        if not self.authed():
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            path = self.path.split("?")[0]
            if path == "/api/memory":
                fn = save_memory(body)
                push()
                return self.send(200, {"file": fn})
            if path == "/api/memory/delete":
                delete_memory(body.get("file", ""))
                push()
                return self.send(200, {"ok": True})
            if path == "/api/import":
                n = do_import(body.get("paths") or [])
                push()
                return self.send(200, {"count": n})
            if path == "/api/apply":
                opts = apply(body)
                return self.send(200, {"opts": opts, "checks": verify()})
            if path == "/api/verify":
                return self.send(200, {"checks": verify()})
            if path == "/api/selftest":
                ok, out = run_selftest()
                return self.send(200, {"ok": ok, "output": out})
            if path == "/api/update":
                latest = do_update(restart=True)
                self.send(200, {"ok": True, "latest": latest})
                close_app()  # 新版本会自己打开新窗口
                return
            if path == "/api/uninstall":
                uninstall()
                return self.send(200, {"ok": True})
            if path == "/api/quit":
                self.send(200, {"ok": True})
                close_app()
                return
        except Exception as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "未找到"})


def close_app():
    """有窗口时走原生关闭流程，浏览器模式直接停止服务。"""
    if Handler.window is not None:
        Handler.window.destroy()
    elif Handler.server_ref is not None:
        threading.Thread(target=Handler.server_ref.shutdown, daemon=True).start()


def _dark_mode():
    if os.name != "nt":
        return False
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def open_window(url, on_closed, test=False):
    """用独立的原生窗口显示设置页面（Windows 上是 WinForms + Edge WebView2）。打不开就返回 False，退回浏览器。"""
    try:
        import webview
    except Exception:
        return False
    result = {}

    def probe(win):  # --window-test：隐藏窗口里确认页面真的渲染出来了
        js = ("(typeof S!=='undefined'&&S&&document.querySelector('#wizard,#panel'))?"
              "(document.getElementById('panel').hidden?'wizard':'panel')+'|'+document.title:''")
        for _ in range(60):
            time.sleep(0.5)
            try:
                r = win.evaluate_js(js)
            except Exception:
                r = ""
            if r:
                result["page"] = r
                break
        win.destroy()

    try:
        if os.name == "nt" and webview.initialize("edgechromium").renderer != "edgechromium":
            return False  # 旧版 MSHTML 无法渲染设置页，交给默认浏览器。
        win = webview.create_window("Claude 全局设置", url, width=1200, height=820, min_size=(900, 620),
                                    background_color="#151412" if _dark_mode() else "#f3f1ec",
                                    hidden=test or bool(os.environ.get("CGS_WINDOW_HIDDEN")))  # 后者供自测模拟点 ×
        win.events.closed += on_closed
        Handler.window = win
        kw = {"gui": "edgechromium"} if os.name == "nt" else {}
        if test:
            webview.start(probe, win, **kw)
            print("窗口测试：", result.get("page") or "页面没有渲染出来")
            if not result.get("page"):
                sys.exit(1)
        else:
            webview.start(**kw)
        return True
    except SystemExit:
        raise
    except Exception as e:
        print("无法打开独立窗口，改用浏览器：", e)
        return False
    finally:
        Handler.window = None


def serve(open_ui=True, window_test=False):
    if pull():
        print("已从同步文件夹拉取另一端的最新设置。")
    elif seed():
        print("已导入预设记忆，确认无误后点“应用”。")
    Handler.token = secrets.token_urlsafe(16)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Handler.server_ref = srv
    url = f"http://127.0.0.1:{srv.server_address[1]}/?t={Handler.token}"
    if os.environ.get("CGS_URL_FILE"):  # 自测用：无控制台的 exe 拿不到标准输出
        with open(os.environ["CGS_URL_FILE"], "w", encoding="utf-8") as f:
            f.write(url)

    def run_server():
        with srv:
            srv.serve_forever(poll_interval=0.05)

    def watchdog():  # 浏览器模式下页面关掉后（不再心跳）自动退出，免得后台一直挂着
        while True:
            time.sleep(15)
            if time.time() - Handler.last_seen > 180:
                srv.shutdown()
                return

    th = threading.Thread(target=run_server, daemon=True)
    th.start()
    try:
        if open_ui and open_window(url, srv.shutdown, test=window_test):
            return
        if window_test:
            print("窗口测试：没有可用的独立窗口组件")
            sys.exit(1)
        print("Claude 全局设置已打开：", url)
        if open_ui:
            print("（没有可用的独立窗口组件，改用浏览器打开；设置完点“完成并关闭”，或按 Ctrl+C 退出）")
            browser = threading.Timer(0.5, webbrowser.open, args=(url,))
            browser.daemon = True
            browser.start()
        threading.Thread(target=watchdog, daemon=True).start()
        while th.is_alive():
            th.join(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        th.join()
        Handler.server_ref = None
        print("已退出。")


def main():
    try:
        _main(sys.argv[1:])
    except RuntimeError as e:
        print("出错：", e, file=sys.stderr)
        sys.exit(1)


def _main(args):
    if "--sync" in args:
        sync_now()
        return
    cleanup_old()
    if "--apply" in args:
        pull() or seed()
        o = apply(load_opts())
        print("已应用：", json.dumps(o, ensure_ascii=False))
    elif "--verify" in args:
        res = verify()
        for r in res:
            print(("✔ " if r["ok"] else "✘ ") + r["name"] + ("" if r["ok"] else f"  —— {r['detail']}"))
        sys.exit(0 if all(r["ok"] for r in res) else 1)
    elif "--selftest" in args:
        import selftest
        sys.exit(0 if selftest.main(TOOL, sorted(BUILTIN_PRESETS)) else 1)
    elif "--check-update" in args:
        print(json.dumps(check_update(), ensure_ascii=False, indent=2))
    elif "--update" in args:
        print("已更新到", do_update(restart="--no-restart" not in args))
    elif "--uninstall" in args:
        uninstall()
        print("已撤销本工具写入的设置（记忆文件保留在", MEMDIR, "）")
    elif "--status" in args:
        print(json.dumps({**status(), "opts": load_opts(), "memories": [m["name"] for m in list_memories()]},
                         ensure_ascii=False, indent=2))
    elif "--version" in args:
        print(__version__)
    elif args and args[0] in ("-h", "--help"):
        print(__doc__)
    else:
        if "--after-update" in args and os.path.exists(CONF):
            apply(load_opts())  # 新版本可能改了钩子写法：自动重新应用一次
        serve(open_ui="--no-browser" not in args, window_test="--window-test" in args)


if __name__ == "__main__":
    main()
