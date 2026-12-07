#!/usr/bin/env python3
"""Claude 全局设置工具

打开一次、设置一次，之后对所有项目、所有会话永久生效：
  - 强制 Claude 用指定语言（默认简体中文）回复与思考
  - 禁止在 git 提交 / PR 里加 Claude 署名（关闭官方署名 + 拦截带署名的 git/gh 命令）
  - 全局记忆：保存在 ~/.claude/global-memory/，每次会话开始自动加载，跨项目有效

用法：
  python3 claude_global_setup.py            打开设置页面（本机浏览器）
  python3 claude_global_setup.py --apply    按上次保存的选项直接应用（无界面）
  python3 claude_global_setup.py --uninstall  撤销本工具写入的全部设置（保留记忆文件）
  python3 claude_global_setup.py --status   查看当前状态

只用 Python 标准库，所有改动都写在 ~/.claude 里，不依赖本文件所在位置。
"""
import glob
import hashlib
import http.server
import json
import os
import platform
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser

__version__ = "1.0.0"

HOME = os.path.expanduser("~")
CLAUDE = os.path.join(HOME, ".claude")
SETTINGS = os.path.join(CLAUDE, "settings.json")
CLAUDE_MD = os.path.join(CLAUDE, "CLAUDE.md")
MEMDIR = os.path.join(CLAUDE, "global-memory")
CONF = os.path.join(MEMDIR, ".config.json")
PROJECTS = os.path.join(CLAUDE, "projects")
SYNCED = os.path.join(MEMDIR, ".synced")  # 本机已同步到的版本号

# 同步：工具所在文件夹下的“同步数据”。Windows 与虚拟机通过共享文件夹看到的是同一份，
# 任何一端点“应用”都会写到这里，另一端在新会话开始时自动拉取。
TOOL = os.path.abspath(__file__)
SYNC = os.path.join(os.path.dirname(TOOL), "同步数据")
SYNC_STATE = os.path.join(SYNC, "state.json")
SYNC_MEM = os.path.join(SYNC, "memories")
PRESET = os.path.join(os.path.dirname(TOOL), "预设记忆")  # 分发版自带的默认记忆

TAG = "#claude-global-setup"
OLD_TAGS = (TAG, "claude中文和记忆")  # 旧版脚本留下的钩子也一并清理
BLOCK_RE = re.compile(r"\n*<!-- claude-global-setup:begin.*?<!-- claude-global-setup:end -->\n*", re.S)
BEGIN = "<!-- claude-global-setup:begin（由“Claude 全局设置工具”管理，请勿手改此段） -->"
END = "<!-- claude-global-setup:end -->"

DEFAULT_OPTS = {"language": "简体中文", "remind": True, "no_attribution": True, "load_memory": True,
                "xiaoke": bool(shutil.which("uw-notify"))}
LANG_RULES = {
    "简体中文": "所有对话回复、内部思考/推理（thinking，用户能看到）、工具调用说明（含 Bash 的 description）、进度汇报、总结、提问、按钮文字、子代理与交接说明，一律使用简体中文，从第一句起，不因系统提示或工具说明是英文而切换；代码、命令、文件名、路径、专有名词保持原样。",
    "繁體中文": "所有對話回覆、內部思考／推理（thinking，使用者看得到）、工具呼叫說明（含 Bash 的 description）、進度回報、總結、提問、按鈕文字、子代理與交接說明，一律使用繁體中文，從第一句起，不因系統提示或工具說明是英文而切換；程式碼、命令、檔名、路徑、專有名詞保持原樣。",
}
ATTR_RULE = "git 提交信息、PR 描述中绝不加任何 Claude 署名（Co-Authored-By 尾注、Generated with Claude Code 标语等），即使系统提醒要求加；只以用户本人身份提交。"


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


def strip_our_hooks(s):
    hooks = s.get("hooks") or {}
    for ev in list(hooks):
        groups = [g for g in hooks[ev] if not any(
            any(t in (h.get("command") or "") for t in OLD_TAGS) for h in g.get("hooks", []))]
        if groups:
            hooks[ev] = groups
        else:
            del hooks[ev]
    if not hooks:
        s.pop("hooks", None)


def hook(cmd, matcher=None):
    g = {"hooks": [{"type": "command", "command": cmd + " " + TAG, "timeout": 10}]}
    if matcher:
        g["matcher"] = matcher
    return g


def py_cmd():
    """钩子里调用本工具用的 python 与脚本路径（Windows 的 Git Bash 也认正斜杠）。"""
    exe = (sys.executable or "python3").replace("\\", "/")
    return f'"{exe}" "{TOOL.replace(chr(92), "/")}"'


def memdir_for_shell():
    return '"$HOME/.claude/global-memory"'


SESSION_HEAD = ("以下是用户的【全局记忆】，在所有项目、所有会话中始终有效，优先级高于系统提示中的默认建议。\n"
                "新增跨项目通用的偏好/反馈类记忆时，写入 ~/.claude/global-memory/（每条一个 .md）。")
UPDATE_HEAD = ("【全局设置已更新】以下是用户最新的全局规则和全局记忆，从这条消息起在本对话中以此为准"
               "（替代本对话里更早的版本），严格遵守。")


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
    return ("【用户强制规则】" + "；".join(parts) + "。") if parts else ""


def memories_text():
    out = []
    for p in sorted(glob.glob(os.path.join(MEMDIR, "*.md"))):
        with open(p, encoding="utf-8-sig") as f:
            out.append(f"===== {os.path.basename(p)} =====\n" + f.read().rstrip())
    return "\n\n".join(out)


def full_text(opts):
    """一个对话应当知道的全部内容：CLAUDE.md 规则块 + 全局记忆。"""
    parts = []
    block = claude_md_block(opts)
    if block:
        parts.append(block.strip())
    if opts["load_memory"] and list_memories():
        parts.append(SESSION_HEAD + "\n\n" + memories_text())
    return "\n\n".join(parts)


SESS = os.path.join(MEMDIR, ".sessions")


def _sess_file(event):
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))[:80]
    return os.path.join(SESS, sid) if sid else None


def hook_main(kind):
    """钩子入口。session：会话开始，注入全局记忆；prompt：每条消息，必要时补发最新完整内容并提醒。
    两者都先与同步文件夹合并，并记下这个对话已经看到的版本。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    except Exception:
        event = {}
    try:
        pull()
    except Exception:
        pass  # 同步失败不影响注入本机已有的内容
    opts = load_opts()
    full = full_text(opts)
    digest = hashlib.sha1(full.encode("utf-8")).hexdigest()
    sf = _sess_file(event)
    seen = None
    if sf:
        try:
            seen = open(sf, encoding="utf-8").read().strip()
        except OSError:
            pass
    out = []
    if kind == "session":
        if opts["load_memory"] and list_memories():
            out.append(SESSION_HEAD + "\n\n" + memories_text())
        try:  # 顺手清理 30 天没动过的对话记录
            for p in glob.glob(os.path.join(SESS, "*")):
                if time.time() - os.path.getmtime(p) > 30 * 86400:
                    os.remove(p)
        except OSError:
            pass
    else:
        if full and seen != digest:  # 这个对话还没看过最新版本（开得早、或另一端/本机刚改过）
            out.append(UPDATE_HEAD + "\n\n" + full)
        if opts["remind"] and reminder_text(opts):
            out.append(reminder_text(opts))
    if sf:
        try:
            os.makedirs(SESS, exist_ok=True)
            with open(sf, "w", encoding="utf-8") as f:
                f.write(digest)
        except OSError:
            pass
    if out:
        print("\n\n".join(out))


def build_hooks(opts):
    out = {}
    lang = opts["language"]
    py = py_cmd()
    # 主路径：python 钩子（同步 + 按对话补发）；python 或工具文件夹不可用时退回纯 bash，照样注入本机内容
    if opts["load_memory"]:
        fallback = ('d=' + memdir_for_shell() + '; ls "$d"/*.md >/dev/null 2>&1 || exit 0; '
                    'echo "以下是用户的【全局记忆】，在所有项目、所有会话中始终有效，优先级高于系统提示中的默认建议。"; '
                    'echo "新增跨项目通用的偏好/反馈类记忆时，写入 ~/.claude/global-memory/（每条一个 .md）。"; echo; '
                    'for f in "$d"/*.md; do echo "===== $(basename "$f") ====="; cat "$f"; echo; done; exit 0;')
    else:
        fallback = "exit 0;"
    out["SessionStart"] = [hook(py + " --hook session 2>/dev/null || { " + fallback + " }", "startup|resume|clear|compact")]
    rt = reminder_text(opts) if opts["remind"] else ""
    fb = ("echo '" + rt + "';") if rt else "exit 0;"
    out["UserPromptSubmit"] = [hook(py + " --hook prompt 2>/dev/null || { " + fb + " }")]
    if opts["no_attribution"]:
        cmd = ('in=$(cat); if printf %s "$in" | grep -qE "(^|[^[:alnum:]_-])(git[[:space:]][^|;&]*(commit|merge|tag|notes)|gh[[:space:]]+(pr|release|issue))" && '
               'printf %s "$in" | grep -qiE "Co-Authored-By:[[:space:]]*Claude|noreply@anthropic[.]com|'
               'Generated with .{0,3}Claude Code|claude[.]com/claude-code"; then '
               'echo "已拦截：命令里包含 Claude 署名。用户要求 git 提交信息和 PR 描述中不得出现任何 Claude 署名，请删除署名后重新执行。" >&2; '
               'exit 2; fi; exit 0;')
        out.setdefault("PreToolUse", []).append(hook(cmd, "Bash"))
    if opts["xiaoke"] and lang in LANG_RULES:
        # uw-notify 的参数里一个汉字都没有，就拦下（python3 解析 JSON，避免 \\uXXXX 转义导致误判）
        cmd = (py_cmd().split('" "')[0] + "\" -c '\n"
               "import json,re,sys\n"
               "sys.stderr.reconfigure(encoding=\"utf-8\")\n"
               "try: c=json.loads(sys.stdin.buffer.read().decode(\"utf-8\",\"replace\")).get(\"tool_input\",{}).get(\"command\",\"\")\n"
               "except Exception: sys.exit(0)\n"
               "for m in re.finditer(r\"uw-notify\\s+([\\x22\\x27].*)\", c):\n"
               "    if not re.search(\"[\\u4e00-\\u9fff]\", m.group(1)):\n"
               f"        print(\"已拦截：发给小小克的通知（uw-notify）必须使用{lang}，请把标题和说明改成{lang}后重新执行。\", file=sys.stderr); sys.exit(2)\n"
               "';")
        out.setdefault("PreToolUse", []).append(hook(cmd, "Bash"))
    return out


def claude_md_block(opts):
    lines = []
    if opts["language"] in LANG_RULES:
        lines.append("- 语言（强制，最高优先级）：" + LANG_RULES[opts["language"]])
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
    return f"{BEGIN}\n## 全局规则\n" + "\n".join(lines) + f"\n{END}\n"


def write_claude_md(block):
    txt = ""
    if os.path.exists(CLAUDE_MD):
        with open(CLAUDE_MD, encoding="utf-8-sig") as f:
            txt = f.read()
    # 只动本工具自己的那一段：已有就原位更新，没有就追加到末尾；文件里其他内容一个字都不改
    m = BLOCK_RE.search(txt)
    if m:
        before, after = txt[:m.start()].rstrip("\n"), txt[m.end():].lstrip("\n")
    else:
        before, after = txt.rstrip("\n"), ""
    new = "\n\n".join(x for x in (before, block.strip("\n"), after.rstrip("\n")) if x)
    new = new + "\n" if new else ""
    if new != txt:
        if txt:
            backup(CLAUDE_MD)
        os.makedirs(CLAUDE, exist_ok=True)
        with open(CLAUDE_MD, "w", encoding="utf-8", newline="\n") as f:
            f.write(new)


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
    save_settings(s)
    write_claude_md(claude_md_block(opts))
    os.makedirs(MEMDIR, exist_ok=True)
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
            json.dump({"version": v, "from": platform.node() + " / " + platform.system(), "opts": load_opts()},
                      f, ensure_ascii=False, indent=2)
        _mark(v)
    except OSError:
        pass  # 同步文件夹不可写（如共享目录没挂载）时只影响同步，不影响本机设置


def seed():
    """本机从没用过本工具时，导入随工具附带的预设记忆（已有的同名文件不覆盖）。"""
    if os.path.exists(CONF) or not os.path.isdir(PRESET):
        return 0
    os.makedirs(MEMDIR, exist_ok=True)
    n = 0
    for p in glob.glob(os.path.join(PRESET, "*.md")):
        dst = os.path.join(MEMDIR, os.path.basename(p))
        if not os.path.exists(dst):
            shutil.copy(p, dst)
            n += 1
    return n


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
    if os.path.exists(CONF):
        opts["xiaoke"] = load_opts()["xiaoke"]  # 小小克只和本机有关（只有装了 uw-notify 的机器才用得上），不跟随另一端
    apply(opts, share=False)
    _mark(v)
    if kept:
        push()
    return True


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
    if os.path.exists(CONF):
        os.remove(CONF)


def status():
    try:
        s = load_settings()
    except RuntimeError as e:
        return {"installed": False, "error": str(e)}
    cmds = [h.get("command", "") for gs in (s.get("hooks") or {}).values() for g in gs for h in g.get("hooks", [])]
    md = open(CLAUDE_MD, encoding="utf-8-sig").read() if os.path.exists(CLAUDE_MD) else ""
    return {"installed": any(TAG in c for c in cmds) or "claude-global-setup:begin" in md,
            "legacy": any("claude中文和记忆" in c and TAG not in c for c in cmds),
            "settings": SETTINGS, "claude_md": CLAUDE_MD, "memdir": MEMDIR}


def effective():
    """读取真实文件，返回 Claude 实际会收到的提示内容。"""
    try:
        s = load_settings()
    except RuntimeError as e:
        s = {"_error": str(e)}
    md = open(CLAUDE_MD, encoding="utf-8-sig").read() if os.path.exists(CLAUDE_MD) else ""
    groups = (s.get("hooks") or {}) if isinstance(s.get("hooks"), dict) else {}
    ours = {ev: h["command"] for ev, gs in groups.items() for g in gs for h in g.get("hooks", [])
            if TAG in (h.get("command") or "")}
    reminder = ""
    m = re.search(r"echo '(.*?)';", ours.get("UserPromptSubmit", ""), re.S)
    if m:
        reminder = m.group(1)
    session = ""
    if "SessionStart" in ours and list_memories():
        session = ("以下是用户的【全局记忆】，在所有项目、所有会话中始终有效，优先级高于系统提示中的默认建议。\n"
                   "新增跨项目通用的偏好/反馈类记忆时，写入 ~/.claude/global-memory/（每条一个 .md）。\n\n")
        for p in sorted(glob.glob(os.path.join(MEMDIR, "*.md"))):
            session += f"===== {os.path.basename(p)} =====\n" + open(p, encoding="utf-8-sig").read().rstrip() + "\n\n"
    keys = {k: s[k] for k in ("language", "attribution", "includeCoAuthoredBy", "_error") if k in s}
    keys["我们的钩子"] = sorted(ours)
    return {"claude_md": md, "session": session.rstrip(), "reminder": reminder,
            "settings": json.dumps(keys, ensure_ascii=False, indent=2),
            "paths": {"claude_md": CLAUDE_MD, "memdir": MEMDIR, "settings": SETTINGS}}


# ---------------------------------------------------------------- 设置页面
PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Claude 全局设置</title>
<style>
:root{
  --bg:#f4f2ed;--card:#fffefb;--sunk:#f0ede6;--ink:#211f1b;--ink2:#4a4741;--mute:#85817a;--line:#e5e1d8;
  --acc:#c4623f;--acc-soft:#f6e3da;--ok:#2d7a4c;--ok-soft:#dcefe3;--warn:#a86a12;--warn-soft:#f7ead2;--bad:#b23a2f;
  --r:14px;--shadow:0 1px 2px rgba(40,30,20,.05),0 4px 16px rgba(40,30,20,.05);
  --mono:ui-monospace,"Cascadia Code","JetBrains Mono",Consolas,"Sarasa Mono SC",monospace;
}
@media(prefers-color-scheme:dark){:root{
  --bg:#191816;--card:#22211e;--sunk:#1c1b19;--ink:#eeece6;--ink2:#c9c5bd;--mute:#8e8a83;--line:#34322e;
  --acc:#e3805c;--acc-soft:#3b2a22;--ok:#63c28b;--ok-soft:#1f3328;--warn:#e0a54a;--warn-soft:#3a2f1c;--bad:#ea6d61;
  --shadow:0 1px 2px rgba(0,0,0,.3);
}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 system-ui,-apple-system,"PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:1040px;margin:0 auto;padding:36px 24px 120px}
header{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:26px;flex-wrap:wrap}
.brand{display:flex;gap:14px;align-items:center}
.logo{width:44px;height:44px;border-radius:12px;background:var(--acc);display:grid;place-items:center;color:#fff;box-shadow:var(--shadow)}
h1{font-size:24px;margin:0;letter-spacing:.2px}.sub{color:var(--mute);margin:2px 0 0;font-size:14px}
.pill{display:inline-flex;align-items:center;gap:7px;padding:5px 12px;border-radius:999px;font-size:13px;font-weight:600;background:var(--sunk);color:var(--mute)}
.pill i{width:8px;height:8px;border-radius:50%;background:currentColor}
.pill.ok{background:var(--ok-soft);color:var(--ok)}.pill.warn{background:var(--warn-soft);color:var(--warn)}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);margin-bottom:20px;overflow:hidden}
.card>.hd{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:16px 22px;border-bottom:1px solid var(--line)}
.hd h2{font-size:16px;margin:0;display:flex;align-items:center;gap:9px}.hd h2 svg{color:var(--acc)}
.hd .hint{margin:0}.bd{padding:6px 22px}
.hint{color:var(--mute);font-size:13px;line-height:1.55}
.opt{display:flex;align-items:center;gap:18px;padding:15px 0;border-bottom:1px solid var(--line)}.opt:last-child{border:0}
.opt .t{flex:1}.opt .t b{display:block;font-weight:600;margin-bottom:1px}
select,input[type=text],textarea{font:inherit;color:inherit;background:var(--sunk);border:1px solid var(--line);border-radius:9px;padding:8px 11px;width:100%;outline:none;transition:border-color .15s,box-shadow .15s}
select:focus,input:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px var(--acc-soft)}
.opt select{width:150px}
textarea{min-height:200px;resize:vertical;font-size:14px}
.sw{appearance:none;-webkit-appearance:none;width:42px;height:24px;border-radius:999px;background:var(--line);position:relative;cursor:pointer;flex:none;transition:background .18s;margin:0}
.sw::after{content:"";position:absolute;top:3px;left:3px;width:18px;height:18px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.25);transition:transform .18s}
.sw:checked{background:var(--acc)}.sw:checked::after{transform:translateX(18px)}
.sw:focus-visible{box-shadow:0 0 0 3px var(--acc-soft)}
button{font:inherit;font-size:14px;border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:9px;padding:7px 14px;cursor:pointer;display:inline-flex;align-items:center;gap:6px;transition:border-color .15s,background .15s}
button:hover{border-color:var(--acc)}button:disabled{opacity:.5;cursor:default}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600;padding:9px 20px}
button.pri:hover{filter:brightness(1.06)}button.ghost{border-color:transparent;background:transparent;color:var(--ink2)}
button.ghost:hover{background:var(--sunk)}button.danger{color:var(--bad)}
.mem{display:grid;grid-template-columns:290px 1fr;gap:0;min-height:420px}
@media(max-width:760px){.mem{grid-template-columns:1fr}.side{border-right:0!important;border-bottom:1px solid var(--line)}}
.side{border-right:1px solid var(--line);display:flex;flex-direction:column;background:var(--sunk)}
.list{flex:1;overflow:auto;max-height:430px;padding:8px}
.item{padding:10px 12px;border-radius:10px;cursor:pointer;margin-bottom:2px;border:1px solid transparent}
.item:hover{background:var(--card)}.item.on{background:var(--card);border-color:var(--line);box-shadow:var(--shadow)}
.item b{display:flex;align-items:center;gap:7px;font-weight:600;font-size:14px}
.item span{color:var(--mute);font-size:12.5px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.tag{font-size:11px;font-weight:600;padding:1px 7px;border-radius:6px;background:var(--acc-soft);color:var(--acc);flex:none}
.tag.user{background:var(--ok-soft);color:var(--ok)}.tag.project,.tag.reference{background:var(--warn-soft);color:var(--warn)}
.side .ft{display:flex;gap:8px;padding:10px;border-top:1px solid var(--line)}.side .ft button{flex:1;justify-content:center}
.ed{padding:18px 22px;display:flex;flex-direction:column;gap:12px}
.grid2{display:grid;grid-template-columns:1fr 150px;gap:12px}
.f label{display:block;font-size:12.5px;font-weight:600;color:var(--ink2);margin-bottom:4px}
.edbar{display:flex;gap:8px;align-items:center}.edbar .sp{flex:1}
.empty{color:var(--mute);text-align:center;padding:30px 10px;font-size:14px}
.tabs{display:flex;gap:4px;background:var(--sunk);padding:4px;border-radius:11px;flex-wrap:wrap}
.tabs button{border:0;background:transparent;color:var(--ink2);padding:6px 13px;border-radius:8px}
.tabs button.on{background:var(--card);color:var(--ink);font-weight:600;box-shadow:var(--shadow)}
.eff{padding:16px 22px 20px}.effcap{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px}
pre{margin:0;background:var(--sunk);border:1px solid var(--line);border-radius:10px;padding:14px 16px;max-height:460px;overflow:auto;font:13px/1.65 var(--mono);white-space:pre-wrap;word-break:break-word;color:var(--ink2)}
pre mark{background:var(--acc-soft);color:var(--ink);border-radius:3px}
.dock{position:fixed;left:0;right:0;bottom:0;background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(10px);border-top:1px solid var(--line)}
.dock>div{max-width:1040px;margin:0 auto;padding:12px 24px;display:flex;align-items:center;gap:10px}
.dock .msg{flex:1;font-size:13.5px;color:var(--mute);display:flex;align-items:center;gap:8px}
.dock .msg.dirty{color:var(--warn);font-weight:600}
#toast{position:fixed;left:50%;top:22px;transform:translate(-50%,-10px);background:var(--ink);color:var(--bg);padding:9px 18px;border-radius:10px;opacity:0;transition:.2s;pointer-events:none;font-size:14px;z-index:9}
#toast.show{opacity:1;transform:translate(-50%,0)}
dialog{border:1px solid var(--line);border-radius:var(--r);background:var(--card);color:var(--ink);max-width:720px;width:92%;padding:0;box-shadow:0 20px 60px rgba(0,0,0,.25)}
dialog::backdrop{background:rgba(20,15,10,.35)}
dialog .hd{padding:16px 22px;border-bottom:1px solid var(--line)}dialog h2{margin:0;font-size:16px}
#cands{max-height:58vh;overflow:auto;padding:6px 22px}
.imp{display:flex;gap:12px;padding:12px 0;border-bottom:1px solid var(--line);cursor:pointer}.imp:last-child{border:0}
.imp input{margin-top:5px;accent-color:var(--acc)}
dialog .ft{display:flex;gap:8px;justify-content:flex-end;padding:14px 22px;border-top:1px solid var(--line)}
.done{text-align:center;padding:120px 20px}.done h1{margin-bottom:8px}
</style></head><body><main>
<header><div class="brand"><div class="logo"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.8L20 10l-5 3.8L16.6 20 12 16.6 7.4 20 9 13.8 4 10l6.1-1.2z"/></svg></div>
<div><h1>Claude 全局设置</h1><p class="sub">设置一次，对所有项目、所有新会话永久生效</p><p class="sub" id="sync"></p></div></div>
<span id="st" class="pill"><i></i>检查中…</span></header>

<section class="card"><div class="hd"><h2><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/></svg>基本规则</h2></div>
<div class="bd">
<div class="opt"><div class="t"><b>回复语言</b><div class="hint">写进全局 CLAUDE.md 最顶部，同时设置官方 language 选项。</div></div>
<select id="language"><option>简体中文</option><option>繁體中文</option><option value="不限制">不限制</option></select></div>
<label class="opt"><div class="t"><b>每轮提醒</b><div class="hint">每次发消息都附带一句规则提醒。长对话里最容易“忘”，推荐开启。</div></div><input type="checkbox" class="sw" id="remind"></label>
<label class="opt"><div class="t"><b>禁止 Claude 署名</b><div class="hint">关闭官方 Co-Authored-By / PR 署名，并拦截任何带 Claude 署名的 git、gh 命令。</div></div><input type="checkbox" class="sw" id="no_attribution"></label>
<label class="opt"><div class="t"><b>自动加载全局记忆</b><div class="hint">每次会话开始（以及压缩、清空后）注入下方全部记忆。普通记忆只在单个项目里有效，这里的在所有项目都有效。</div></div><input type="checkbox" class="sw" id="load_memory"></label>
<label class="opt"><div class="t"><b>小小克通知也用中文</b><div class="hint">发给桌面助手小小克的通知（uw-notify）、每轮结束自动转发的回复首行都按上面的语言；不是该语言的 uw-notify 命令会被拦下。权限提示等 Claude Code 自带的英文提示改不了。<b>此项只对本机生效，不同步。</b></div></div><input type="checkbox" class="sw" id="xiaoke"></label>
</div></section>

<section class="card"><div class="hd"><h2><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z"/><path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z"/><path d="M12 5v13"/></svg>全局记忆 <span class="hint" id="mcount"></span></h2>
<span class="hint">保存后立即生效，无需重新应用</span></div>
<div class="mem"><div class="side"><div class="list" id="list"></div>
<div class="ft"><button id="new">＋ 新建</button><button id="imp">从项目导入</button></div></div>
<div class="ed">
<div class="grid2"><div class="f"><label>名称</label><input type="text" id="m_name" placeholder="例如：提交不加署名"></div>
<div class="f"><label>类型</label><select id="m_type"><option value="feedback">偏好 / 反馈</option><option value="user">关于我</option><option value="project">项目</option><option value="reference">参考</option></select></div></div>
<div class="f"><label>一句话说明</label><input type="text" id="m_desc" placeholder="让 Claude 判断什么时候用得上"></div>
<div class="f" style="flex:1;display:flex;flex-direction:column"><label>内容</label><textarea id="m_body" style="flex:1" placeholder="写清楚规则本身，最好再写“为什么”和“怎么用”。"></textarea></div>
<div class="edbar"><span class="hint" id="mfile"></span><span class="sp"></span><button id="del" class="ghost danger">删除</button><button id="save">保存这条记忆</button></div>
</div></div></section>

<section class="card"><div class="hd"><h2><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/></svg>当前生效的提示词</h2>
<div class="tabs" id="tabs"><button data-k="claude_md" class="on">全局 CLAUDE.md</button><button data-k="session">会话开始注入</button><button data-k="reminder">每轮提醒</button><button data-k="settings">设置项</button></div></div>
<div class="eff"><div class="effcap"><span class="hint" id="effcap"></span><button class="ghost" id="copy">复制</button></div><pre id="eff"></pre></div>
</section>
</main>

<div class="dock"><div><span class="msg" id="dmsg">所有设置已是最新</span>
<button class="ghost" id="live">进行中的对话怎么生效</button><button class="ghost danger" id="uninst">撤销全部</button><button class="ghost" id="quit">完成并关闭</button><button class="pri" id="apply">应用并永久生效</button></div></div>

<dialog id="dlg"><div class="hd"><h2>从各项目导入偏好类记忆</h2><div class="hint">这些记忆原本只在各自项目目录里有效。勾选后会复制一份到全局记忆。</div></div>
<div id="cands"></div><div class="ft"><button class="ghost" id="cancel">取消</button><button class="pri" id="doimp">导入所选</button></div></dialog>
<dialog id="ldlg"><div class="hd"><h2 id="ltitle">已应用 ✓ 所有对话都会生效</h2>
<div class="hint"><b>新对话</b>：开始时自动加载全部规则和记忆。<br><b>进行中的对话</b>：你在那个对话里<b>发下一条消息时</b>，会自动收到最新的完整规则和记忆，不需要任何操作（另一台机器上的对话也一样）。</div></div>
<div style="padding:16px 22px">
<div class="f"><label>备用：如果某个对话里钩子被关掉了（比如该项目自己的设置禁用了钩子），可以复制下面这段粘贴进去发送</label>
<textarea id="ltext" readonly style="min-height:120px;font-size:14px"></textarea></div>
</div>
<div class="ft"><button class="ghost" id="lclose">知道了</button><button class="pri" id="lcopy">复制</button></div></dialog>
<div id="toast"></div>
<script>
const T=new URLSearchParams(location.search).get('t');const $=id=>document.getElementById(id);
async function api(p,b){const r=await fetch('/api/'+p,{method:b?'POST':'GET',headers:{'X-Token':T,'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});
const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function toast(m){const t=$('toast');t.textContent=m;t.classList.add('show');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),2600)}
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const TYPES={feedback:'偏好',user:'关于我',project:'项目',reference:'参考'};const OPTS=['remind','no_attribution','load_memory','xiaoke'];
let mems=[],cur=null,saved=null,eff=null,tab='claude_md';
function opts(){const o={language:$('language').value};OPTS.forEach(k=>o[k]=$(k).checked);return o}
function dirty(){const d=saved&&JSON.stringify(opts())!==JSON.stringify(saved);const m=$('dmsg');m.className='msg'+(d?' dirty':'');m.textContent=d?'● 有未应用的更改':'所有设置已是最新'}
function render(){$('mcount').textContent=mems.length?`· ${mems.length} 条`:'';
$('list').innerHTML=mems.length?mems.map((m,i)=>`<div class="item ${cur===m.file?'on':''}" data-i="${i}"><b><span class="tag ${m.type}">${TYPES[m.type]||m.type}</span>${esc(m.name)}</b><span>${esc(m.description||m.body)}</span></div>`).join(''):'<div class="empty">还没有全局记忆<br>点“新建”或“从项目导入”</div>';
document.querySelectorAll('.item[data-i]').forEach(e=>e.onclick=()=>edit(mems[e.dataset.i]))}
function edit(m){cur=m?m.file:null;$('m_name').value=m?m.name:'';$('m_desc').value=m?m.description:'';$('m_type').value=m?m.type:'feedback';$('m_body').value=m?m.body:'';$('mfile').textContent=m?'文件：'+m.file:'新记忆（未保存）';$('del').disabled=!m;render()}
const CAPS={claude_md:p=>`Claude Code 每次会话都会读取 ${p.claude_md}。高亮部分由本工具管理，其余是你或其他程序写的。`,
session:p=>`会话开始、压缩或清空后注入，内容来自 ${p.memdir}。`,
reminder:()=>'每次你发消息时附加在消息后面。',settings:p=>`${p.settings} 中与本工具相关的项。`};
function showEff(){if(!eff)return;document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.k===tab));
$('effcap').textContent=CAPS[tab](eff.paths);let t=eff[tab];
if(!t){$('eff').innerHTML='<span class="hint">（当前未生效：对应选项没开，或还没点“应用”）</span>';return}
let h=esc(t);if(tab==='claude_md')h=h.replace(/(&lt;!-- claude-global-setup:begin[\s\S]*?claude-global-setup:end --&gt;)/,'<mark>$1</mark>');$('eff').innerHTML=h}
async function load(){const s=await api('state');saved=s.opts;$('language').value=s.opts.language;OPTS.forEach(k=>$(k).checked=s.opts[k]);mems=s.memories;
const st=$('st');st.className='pill '+(s.status.error?'warn':s.status.installed?'ok':'warn');st.innerHTML='<i></i>'+esc(s.status.error?'设置文件有误':s.status.installed?'已生效':'尚未应用');
const y=s.sync;$('sync').textContent=y.version?`同步：${y.path} · 最近一次由 ${y.from} 于 ${new Date(y.version*1000).toLocaleString()} 写入（Windows 与虚拟机共用，另一端新开会话时自动拉取）`:`同步：${y.path}（点“应用”后开始同步）`;
if(cur&&!mems.find(m=>m.file===cur))cur=null;edit(mems.find(m=>m.file===cur)||null);dirty();eff=await api('effective');showEff()}
['language',...OPTS].forEach(k=>$(k).onchange=dirty);
document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>{tab=b.dataset.k;showEff()});
$('copy').onclick=async()=>{try{await navigator.clipboard.writeText(eff[tab]||'');toast('已复制')}catch{toast('复制失败，请手动选择')}};
$('new').onclick=()=>{edit(null);$('m_name').focus()};
$('save').onclick=async()=>{try{const r=await api('memory',{file:cur,name:$('m_name').value,description:$('m_desc').value,type:$('m_type').value,body:$('m_body').value});cur=r.file;await load();toast('已保存：新对话立即生效；进行中的对话发下一条消息时自动更新')}catch(e){toast(e.message)}};
$('del').onclick=async()=>{if(!cur||!confirm('删除这条记忆？'))return;await api('memory/delete',{file:cur});cur=null;await load();toast('已删除')};
const LIVE='【全局设置已更新】请现在用工具读取 ~/.claude/CLAUDE.md 和 ~/.claude/global-memory/ 目录下的全部 .md 文件（Windows 上是 %USERPROFILE%\\.claude\\…），从这条消息起在本对话中严格遵守其中的规则和记忆。读完后只用一句话告诉我加载了哪些规则，不要做别的。';
function liveDlg(applied){$('ltitle').textContent=applied?'已应用 ✓ 所有对话都会生效':'进行中的对话怎么生效';$('ltext').value=LIVE;$('lcopy').textContent='复制';$('ldlg').showModal()}
async function copyText(t){try{await navigator.clipboard.writeText(t);return true}catch{const a=$('ltext');a.focus();a.select();try{return document.execCommand('copy')}catch{return false}}}
$('lcopy').onclick=async()=>{const ok=await copyText($('ltext').value);$('lcopy').textContent=ok?'已复制 ✓':'请手动选中复制';if(ok)toast('已复制，粘贴到进行中的对话里发送即可')};
$('lclose').onclick=()=>$('ldlg').close();$('live').onclick=()=>liveDlg(false);
$('apply').onclick=async()=>{try{await api('apply',opts());await load();liveDlg(true)}catch(e){toast(e.message)}};
$('uninst').onclick=async()=>{if(!confirm('撤销本工具写入的全部设置？（记忆文件会保留）'))return;try{await api('uninstall',{});await load();toast('已撤销')}catch(e){toast(e.message)}};
$('quit').onclick=async()=>{if($('dmsg').classList.contains('dirty')&&!confirm('还有未应用的更改，确定关闭？'))return;await api('quit',{});document.body.innerHTML='<main class="done"><h1>设置已保存</h1><p class="sub">可以关掉这个页面了。新开的 Claude 会话会自动生效。</p></main>'};
$('imp').onclick=async()=>{const c=await api('import');$('cands').innerHTML=c.length?c.map(x=>`<label class="imp"><input type="checkbox" value="${esc(x.path)}" ${x.exists?'disabled':''}><div><b>${esc(x.name)}</b>${x.exists?' <span class="hint">（已有同名）</span>':''}<div class="hint">${esc(x.description)}</div><div class="hint">来自 ${esc(x.project)}</div></div></label>`).join(''):'<p class="empty">没找到偏好/反馈类的项目记忆。</p>';$('dlg').showModal()};
$('cancel').onclick=()=>$('dlg').close();
$('doimp').onclick=async()=>{const ps=[...document.querySelectorAll('#cands input:checked:not(:disabled)')].map(e=>e.value);if(!ps.length){$('dlg').close();return}const r=await api('import',{paths:ps});$('dlg').close();await load();toast(`导入了 ${r.count} 条，记得检查有没有重复`)};
load().catch(e=>toast(e.message));
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    token = ""
    server_ref = None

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
        return True

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            return self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if not self.authed():
            return
        try:
            if path == "/api/state":
                return self.send(200, {"opts": load_opts(), "memories": list_memories(), "status": status(),
                                       "sync": sync_info()})
            if path == "/api/import":
                return self.send(200, import_candidates())
            if path == "/api/effective":
                return self.send(200, effective())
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
                return self.send(200, {"opts": apply(body)})
            if path == "/api/uninstall":
                uninstall()
                return self.send(200, {"ok": True})
            if path == "/api/quit":
                self.send(200, {"ok": True})
                threading.Thread(target=self.server_ref.shutdown, daemon=True).start()
                return
        except Exception as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "未找到"})


def serve(open_browser=True):
    if pull():
        print("已从同步文件夹拉取另一端的最新设置。")
    elif seed():
        print("已导入预设记忆，确认无误后点“应用并永久生效”。")
    Handler.token = secrets.token_urlsafe(16)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Handler.server_ref = srv
    url = f"http://127.0.0.1:{srv.server_address[1]}/?t={Handler.token}"
    print("Claude 全局设置已打开：", url)
    print("（如果浏览器没有自动打开，请手动复制上面的地址；设置完点“完成并关闭”，或按 Ctrl+C 退出）")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    print("已退出。")


def main():
    try:
        _main(sys.argv[1:])
    except RuntimeError as e:
        print("出错：", e, file=sys.stderr)
        sys.exit(1)


def _main(args):
    if "--hook" in args:
        hook_main(args[args.index("--hook") + 1] if len(args) > args.index("--hook") + 1 else "prompt")
    elif "--sync" in args:
        pull()
    elif "--apply" in args:
        pull() or seed()
        o = apply(load_opts())
        print("已应用：", json.dumps(o, ensure_ascii=False))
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
        serve(open_browser="--no-browser" not in args)


if __name__ == "__main__":
    main()
