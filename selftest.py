#!/usr/bin/env python3
"""Claude 全局设置工具 —— 自动化自测。

全部在临时目录里进行（临时 HOME、工具副本、独立的同步文件夹），不会碰你真实的 ~/.claude。
用法：python3 selftest.py
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WIN = os.name == "nt"
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✔ " if ok else "  ✘ ") + name + ("" if ok else f"  —— {detail}"))


def find_bash():
    if WIN:
        for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if os.path.exists(p):
                return p
    return shutil.which("bash")


BASH = find_bash()
ROOT = tempfile.mkdtemp(prefix="cgs-test-")
TOOLDIR = os.path.join(ROOT, "工具")
os.makedirs(TOOLDIR)
shutil.copy(os.path.join(HERE, "claude_global_setup.py"), TOOLDIR)
if os.path.isdir(os.path.join(HERE, "预设记忆")):
    shutil.copytree(os.path.join(HERE, "预设记忆"), os.path.join(TOOLDIR, "预设记忆"))
TOOL = os.path.join(TOOLDIR, "claude_global_setup.py")
PRESETS = sorted(os.path.basename(p) for p in glob.glob(os.path.join(TOOLDIR, "预设记忆", "*.md")))


def env_for(home):
    e = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if WIN:
        e["HOME"] = home.replace("\\", "/")
    return e


def run(home, *args):
    r = subprocess.run([sys.executable, TOOL, *args], env=env_for(home), capture_output=True, text=True,
                       encoding="utf-8")
    return r.returncode, r.stdout + r.stderr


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
    sh = os.path.join(ROOT, "hook.sh")
    with open(sh, "w", encoding="utf-8", newline="\n") as f:
        f.write(cmd)
    data = json.dumps(stdin_obj, ensure_ascii=ascii_json).encode("utf-8")
    r = subprocess.run([BASH, sh], input=data, env=env_for(home), capture_output=True)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def mem_names(home):
    return sorted(os.path.basename(p) for p in glob.glob(os.path.join(home, ".claude", "global-memory", "*.md")))


def newhome(name):
    h = os.path.join(ROOT, name)
    os.makedirs(h)
    return h


SIG = "Co-Authored-" + "By: Claude Opus <noreply@" + "anthropic.com>"
GEN = "Generated with [" + "Claude Code](https://claude.com/" + "claude-code)"

try:
    print(f"工具副本：{TOOL}\nbash：{BASH}\n")

    print("1. 全新安装（没有 ~/.claude）")
    A = newhome("homeA")
    code, out = run(A, "--apply")
    check("应用成功", code == 0, out)
    check("导入了全部预设记忆", mem_names(A) == PRESETS, mem_names(A))
    hk = our_hooks(A)
    check("装好 SessionStart / UserPromptSubmit / PreToolUse 钩子",
          {"SessionStart", "UserPromptSubmit", "PreToolUse"} <= set(hk), hk.keys())
    s = settings(A)
    check("关闭官方署名", s.get("attribution") == {"commit": "", "pr": ""} and s.get("includeCoAuthoredBy") is False)
    md = open(os.path.join(A, ".claude", "CLAUDE.md"), encoding="utf-8").read()
    check("CLAUDE.md 写入规则块", "claude-global-setup:begin" in md and "简体中文" in md)

    print("2. 钩子实际运行（bash）")
    if not BASH:
        check("找到 bash", False, "没有 bash（Windows 请安装 Git for Windows）")
    else:
        c, o, e = run_hook(A, hk["SessionStart"][0], {})
        check("会话开始注入全部记忆", all(f"===== {n} =====" in o for n in PRESETS), o[:200] + e[:200])
        c, o, e = run_hook(A, hk["UserPromptSubmit"][0], {})
        check("每轮提醒输出规则", "用户强制规则" in o and "简体中文" in o, o + e)
        attr = [h for h in hk["PreToolUse"] if "grep" in h][0]
        cases = [
            ("git commit 带署名 → 拦截", "git commit -m 'fix\n\n" + SIG + "'", 2),
            ("git -c 代理 commit 带署名 → 拦截", "git -c http.proxy=x commit -m '" + SIG + "'", 2),
            ("gh pr create 带署名 → 拦截", "gh pr create --body '" + GEN + "'", 2),
            ("普通 git commit → 放行", "git commit -m '修复：按钮'", 0),
            ("只是写文件提到署名 → 放行", "cat > a.md <<'EOF'\n" + SIG + "\nEOF", 0),
            ("git status → 放行", "git status && echo ok", 0),
        ]
        for name, cmd, want in cases:
            c, o, e = run_hook(A, attr, {"tool_input": {"command": cmd}})
            check(name, c == want, f"退出码 {c} {e}")

    print("3. 小小克中文通知拦截")
    conf = os.path.join(A, ".claude", "global-memory", ".config.json")
    o = json.load(open(conf, encoding="utf-8"))
    o["xiaoke"] = True
    json.dump(o, open(conf, "w", encoding="utf-8"))
    run(A, "--apply")
    xk = [h for h in our_hooks(A).get("PreToolUse", []) if "u4e00" in h]
    check("装好小小克拦截钩子", len(xk) == 1)
    if xk and BASH:
        for name, cmd, want, asc in [
            ("英文通知 → 拦截", 'uw-notify "Done" "ok"', 2, False),
            ("中文通知 → 放行", 'uw-notify "完成" "构建结束"', 0, False),
            ("中文被 \\u 转义 → 放行", 'uw-notify "完成" "ok"', 0, True),
            ("只是查看脚本 → 放行", "cat /usr/local/bin/uw-notify", 0, False),
        ]:
            c, out_, e = run_hook(A, xk[0], {"tool_input": {"command": cmd}}, asc)
            check(name, c == want, f"退出码 {c} {e}")
        c, out_, e = run_hook(A, xk[0], {"tool_input": {"command": 'uw-notify "Done" "ok"'}})
        check("拦截提示不乱码", "已拦截" in e, repr(e[:80]))

    print("4. 已有配置（带 BOM）不被破坏、重复应用、撤销")
    B = newhome("homeB")
    os.makedirs(os.path.join(B, ".claude"))
    with open(os.path.join(B, ".claude", "settings.json"), "w", encoding="utf-8-sig") as f:
        json.dump({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}, "hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "echo mine"}]}]}}, f)
    with open(os.path.join(B, ".claude", "CLAUDE.md"), "w", encoding="utf-8-sig") as f:
        f.write("我自己的规则\n")
    for _ in range(7):
        run(B, "--apply")
    s = settings(B)
    check("保留原有 env 与自定义钩子", s.get("env", {}).get("ANTHROPIC_BASE_URL") == "http://127.0.0.1:1"
          and any("echo mine" in h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]))
    hb = our_hooks(B)
    check("重复应用不产生重复钩子", all(len(v) == len(set(v)) for v in hb.values())
          and len(hb.get("SessionStart", [])) == 1 and len(hb.get("UserPromptSubmit", [])) == 1, hb)
    md = open(os.path.join(B, ".claude", "CLAUDE.md"), encoding="utf-8-sig").read()
    check("CLAUDE.md 只有一个规则块且保留原内容", md.count("claude-global-setup:begin") == 1 and "我自己的规则" in md)
    check("规则块追加在末尾，原有内容在前且不变", md.startswith("我自己的规则\n") and md.rstrip().endswith("claude-global-setup:end -->"),
          md[:80])
    check("备份最多保留 5 份", len(glob.glob(os.path.join(B, ".claude", "settings.json.bak-*"))) <= 5)
    # 多段落、含其他程序管理段的 CLAUDE.md：除本工具那一段外一个字都不能变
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
    md = open(os.path.join(B, ".claude", "CLAUDE.md"), encoding="utf-8-sig").read()
    check("撤销后没有本工具的钩子和设置", not our_hooks(B) and "attribution" not in s and "language" not in s)
    check("撤销后保留原有内容", "我自己的规则" in md and "claude-global-setup" not in md
          and s.get("env", {}).get("ANTHROPIC_BASE_URL"))

    print("5. 两台机器通过同步文件夹互通")
    C = newhome("homeC")
    run(C, "--apply")  # C 从同步文件夹拉到 A 的设置
    check("新机器先拉取另一端的记忆", mem_names(C) == mem_names(A), mem_names(C))
    def write_mem(home, name):
        time.sleep(1.5)  # 与上次同步拉开时间，模拟真实使用
        with open(os.path.join(home, ".claude", "global-memory", name), "w", encoding="utf-8") as f:
            f.write("---\nname: t\ndescription: \"t\"\nmetadata:\n  type: feedback\n---\n\n测试\n")

    write_mem(A, "新增测试.md")
    run(A, "--apply")
    check("本机新增的记忆在拉取合并时不丢失", "新增测试.md" in mem_names(A), mem_names(A))
    if BASH:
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
        # 小小克选项只属于本机：另一端关掉，不影响这一端
        cc = os.path.join(C, ".claude", "global-memory", ".config.json")
        oc = json.load(open(cc, encoding="utf-8"))
        oc["xiaoke"] = False
        json.dump(oc, open(cc, "w", encoding="utf-8"))
        run(C, "--apply")
        run_hook(A, our_hooks(A)["SessionStart"][0], {})
        check("小小克选项不跟随另一端", json.load(open(conf, encoding="utf-8"))["xiaoke"] is True
              and any("u4e00" in h for h in our_hooks(A).get("PreToolUse", [])))
    E = newhome("homeE")
    run(E, "--apply")
    check("新机器不会用预设覆盖另一端", mem_names(E) == mem_names(A) and "Claude直接写.md" in mem_names(E),
          mem_names(E))

    print("6. 新对话与进行中的对话都一定生效")
    if BASH:
        F, G = newhome("homeF"), newhome("homeG")  # 两台机器
        run(F, "--apply")
        run(G, "--apply")
        hf, hg = our_hooks(F), our_hooks(G)
        ss = lambda h, home, sid: run_hook(home, h["SessionStart"][0], {"session_id": sid})
        up = lambda h, home, sid: run_hook(home, h["UserPromptSubmit"][0], {"session_id": sid})
        # 新对话
        c, o, e = ss(hf, F, "new1")
        check("新对话：开始时注入全部记忆", all(f"===== {n} =====" in o for n in mem_names(F)), o[:200] + e)
        c, o, e = up(hf, F, "new1")
        check("新对话：第一条消息只带提醒、不重复注入", "用户强制规则" in o and "全局设置已更新" not in o, o[:200])
        # 装工具之前就开着的对话（从没见过这些内容）
        c, o, e = up(hf, F, "old1")
        check("早就开着的对话：下一条消息自动收到完整规则和记忆",
              "全局设置已更新" in o and "claude-global-setup:begin" in o
              and all(f"===== {n} =====" in o for n in mem_names(F)), o[:300])
        c, o, e = up(hf, F, "old1")
        check("早就开着的对话：之后的消息不再重复", "全局设置已更新" not in o and "用户强制规则" in o)
        # 另一台机器改了记忆和规则，这台机器上进行中的对话
        ss(hf, F, "live1")
        up(hf, F, "live1")
        write_mem(G, "另一台加的.md")
        og = json.load(open(os.path.join(G, ".claude", "global-memory", ".config.json"), encoding="utf-8"))
        og["no_attribution"] = False
        json.dump(og, open(os.path.join(G, ".claude", "global-memory", ".config.json"), "w", encoding="utf-8"))
        run(G, "--apply")
        c, o, e = up(our_hooks(F), F, "live1")
        check("进行中的对话：另一台的新记忆下一条消息就到",
              "全局设置已更新" in o and "===== 另一台加的.md =====" in o, o[:300])
        check("进行中的对话：另一台改的规则也同步过来", "Git 署名" not in o and "git 提交/PR" not in o, o[:300])
        c, o, e = up(our_hooks(F), F, "live1")
        check("进行中的对话：更新只补发一次", "全局设置已更新" not in o)
        # 本机直接改记忆（比如 Claude 写进 global-memory），本机进行中的其他对话也会更新
        write_mem(F, "本机刚加的.md")
        c, o, e = up(our_hooks(F), F, "live1")
        check("进行中的对话：本机刚加的记忆也会补发", "===== 本机刚加的.md =====" in o, o[:300])
        og["no_attribution"] = True
        json.dump(og, open(os.path.join(G, ".claude", "global-memory", ".config.json"), "w", encoding="utf-8"))
        run(G, "--apply")
        # 共享目录/工具文件夹不可用
        os.rename(TOOLDIR, TOOLDIR + "-离线")
        try:
            c, o, e = ss(our_hooks(F), F, "off1")
            check("工具文件夹不可用：新对话照样注入本机记忆", "===== 本机刚加的.md =====" in o, o[:200] + e)
            c, o, e = up(our_hooks(F), F, "off1")
            check("工具文件夹不可用：每轮提醒照样有", "用户强制规则" in o, o + e)
        finally:
            os.rename(TOOLDIR + "-离线", TOOLDIR)

    print("7. 设置页面接口")
    D = newhome("homeD")
    p = subprocess.Popen([sys.executable, TOOL, "--no-browser"], env=env_for(D), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    url = ""
    for _ in range(5):
        line = p.stdout.readline()
        m = re.search(r"http://127\.0\.0\.1:\d+/\?t=\S+", line)
        if m:
            url = m.group(0)
            break
    check("页面服务启动", bool(url))
    if url:
        base, token = url.split("/?t=")

        def req(path, body=None, tok=token):
            r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                       headers={"X-Token": tok, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read() or b"null") if path != "/" else None
            except urllib.error.HTTPError as e:
                return e.code, None

        check("首页可打开", req("/")[0] == 200)
        check("没有令牌被拒绝", req("/api/state", tok="x")[0] == 403)
        st, js = req("/api/state")
        check("读取状态", st == 200 and "memories" in js and "sync" in js)
        st, js = req("/api/memory", {"name": "页面测试", "description": "d", "type": "feedback", "body": "b"})
        check("新建记忆", st == 200 and js and js.get("file"))
        st, _ = req("/api/memory/delete", {"file": js.get("file") if js else ""})
        check("删除记忆", st == 200 and "页面测试.md" not in mem_names(D))
        st, js = req("/api/effective")
        check("读取当前生效的提示词", st == 200 and "claude_md" in js)
        st, _ = req("/api/apply", {"language": "简体中文", "remind": True, "no_attribution": True,
                                   "load_memory": True, "xiaoke": False})
        check("页面应用", st == 200 and our_hooks(D))
        req("/api/quit", {})
        try:
            p.wait(timeout=10)
            check("完成并关闭后进程退出", p.returncode == 0)
        except subprocess.TimeoutExpired:
            p.kill()
            check("完成并关闭后进程退出", False)
finally:
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n结果：通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
sys.exit(1 if FAIL else 0)
