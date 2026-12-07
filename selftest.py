#!/usr/bin/env python3
"""Claude 全局设置工具 —— 自动化自测。

全部在临时目录里进行（临时 HOME、工具副本、独立的同步文件夹、本地模拟的 GitHub），不会碰你真实的 ~/.claude。
用法：python3 selftest.py            （或 ClaudeGlobalSetup.exe --selftest）
"""
import glob
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

WIN = os.name == "nt"
PASS, FAIL = [], []
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✔ " if ok else "  ✘ ") + name + ("" if ok else f"  —— {detail}"))


def find_bash():
    if not WIN:
        return shutil.which("bash")
    cands = [os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", "")]
    git = shutil.which("git")
    if git:
        root = os.path.dirname(os.path.dirname(git))
        cands.append(os.path.join(root, "bin", "bash.exe"))
    cands += [r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def main(tool_src, presets):
    """tool_src：要测试的工具（claude_global_setup.py 或 ClaudeGlobalSetup.exe）；presets：内置预设记忆的文件名。"""
    PASS.clear()
    FAIL.clear()
    exe_mode = tool_src.lower().endswith(".exe")
    bash = find_bash()
    root = tempfile.mkdtemp(prefix="cgs-test-")
    tooldir = os.path.join(root, "工具")
    os.makedirs(tooldir)
    tool = os.path.join(tooldir, os.path.basename(tool_src))
    shutil.copy(tool_src, tool)
    if not exe_mode:  # 脚本版：selftest 也带上（--selftest 需要）
        here = os.path.dirname(os.path.abspath(tool_src))
        if os.path.exists(os.path.join(here, "selftest.py")):
            shutil.copy(os.path.join(here, "selftest.py"), tooldir)
    presets = sorted(presets)

    def cmd_for(t):
        return [t] if t.lower().endswith(".exe") else [sys.executable, t]

    def env_for(home, extra=None):
        e = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        e.pop("CGS_UPDATE_API", None)
        if WIN:
            e["HOME"] = home.replace("\\", "/")
        e.update(extra or {})
        return e

    def run(home, *args, t=None, extra=None):
        r = subprocess.run(cmd_for(t or tool) + list(args), env=env_for(home, extra), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", creationflags=NOWIN, timeout=300)
        return r.returncode, (r.stdout or "") + (r.stderr or "")

    def settings(home):
        with open(os.path.join(home, ".claude", "settings.json"), encoding="utf-8-sig") as f:
            return json.load(f)

    def our_hooks(home):
        out = {}
        for ev, gs in (settings(home).get("hooks") or {}).items():
            for g in gs:
                for h in g.get("hooks", []):
                    if "#claude-global-setup" in h.get("command", ""):
                        out.setdefault(ev, []).append(h["command"])
        return out

    def run_hook(home, cmd, stdin_obj, ascii_json=False):
        sh = os.path.join(root, "hook.sh")
        with open(sh, "w", encoding="utf-8", newline="\n") as f:
            f.write(cmd)
        data = json.dumps(stdin_obj, ensure_ascii=ascii_json).encode("utf-8")
        r = subprocess.run([bash, sh], input=data, env=env_for(home), capture_output=True, creationflags=NOWIN)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def mem_names(home):
        return sorted(os.path.basename(p) for p in glob.glob(os.path.join(home, ".claude", "global-memory", "*.md")))

    def newhome(name):
        h = os.path.join(root, name)
        os.makedirs(h)
        return h

    def write_mem(home, name):
        time.sleep(1.5)  # 与上次同步拉开时间，模拟真实使用
        with open(os.path.join(home, ".claude", "global-memory", name), "w", encoding="utf-8") as f:
            f.write("---\nname: t\ndescription: \"t\"\nmetadata:\n  type: feedback\n---\n\n测试\n")

    sig = "Co-Authored-" + "By: Claude Opus <noreply@" + "anthropic.com>"
    gen = "Generated with [" + "Claude Code](https://claude.com/" + "claude-code)"

    try:
        print(f"测试对象：{'exe' if exe_mode else '脚本'}版  {tool}\nbash：{bash}\n")

        print("1. 全新安装（没有 ~/.claude）")
        A = newhome("homeA")
        code, out = run(A, "--apply")
        check("应用成功", code == 0, out)
        conf = os.path.join(A, ".claude", "global-memory", ".config.json")
        opts = json.load(open(conf, encoding="utf-8"))
        check("首次设置使用指定的五项默认值",
              opts == {"language": "简体中文", "remind": True, "no_attribution": False,
                       "load_memory": True, "xiaoke": True}, opts)
        check("导入了全部内置预设记忆", mem_names(A) == presets, mem_names(A))
        hk = our_hooks(A)
        s = settings(A)
        check("默认不改署名设置、不安装署名钩子，也不导入禁止署名的记忆",
              "attribution" not in s and "includeCoAuthoredBy" not in s
              and not any("Co-Authored-By" in h for h in hk.get("PreToolUse", []))
              and "提交不加署名.md" not in mem_names(A))
        check("装好 SessionStart / UserPromptSubmit / PreToolUse 钩子",
              {"SessionStart", "UserPromptSubmit", "PreToolUse"} <= set(hk), hk.keys())
        check("钩子不依赖 Python", not any("python" in c.lower() for v in hk.values() for c in v
                                         if "--sync" not in c) and all(" -c " not in c for c in hk.get("PreToolUse", [])))
        opts["no_attribution"] = True
        with open(conf, "w", encoding="utf-8") as f:
            json.dump(opts, f)
        run(A, "--apply")
        hk, s = our_hooks(A), settings(A)
        check("主动开启后关闭官方署名", s.get("attribution") == {"commit": "", "pr": ""}
              and s.get("includeCoAuthoredBy") is False)
        md = open(os.path.join(A, ".claude", "CLAUDE.md"), encoding="utf-8").read()
        check("CLAUDE.md 写入规则块", "claude-global-setup:begin" in md and "简体中文" in md)

        print("2. 钩子实际运行（bash）")
        if not bash:
            check("找到 bash", False, "没有 bash（Windows 请安装 Git for Windows）")
        else:
            c, o, e = run_hook(A, hk["SessionStart"][0], {})
            check("会话开始注入全部记忆", all(f"===== {n} =====" in o for n in presets), o[:200] + e[:200])
            c, o, e = run_hook(A, hk["UserPromptSubmit"][0], {})
            check("每轮提醒输出规则", "用户强制规则" in o and "简体中文" in o, o + e)
            t0 = time.time()
            for _ in range(3):
                run_hook(A, hk["UserPromptSubmit"][0], {"session_id": "speed"})
            dt = (time.time() - t0) / 3
            check(f"每条消息钩子很快（平均 {dt:.2f} 秒，无需同步时不启动工具）", dt < 1.5, f"{dt:.2f}s")
            attr = [h for h in hk["PreToolUse"] if "Co-Authored-By" in h][0]
            cases = [
                ("git commit 带署名 → 拦截", "git commit -m 'fix\n\n" + sig + "'", 2),
                ("git -c 代理 commit 带署名 → 拦截", "git -c http.proxy=x commit -m '" + sig + "'", 2),
                ("gh pr create 带署名 → 拦截", "gh pr create --body '" + gen + "'", 2),
                ("普通 git commit → 放行", "git commit -m '修复：按钮'", 0),
                ("只是写文件提到署名 → 放行", "cat > a.md <<'EOF'\n" + sig + "\nEOF", 0),
                ("git status → 放行", "git status && echo ok", 0),
            ]
            for name, cmd, want in cases:
                c, o, e = run_hook(A, attr, {"tool_input": {"command": cmd}})
                check(name, c == want, f"退出码 {c} {e}")

        print("3. 小小克中文通知拦截")
        xk = [h for h in our_hooks(A).get("PreToolUse", []) if "uw-notify" in h]
        check("装好小小克拦截钩子", len(xk) == 1)
        if xk and bash:
            for name, cmd, want, asc in [
                ("英文通知 → 拦截", 'uw-notify "Done" "ok"', 2, False),
                ("中文通知 → 放行", 'uw-notify "完成" "构建结束"', 0, False),
                ("中文被 \\u 转义 → 放行", 'uw-notify "完成" "ok"', 0, True),
                ("只是查看脚本 → 放行", "cat /usr/local/bin/uw-notify", 0, False),
                ("英文通知但说明字段是中文 → 仍拦截", 'uw-notify "Done" "ok"', 2, "desc"),
            ]:
                ti = {"command": cmd}
                if asc == "desc":
                    ti["description"] = "发送中文说明"
                c, out_, e = run_hook(A, xk[0], {"tool_input": ti}, asc is True)
                check(name, c == want, f"退出码 {c} {e}")
            c, out_, e = run_hook(A, xk[0], {"tool_input": {"command": 'uw-notify "Done" "ok"'}})
            check("拦截提示不乱码", "已拦截" in e, repr(e[:80]))

        print("4. 已有配置（带 BOM）不被破坏、重复应用、撤销")
        B = newhome("homeB")
        os.makedirs(os.path.join(B, ".claude"))
        custom = {"type": "command", "command": 'echo "claude中文和记忆里的既有提示词"'}
        with open(os.path.join(B, ".claude", "settings.json"), "w", encoding="utf-8-sig") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}, "hooks": {"Stop": [
                {"hooks": [{"type": "command", "command": "echo mine"}]}], "SessionStart": [
                {"matcher": "startup", "hooks": [custom, {"type": "command", "command": "exit 0; #claude-global-setup"}]}]}}, f)
        bmd = os.path.join(B, ".claude", "CLAUDE.md")
        original_bytes = "\ufeff我自己的规则\r\n\r\n\r\n".encode("utf-8")
        with open(bmd, "wb") as f:
            f.write(original_bytes)
        for _ in range(7):
            run(B, "--apply")
        s = settings(B)
        check("保留原有 env 与自定义钩子", s.get("env", {}).get("ANTHROPIC_BASE_URL") == "http://127.0.0.1:1"
              and any("echo mine" in h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]))
        check("同组的自定义会话钩子原样保留",
              s["hooks"]["SessionStart"][0] == {"matcher": "startup", "hooks": [custom]})
        check("应用保留原有 BOM、CRLF 和末尾空行", open(bmd, "rb").read().startswith(original_bytes))
        hb = our_hooks(B)
        check("重复应用不产生重复钩子", all(len(v) == len(set(v)) for v in hb.values())
              and len(hb.get("SessionStart", [])) == 1 and len(hb.get("UserPromptSubmit", [])) == 1, hb)
        md = open(os.path.join(B, ".claude", "CLAUDE.md"), encoding="utf-8-sig").read()
        check("CLAUDE.md 只有一个规则块且保留原内容", md.count("claude-global-setup:begin") == 1 and "我自己的规则" in md)
        check("规则块追加在末尾，原有内容在前且不变",
              md.startswith("我自己的规则\n") and md.rstrip().endswith("claude-global-setup:end -->"), md[:80])
        check("备份最多保留 5 份", len(glob.glob(os.path.join(B, ".claude", "settings.json.bak-*"))) <= 5)
        H = newhome("homeH")
        os.makedirs(os.path.join(H, ".claude"))
        orig = ("# 我的规则\n\n- 第一条\n- 第二条\n\n<!-- other-tool:begin -->\n别的程序写的\n<!-- other-tool:end -->\n\n"
                "## 结尾段\n最后一行")
        with open(os.path.join(H, ".claude", "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write(orig)
        for _ in range(3):
            run(H, "--apply")
        mh = open(os.path.join(H, ".claude", "CLAUDE.md"), encoding="utf-8").read()
        check("多次应用后原有内容原样保留在前面", mh.startswith(orig) and mh.count("claude-global-setup:begin") == 1, mh[:120])
        run(H, "--uninstall")
        mh = open(os.path.join(H, ".claude", "CLAUDE.md"), encoding="utf-8").read()
        check("撤销后 CLAUDE.md 恢复成原样", mh.rstrip("\n") == orig, repr(mh[-60:]))
        code, out = run(B, "--uninstall")
        s = settings(B)
        check("撤销后文件逐字节恢复且保留自定义钩子", open(bmd, "rb").read() == original_bytes
              and s["hooks"]["SessionStart"][0]["hooks"] == [custom])
        md = open(os.path.join(B, ".claude", "CLAUDE.md"), encoding="utf-8-sig").read()
        check("撤销后没有本工具的钩子和设置", not our_hooks(B) and "attribution" not in s and "language" not in s)
        check("撤销后保留原有内容", "我自己的规则" in md and "claude-global-setup" not in md
              and s.get("env", {}).get("ANTHROPIC_BASE_URL"))

        print("5. 两台机器通过同步文件夹互通")
        C = newhome("homeC")
        run(C, "--apply")  # C 从同步文件夹拉到 A 的设置
        check("新机器先拉取另一端的记忆", mem_names(C) == mem_names(A), mem_names(C))
        write_mem(A, "新增测试.md")
        run(A, "--apply")
        check("本机新增的记忆在拉取合并时不丢失", "新增测试.md" in mem_names(A), mem_names(A))
        if bash:
            c, o, e = run_hook(C, our_hooks(C)["SessionStart"][0], {})
            check("另一端会话开始时自动拉取并当次注入", "===== 新增测试.md =====" in o, o[-300:] + e)
            write_mem(C, "Claude直接写.md")  # 模拟 Claude 直接写进 global-memory，没经过工具
            run_hook(C, our_hooks(C)["SessionStart"][0], {})
            run_hook(A, our_hooks(A)["SessionStart"][0], {})
            check("直接写入的记忆也会同步到另一端", "Claude直接写.md" in mem_names(A), mem_names(A))
            time.sleep(1.5)
            os.remove(os.path.join(A, ".claude", "global-memory", "新增测试.md"))
            run_hook(A, our_hooks(A)["SessionStart"][0], {})
            run_hook(C, our_hooks(C)["SessionStart"][0], {})
            check("删除也会同步到另一端", "新增测试.md" not in mem_names(C), mem_names(C))
            check("被删的记忆在另一端有备份",
                  bool(glob.glob(os.path.join(C, ".claude", "global-memory-backup", "*", "新增测试.md"))))
            write_mem(A, "进行中对话同步.md")
            run(A, "--apply")
            c, o, e = run_hook(C, our_hooks(C)["UserPromptSubmit"][0], {})
            check("进行中的对话发下一条消息时就同步到另一端的改动",
                  "进行中对话同步.md" in mem_names(C) and "用户强制规则" in o, mem_names(C))
            cc = os.path.join(C, ".claude", "global-memory", ".config.json")
            oc = json.load(open(cc, encoding="utf-8"))
            oc["xiaoke"] = False
            json.dump(oc, open(cc, "w", encoding="utf-8"))
            run(C, "--apply")
            run_hook(A, our_hooks(A)["SessionStart"][0], {})
            check("小小克选项不跟随另一端", json.load(open(conf, encoding="utf-8"))["xiaoke"] is True
                  and any("uw-notify" in h for h in our_hooks(A).get("PreToolUse", [])))
        E = newhome("homeE")
        run(E, "--apply")
        econf = os.path.join(E, ".claude", "global-memory", ".config.json")
        check("新接入的设备也使用本机默认的小小克选项", json.load(open(econf, encoding="utf-8"))["xiaoke"] is True)
        check("新机器不会用预设覆盖另一端", mem_names(E) == mem_names(A) and "Claude直接写.md" in mem_names(E),
              mem_names(E))

        print("6. 新对话与进行中的对话都一定生效")
        if bash:
            F, G = newhome("homeF"), newhome("homeG")
            run(F, "--apply")
            run(G, "--apply")
            hf = our_hooks(F)
            ss = lambda h, home, sid: run_hook(home, h["SessionStart"][0], {"session_id": sid})
            up = lambda h, home, sid: run_hook(home, h["UserPromptSubmit"][0], {"session_id": sid})
            c, o, e = ss(hf, F, "new1")
            check("新对话：开始时注入全部记忆", all(f"===== {n} =====" in o for n in mem_names(F)), o[:200] + e)
            c, o, e = up(hf, F, "new1")
            check("新对话：第一条消息只带提醒、不重复注入", "用户强制规则" in o and "全局设置已更新" not in o, o[:200])
            c, o, e = up(hf, F, "old1")
            check("早就开着的对话：下一条消息自动收到完整规则和记忆",
                  "全局设置已更新" in o and "claude-global-setup:begin" in o
                  and all(f"===== {n} =====" in o for n in mem_names(F)), o[:300])
            c, o, e = up(hf, F, "old1")
            check("早就开着的对话：之后的消息不再重复", "全局设置已更新" not in o and "用户强制规则" in o)
            ss(hf, F, "live1")
            up(hf, F, "live1")
            write_mem(G, "另一台加的.md")
            gconf = os.path.join(G, ".claude", "global-memory", ".config.json")
            og = json.load(open(gconf, encoding="utf-8"))
            og["no_attribution"] = False
            json.dump(og, open(gconf, "w", encoding="utf-8"))
            run(G, "--apply")
            c, o, e = up(our_hooks(F), F, "live1")
            check("进行中的对话：另一台的新记忆下一条消息就到",
                  "全局设置已更新" in o and "===== 另一台加的.md =====" in o, o[:300])
            check("进行中的对话：另一台改的规则也同步过来", "Git 署名" not in o and "git 提交/PR" not in o, o[:300])
            c, o, e = up(our_hooks(F), F, "live1")
            check("进行中的对话：更新只补发一次", "全局设置已更新" not in o)
            write_mem(F, "本机刚加的.md")
            c, o, e = up(our_hooks(F), F, "live1")
            check("进行中的对话：本机刚加的记忆也会补发", "===== 本机刚加的.md =====" in o, o[:300])
            og["no_attribution"] = True
            json.dump(og, open(gconf, "w", encoding="utf-8"))
            run(G, "--apply")
            os.rename(tooldir, tooldir + "-离线")
            try:
                c, o, e = ss(our_hooks(F), F, "off1")
                check("工具文件夹不可用：新对话照样注入本机记忆", "===== 本机刚加的.md =====" in o, o[:200] + e)
                c, o, e = up(our_hooks(F), F, "off1")
                check("工具文件夹不可用：每轮提醒照样有", "用户强制规则" in o, o + e)
            finally:
                os.rename(tooldir + "-离线", tooldir)

        print("7. 应用后自动验证真实安装")
        code, out = run(F if bash else A, "--verify")
        check("验证全部通过", code == 0, out[-400:])
        check("验证结束后不留下临时对话记录",
              not glob.glob(os.path.join(F if bash else A, ".claude", "global-memory", ".sessions", "cgs-verify-*")))

        print("8. 设置页面接口")
        D = newhome("homeD")
        page_dir = os.path.join(root, "页面工具")
        os.makedirs(page_dir)
        page_tool = shutil.copy(tool, page_dir)
        os.makedirs(os.path.join(D, ".claude"))
        original_prompt = "# 用户原有全局提示词\r\n\r\n保留我的工作流。\r\n"
        with open(os.path.join(D, ".claude", "CLAUDE.md"), "w", encoding="utf-8", newline="") as f:
            f.write(original_prompt)
        urlfile = os.path.join(root, "url.txt")
        p = subprocess.Popen(cmd_for(page_tool) + ["--no-browser"], env=env_for(D, {"CGS_URL_FILE": urlfile}),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NOWIN)
        url = ""
        for _ in range(100):
            if os.path.exists(urlfile) and open(urlfile, encoding="utf-8").read().strip():
                url = open(urlfile, encoding="utf-8").read().strip()
                break
            time.sleep(0.2)
        check("页面服务启动", bool(url))
        if url:
            base, token = url.split("/?t=")

            def req(path, body=None, tok=token, timeout=30):
                r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                           headers={"X-Token": tok, "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(r, timeout=timeout) as resp:
                        raw = resp.read()
                        return resp.status, (json.loads(raw or b"null") if path != "/" else raw.decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, None

            st, html = req("/")
            check("首页可打开", st == 200 and "<html" in (html or ""))
            check("没有令牌被拒绝", req("/api/state", tok="x")[0] == 403)
            check("Ubuntu SSH 状态接口需要令牌", req("/api/workspace-status", tok="x")[0] == 403)
            st, ssh_state = req("/api/workspace-status")
            check("隔离环境没有 Ubuntu Workspace 配置时不连接", st == 200 and ssh_state.get("status") == "unavailable")
            st, js = req("/api/state")
            check("读取状态", st == 200 and "memories" in js and "sync" in js and js.get("version"))
            local_key = (js or {}).get("environment")
            peer_key = "windows" if local_key == "ubuntu" else "ubuntu"
            peer_file = os.path.join(page_dir, "同步数据", f"{peer_key}-status.json")
            check("对端无上报时状态未知", (js or {}).get("peer_environments") == (
                {peer_key: None} if local_key else {"windows": None, "ubuntu": None}))
            peer = {"host": "测试工作空间", "reported_at": time.time(), "phase": "outdated",
                    "language": "繁體中文", "no_attribution": False, "load_memory": True,
                    "remind": False, "memories": 17, "synced": 0, "tool_version": "1.2.0"}
            os.makedirs(os.path.dirname(peer_file), exist_ok=True)
            with open(peer_file, "w", encoding="utf-8") as f:
                json.dump(peer, f, ensure_ascii=False)
            st, js = req("/api/memory", {"name": "页面测试", "description": "d", "type": "feedback", "body": "b"})
            check("新建记忆", st == 200 and js and js.get("file"))
            st, _ = req("/api/memory/delete", {"file": js.get("file") if js else ""})
            check("删除记忆", st == 200 and "页面测试.md" not in mem_names(D))
            st, js = req("/api/effective")
            check("尚未注入时预览保留完整原有提示词", st == 200 and js["full_prompt"] == original_prompt
                  and not js["session"] and not js["reminder"])
            st, js = req("/api/apply", {"language": "简体中文", "remind": True, "no_attribution": True,
                                        "load_memory": True, "xiaoke": False}, timeout=120)
            checks = (js or {}).get("checks") or []
            check("页面应用并返回验证结果", st == 200 and our_hooks(D) and checks, js)
            st, preview = req("/api/effective")
            check("完整预览汇总原提示词、工具规则、开场记忆和首轮提醒", st == 200
                  and preview["claude_md"].startswith(original_prompt)
                  and "遇到冲突时，以已有提示词为准" in preview["claude_md"]
                  and all(preview[k] for k in ("claude_md", "session", "reminder"))
                  and preview["full_prompt"] == "\n\n".join(preview[k] for k in ("claude_md", "session", "reminder")))
            if bash:
                hooks = our_hooks(D)
                sid = {"session_id": "preview-proof"}
                start_code, start_text, _ = run_hook(D, hooks["SessionStart"][0], sid)
                submit_code, submit_text, _ = run_hook(D, hooks["UserPromptSubmit"][0], sid)
                check("开场记忆和首轮提醒预览与实际钩子输出一致", start_code == submit_code == 0
                      and start_text == preview["session"] and submit_text == preview["reminder"])
            st, overview = req("/api/state")
            local = (overview or {}).get("local_environment", {})
            version = (overview or {}).get("sync", {}).get("version")
            check("总览读取本机和对端各自的状态", st == 200 and local.get("phase") == "applied"
                  and local.get("language") == "简体中文" and local.get("synced") == version
                  and overview["peer_environments"].get(peer_key) == peer)
            with open(peer_file, "w", encoding="utf-8") as f:
                f.write('{"memories":17}')
            st, overview = req("/api/state")
            check("不完整的对端记录不影响本机状态", st == 200 and overview["local_environment"]["phase"] == "applied"
                  and overview["peer_environments"].get(peer_key) is None)
            os.remove(peer_file)
            if bash:
                check("页面应用后的验证全部通过", checks and all(c["ok"] for c in checks),
                      [c for c in checks if not c["ok"]])
            req("/api/quit", {})
            try:
                p.wait(timeout=15)
                check("完成并关闭后进程退出", p.returncode == 0)
            except subprocess.TimeoutExpired:
                p.kill()
                check("完成并关闭后进程退出", False)
        else:
            p.kill()

        print("9. 自动更新（本地模拟 GitHub Release）")
        upd_dir = os.path.join(root, "更新测试")
        os.makedirs(upd_dir)
        ut = os.path.join(upd_dir, os.path.basename(tool))
        shutil.copy(tool, ut)
        if exe_mode:
            new_bytes = open(tool, "rb").read()  # exe 改不了版本号：用同一个文件验证下载、校验、替换流程
        else:
            src = open(tool, encoding="utf-8").read()
            new_bytes = re.sub(r'__version__ = "[^"]*"', '__version__ = "9.9.9"', src, count=1).encode("utf-8")
        asset_name = "ClaudeGlobalSetup.exe" if exe_mode else "claude_global_setup.py"
        good = hashlib.sha256(new_bytes).hexdigest()

        class FakeGitHub(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                port = self.server.server_address[1]
                if self.path == "/latest.json":  # 发布清单格式
                    body = json.dumps({"version": "9.9.9", "notes": "清单里的更新说明", "assets": {asset_name: {
                        "url": f"http://127.0.0.1:{port}/asset", "size": len(new_bytes), "sha256": good}}}).encode()
                elif self.path in ("/good.json", "/bad.json"):
                    d = good if self.path == "/good.json" else "0" * 64
                    body = json.dumps({"tag_name": "v9.9.9", "body": "测试版本", "html_url": "http://x",
                                       "assets": [{"name": asset_name, "size": len(new_bytes), "digest": "sha256:" + d,
                                                   "browser_download_url": f"http://127.0.0.1:{port}/asset"}]}).encode()
                elif self.path == "/asset":
                    body = new_bytes
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        gh = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            U = newhome("homeU")
            code, out = run(U, "--check-update", t=ut, extra={"CGS_UPDATE_API": gh + "/good.json"})
            check("检查到新版本", code == 0 and '"newer": true' in out, out[-300:])
            before = open(ut, "rb").read()
            code, out = run(U, "--update", "--no-restart", t=ut, extra={"CGS_UPDATE_API": gh + "/bad.json"})
            check("SHA-256 不符时拒绝更新、原文件不动", code != 0 and "校验失败" in out and open(ut, "rb").read() == before,
                  out[-300:])
            code, out = run(U, "--update", "--no-restart", t=ut, extra={"CGS_UPDATE_API": gh + "/good.json"})
            check("下载、校验并替换自身" + ("（运行中的 exe 改名后替换）" if exe_mode else ""),
                  code == 0 and open(ut, "rb").read() == new_bytes and glob.glob(glob.escape(ut) + ".old*"), out[-300:])
            code, out = run(U, "--version", t=ut)
            check("新版本可以正常运行", code == 0 and (exe_mode or "9.9.9" in out), out)
            check("下次启动自动清理旧版本文件", not glob.glob(glob.escape(ut) + ".old*"))
            ut2 = os.path.join(upd_dir, "清单更新", os.path.basename(tool))  # 还没更新过的新副本
            os.makedirs(os.path.dirname(ut2))
            shutil.copy(tool, ut2)
            code, out = run(U, "--check-update", t=ut2, extra={"CGS_UPDATE_MANIFEST": gh + "/latest.json"})
            check("读发布清单检查到新版本（不走 GitHub 接口）", code == 0 and '"newer": true' in out and "清单里的更新说明" in out,
                  out[-300:])
            code, out = run(U, "--check-update", t=ut2, extra={"CGS_UPDATE_MANIFEST": gh + "/nothing.json",
                                                               "CGS_UPDATE_API": gh + "/good.json"})
            check("没有清单时退回 GitHub 接口", code == 0 and '"newer": true' in out, out[-300:])
            code, out = run(U, "--update", "--no-restart", t=ut2, extra={"CGS_UPDATE_MANIFEST": gh + "/latest.json"})
            check("按清单下载、校验并替换", code == 0 and open(ut2, "rb").read() == new_bytes, out[-300:])
            code, out = run(U, "--check-update", t=ut, extra={"CGS_UPDATE_API": "http://127.0.0.1:9/none"})
            check("连不上 GitHub 时给出提示、不报错", code == 0 and '"ok": false' in out, out[-200:])
        finally:
            srv.shutdown()
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n结果：通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    return not FAIL


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    import claude_global_setup as T  # noqa: E402  只为取内置预设记忆的文件名
    sys.exit(0 if main(os.path.join(here, "claude_global_setup.py"), sorted(T.BUILTIN_PRESETS)) else 1)
