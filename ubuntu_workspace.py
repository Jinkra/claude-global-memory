"""通过 Ubuntu Workspace 已保存的 SSH 连接读取客体状态。"""
import base64
import ctypes
import hashlib
import hmac
import json
import math
import os
import shlex
import time
from ctypes import wintypes
from pathlib import Path


STATUS_PROBE = r"""
import json, math, os, platform
from pathlib import Path

root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or (Path.home() / '.claude')).expanduser()
memdir = root / 'global-memory'

def read_object(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError('Expected a configuration object')
    return data

settings = read_object(root / 'settings.json')
opts = read_object(memdir / '.config.json')
owned_hooks = set()
for event, groups in (settings.get('hooks') or {}).items():
    if any(str(hook.get('command', '')).rstrip().endswith(' #claude-global-setup')
           for group in groups for hook in group.get('hooks', [])):
        owned_hooks.add(event)
memories = sum(path.is_file() and not path.name.startswith('.') for path in memdir.glob('*.md'))
has_claude = (root / 'settings.json').is_file() or (root / 'CLAUDE.md').is_file() or bool(memories)
attribution = settings.get('attribution')
no_attribution = None
if settings.get('includeCoAuthoredBy') is False or (isinstance(attribution, dict) and
        attribution.get('commit') == '' and attribution.get('pr') == ''):
    no_attribution = True
elif 'includeCoAuthoredBy' in settings or isinstance(attribution, dict):
    no_attribution = False
try:
    revision = float((memdir / '.synced').read_text(encoding='utf-8-sig'))
except (FileNotFoundError, ValueError):
    revision = 0

print(json.dumps({
    'host': platform.node() + ' / ' + platform.system(),
    'phase': 'applied' if owned_hooks else 'existing' if has_claude else 'pending',
    'language': settings.get('language') if isinstance(settings.get('language'), str) else None,
    'no_attribution': no_attribution,
    'memories': memories,
    'load_memory': opts.get('load_memory') if 'SessionStart' in owned_hooks else None,
    'remind': ((memdir / '.render' / 'reminder.txt').is_file() and bool(opts.get('remind')))
              if 'UserPromptSubmit' in owned_hooks else None,
    'synced': revision if math.isfinite(revision) else 0,
}))
"""


class WorkspaceError(Exception):
    pass


class Credential(ctypes.Structure):
    _fields_ = [("flags", wintypes.DWORD), ("type", wintypes.DWORD), ("target", wintypes.LPWSTR),
                ("comment", wintypes.LPWSTR), ("updated", wintypes.FILETIME), ("size", wintypes.DWORD),
                ("data", ctypes.c_void_p)]


def read_password(target):
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(Credential)))
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = (ctypes.c_void_p,)
    advapi.CredFree.restype = None
    ptr = ctypes.POINTER(Credential)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(ptr)):  # CRED_TYPE_GENERIC
        raise WorkspaceError("无法读取 Ubuntu Workspace 的已有登录凭据。")
    try:
        blob = ctypes.string_at(ptr.contents.data, ptr.contents.size)
        return blob.decode("utf-16-le" if b"\0" in blob else "utf-8").rstrip("\0")
    finally:
        advapi.CredFree(ptr)


def workspace_config(home):
    index = Path(home) / "AppData" / "Local" / "UbuntuWorkspaceOpen" / "environments.json"
    try:
        paths = json.loads(index.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    if not isinstance(paths, list):
        raise WorkspaceError("无法识别 Ubuntu Workspace 的连接配置。")
    workspaces = [Path(p) for p in paths if isinstance(p, str) and p.lower().endswith(".uw") and Path(p).is_file()]
    if not workspaces:
        return None
    if len(workspaces) != 1:
        raise WorkspaceError("找到多个 Ubuntu 工作区，无法确定要读取哪一个。")
    config = json.loads(workspaces[0].read_text(encoding="utf-8-sig"))["environment"]
    return workspaces[0], config


def query_status(workspace_file, config):
    import paramiko

    guest = config["guest"]
    pin = guest["host_key_sha256"].rstrip("=")
    if not pin.startswith("SHA256:"):
        raise WorkspaceError("此工作区没有保存 SSH 主机指纹。")

    class WorkspaceHostKey(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")
            if not hmac.compare_digest(pin, "SHA256:" + digest):
                raise WorkspaceError("Ubuntu 主机指纹与工作区记录不一致。")

    identity = guest.get("key_path")
    credentials = {}
    if identity:
        key_file = workspace_file.parent / Path(identity).expanduser()
        credentials["key_filename"] = str(key_file)
    elif guest.get("password_ref"):
        target = f"uw-workspace/guest/{config['workspace_id']}"
        if guest["password_ref"] != "windows-credential-manager:" + target:
            raise WorkspaceError("无法识别该工作区的凭据引用。")
        credentials["password"] = read_password(target)
    else:
        raise WorkspaceError("此工作区没有可用的 SSH 登录凭据。")

    try:
        with paramiko.SSHClient() as client:
            client.set_missing_host_key_policy(WorkspaceHostKey())
            client.connect(guest["host"], port=int(guest["port"]), username=guest["username"], **credentials,
                           look_for_keys=False, allow_agent=False, timeout=4, banner_timeout=4, auth_timeout=4)
            _, output, _ = client.exec_command("python3 -I -B -c " + shlex.quote(STATUS_PROBE), timeout=5)
            raw = output.read(8193)
            if len(raw) > 8192 or output.channel.recv_exit_status() != 0:
                raise WorkspaceError("通过 SSH 读取 Ubuntu 上的 Claude 配置失败。")
    except paramiko.SSHException as exc:
        raise WorkspaceError("SSH 登录失败，请检查 Ubuntu Workspace 当前的连接。") from exc
    snapshot = json.loads(raw)
    if (not isinstance(snapshot, dict) or snapshot.get("phase") not in ("applied", "existing", "pending")
            or not isinstance(snapshot.get("host"), str) or type(snapshot.get("memories")) is not int
            or type(snapshot.get("synced")) not in (int, float) or not math.isfinite(snapshot["synced"])
            or type(snapshot.get("language")) not in (str, type(None))
            or any(type(snapshot.get(key)) not in (bool, type(None))
                   for key in ("load_memory", "remind", "no_attribution"))):
        raise WorkspaceError("Ubuntu 返回了无法识别的 Claude 状态。")
    snapshot["reported_at"] = time.time()
    return snapshot


def workspace_status(home):
    if os.name != "nt":
        return {"status": "unavailable"}
    try:
        config = workspace_config(home)
        if config is None:
            return {"status": "unavailable", "detail": "本机没有可用的 Ubuntu Workspace SSH 配置。"}
        return {"status": "ok", "snapshot": query_status(*config)}
    except ImportError:
        return {"status": "error", "detail": "此版本缺少 SSH 组件。"}
    except WorkspaceError as exc:
        return {"status": "error", "detail": str(exc)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {"status": "error", "detail": "无法读取 Ubuntu 状态，请检查 Ubuntu Workspace 是否已连接。"}
