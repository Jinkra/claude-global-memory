#!/usr/bin/env python3
"""在 Windows 上打包单个 exe：python build.py

在项目旁边建一个独立的虚拟环境（.venv-build），在里面安装打包依赖和 Windows 运行依赖。
输出：dist/ClaudeGlobalSetup.exe（无控制台窗口、内置 Python，用户点开即用）。
"""
import os
import subprocess
import sys
import venv

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".venv-build")
PY = os.path.join(VENV, "Scripts" if os.name == "nt" else "bin", "python.exe" if os.name == "nt" else "python")

if not os.path.exists(PY):
    print("创建打包用虚拟环境 …")
    venv.create(VENV, with_pip=True)
print("安装 / 检查 PyInstaller、pywebview 和 Paramiko …")
subprocess.check_call([PY, "-m", "pip", "install", "--disable-pip-version-check", "-q",
                       "pyinstaller", "pywebview", "paramiko"])
print("打包 …")
subprocess.check_call([
    PY, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", "ClaudeGlobalSetup", "--hidden-import", "selftest",
    "--icon", os.path.join(HERE, "assets", "icon.ico"),
    "--distpath", os.path.join(HERE, "dist"), "--workpath", os.path.join(HERE, "build"),
    "--specpath", os.path.join(HERE, "build"),
    os.path.join(HERE, "claude_global_setup.py"),
])
out = os.path.join(HERE, "dist", "ClaudeGlobalSetup.exe" if os.name == "nt" else "ClaudeGlobalSetup")
print("完成：", out, f"{os.path.getsize(out) / 1e6:.1f} MB")

# 发布清单 latest.json：随 Release 一起上传，工具检查更新时读它（不受 GitHub 接口访问次数限制）
import hashlib, json, re  # noqa: E402
src = os.path.join(HERE, "claude_global_setup.py")
ver = re.search(r'__version__ = "([^"]+)"', open(src, encoding="utf-8").read()).group(1)
repo = "Jinkra/claude-global-memory"
notes_file = os.path.join(HERE, "RELEASE_NOTES.md")
manifest = {"version": ver, "url": f"https://github.com/{repo}/releases/tag/v{ver}",
            "notes": open(notes_file, encoding="utf-8").read() if os.path.exists(notes_file) else "", "assets": {}}
for path in (out, src):
    data = open(path, "rb").read()
    name = os.path.basename(path)
    manifest["assets"][name] = {"url": f"https://github.com/{repo}/releases/download/v{ver}/{name}",
                                "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
with open(os.path.join(HERE, "dist", "latest.json"), "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=2)
print("清单：", os.path.join(HERE, "dist", "latest.json"), "版本", ver)
