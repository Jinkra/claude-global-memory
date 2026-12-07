## Claude 全局设置工具 v1.1.0

### 新功能
- **单个 exe**：Windows 下载 `ClaudeGlobalSetup.exe` 双击即用，内置运行环境，不用装 Python
- **自动更新**：打开时检查新版本，一键下载、校验 SHA-256、替换并重新打开
- **全新界面**：第一次使用是三步向导（选择规则 → 检查全局记忆 → 应用并验证），之后是左侧导航的控制面板
- **应用时自动验证**：直接运行刚装好的钩子逐项检查，用动画展示结果
- **小金同学 LOGO**

### 改进
- 钩子改为纯 bash，不再依赖 Python；平时每条消息不启动任何外部程序（Windows 上从约 0.67 秒降到约 0.28 秒，主要是 Git Bash 本身的启动时间）
- 删除记忆、Claude 直接写入的记忆也能可靠同步到另一端
- 更新检查优先读发布清单 `latest.json`，不受 GitHub 接口访问次数限制
- 修复 Windows 上输出被重定向时因 GBK 编码导致的崩溃

### 下载
- Windows：`ClaudeGlobalSetup.exe`
- macOS / Linux / 虚拟机：`claude_global_setup.py`（`python3 claude_global_setup.py`）

自测 71 项在 Linux 与 Windows（exe 版、脚本版）上全部通过；macOS 未实测。
