# VPS Desk — 在 Mac 上使用自己 VPS 上的 Claude Code 和 Antigravity

[Русский](README.md) · [English](README.en.md) · [Español](README.es.md) · [简体中文](README.zh-CN.md)

VPS Desk 是一款 macOS 应用，让你在自己的 Ubuntu VPS 上运行 AI 编程智能体。在 Mac 上选好文件，在聊天中描述任务，再逐段审阅和应用修改。如果你刚开始尝试用自然语言编程（vibe coding），可以先从一句“修好这个测试”开始，看看智能体具体改了哪几行。熟悉命令行的开发者也可以在同一项目中打开智能体的 CLI。

假设你有两个文件还没提交。可以通过 SSH 把它们发送到当前聊天的工作副本，让智能体修复测试，再把需要的那一处修改应用到 Mac。整个过程无需先提交代码，也无需授予智能体 GitHub 访问权限。

## 下载应用

[下载适用于 Apple 芯片和 Intel 处理器的 ZIP 压缩包](https://github.com/Dinar987/VPSDesk/releases/latest/download/VPSDesk-macOS-universal.zip)。解压后，将 **VPS Desk.app** 移到“应用程序”文件夹。如果是更新，请按 **⌘Q** 退出旧版，再重新打开应用。校验值见[发布页面](https://github.com/Dinar987/VPSDesk/releases/latest)。

它没有 Developer ID 签名，也未经 Apple 公证，因此 Gatekeeper 可能会阻止首次启动。

## VPS Desk、SSH 终端和 SSHFS 挂载目录怎么选？

| 工作方式 | 文件如何读写 | 适用场景 |
| --- | --- | --- |
| SSH 终端 | 登录 VPS，在远程目录中运行 CLI。用 Git 或 diff 比较版本，自行决定如何传回修改。 | 服务器已经配置好，使用命令行和自己的脚本就能完成任务。 |
| SSHFS 挂载目录 | 通过 SFTP 将 VPS 目录挂载到 Mac。在挂载目录中保存文件就会修改服务器上的文件。 | 希望用熟悉的编辑器直接编辑远程文件。[SSHFS 工作原理](https://github.com/libfuse/sshfs) |
| VPS Desk | 向导配置服务器。你为聊天选择文件，智能体修改工作副本，你查看差异，再按文件或按片段将修改应用到 Mac。 | 希望在同一应用中使用聊天和终端，并决定哪些改动进入本地项目。 |

如果经常在 Mac 编辑器和远程智能体之间切换，可以为当前聊天开启**自动发送到 VPS**。应用打开时会发送已保存的修改和符合筛选条件的新源文件。你可以使用聊天的临时副本，也可以连接 VPS 持久目录中已有的 Git 仓库。连接后，智能体可以访问该目录的全部内容。智能体的修改经你审阅确认后才会应用到 Mac。

## MCP 工具如何通过你的 Mac 调用？

在聊天中打开 **MCP**（模型上下文协议，Model Context Protocol），为当前任务选择智能体可用的工具。Mac 上的 VPS Desk 通过 SSH 从 VPS 获取智能体的请求，检查权限，并在需要确认时显示调用参数。随后它调用本地 MCP 服务器，将结果返回给智能体。调用期间请保持应用打开。

MCP 连接配置和凭据保存在 Mac 上。你可以决定智能体能看到哪些工具。返回哪些数据则由你的 MCP 服务器决定。请将其配置为只返回相关日志行，并在结果发往 VPS 前移除令牌和个人信息。排查故障时，还可以在日志标签页为单个服务单独授予一小时的日志读取权限，并可提前撤销授权。

## 使用条件

- 一台运行 macOS 12 或更高版本的 Mac，支持 Apple 芯片和 Intel 处理器。
- 一台专用 VPS，运行 Ubuntu Server 24.04 或 26.04 LTS，使用 systemd。首次通过 SSH 连接时，需要以 root 或拥有 sudo 权限的用户身份登录。设置向导按一台 VPS 由一人使用的场景设计。每个聊天都有独立的工作目录，但智能体进程共用一个系统账户。
- 你要使用的智能体服务的账户。如果需要打开远程桌面并在其中登录账户，请在 Mac 上安装 TigerVNC Viewer。

## 首次使用与 VPS 自动配置

向导会在你的 Ubuntu 专用 VPS 上安装 Claude Code 和 Antigravity，并配置 SSH 密钥登录。你可以在**设置 → 语言**中选择简体中文、英语或俄语。如果所选文件含有疑似密钥或令牌的文本，应用会列出相关文件。请仅勾选你愿意发送给智能体的文件。

1. 打开 **设置**，输入 VPS 地址，然后点击 **检查 SSH**。将显示的主机密钥指纹与托管服务商控制台中的指纹进行比对。请保留该控制台的访问权限，以便在需要时恢复访问。向导会启用 UFW 防火墙，禁止通过 SSH 以 root 身份登录，并关闭 SSH 密码认证。
2. 点击 **配置服务器**。安装完成后，从 **智能体用量限额**登录智能体账户。
3. 点击 **新建项目**，选择文件夹并勾选要发送的文件，然后在聊天窗口中发送任务。即使关闭应用，已启动的任务也会继续在 VPS 上运行，直到需要你的回复或 Mac 上的数据。
4. 点击 **检查更改**，勾选想保留的部分，然后点击 **应用到 Mac**。如果你在此期间也在 Mac 上修改了同一文件，应用会提示存在冲突。

工作副本保存在 VPS 上，会话历史和快照保存在 Mac 上。

关于 VPS 配置、数据存储、在同一个项目中使用多个聊天和下载文件，请参阅[俄语使用指南](docs/usage.md)。

## 构建和启动

构建需要 Xcode 命令行工具，以及分别适用于两种 Mac 架构的 Python 3.12。请在仓库根目录运行以下命令。第一条命令使用 `uv` 下载这两个 Python 版本。

```sh
uv python install --no-bin cpython-3.12-macos-aarch64-none cpython-3.12-macos-x86_64-none
./build.sh
open "build/VPS Desk.app"
```

脚本会构建一个内置 Python 的通用 macOS 应用，并在本地进行 ad hoc 签名。构建脚本会检查 ZIP 中是否包含 macOS 用户主目录路径。检查通过后，`VPSDesk-macOS-universal.zip` 和 `SHA256SUMS.txt` 会写入 `build/`。

## 测试

在装有 Python 3.11 或 3.12 的 Mac 上，从仓库根目录运行本地测试。

```sh
python3 -B -m unittest -q test_desk test_setup test_downloads test_chat_mcp test_terminal test_workspace_sync test_release_tools
```

测试使用临时文件和模拟的智能体响应，无需连接 VPS。
