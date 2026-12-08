# VPS Desk

[Русский](README.md) · [English](README.en.md) · [Español](README.es.md) · [简体中文](README.zh-CN.md)

VPS Desk 是一款 macOS 应用，让你在自己的 VPS 上使用 Claude Code 和 Antigravity。你可以从 Mac 上选择项目文件，在聊天窗口中给智能体分配任务，然后审阅它提出的修改。你既可以接受整个文件的改动，也可以只选其中几处应用到 Mac。

例如，你有两个文件，其中的修改还没有提交。你可以通过 SSH 把这两个文件发给智能体，让它修复一个失败的测试，再选一处改动应用到本地。整个过程无需先提交代码，也无需授予智能体 GitHub 访问权限。

## 使用条件

- 一台运行 macOS 12 或更高版本的 Mac，支持 Apple 芯片和 Intel 处理器。
- 一台专用 VPS，运行 Ubuntu Server 24.04 或 26.04 LTS，使用 systemd。首次通过 SSH 连接时，需要以 root 或拥有 sudo 权限的用户身份登录。设置向导按一台 VPS 由一人使用的场景设计。每个聊天都有独立的工作目录，但智能体进程共用一个系统账户。
- 你要使用的智能体服务的账户。如果需要打开远程桌面并在其中登录账户，请在 Mac 上安装 TigerVNC Viewer。

## 下载应用

[下载适用于 Apple 芯片和 Intel 处理器的 ZIP 压缩包](https://github.com/Dinar987/VPSDesk/releases/latest/download/VPSDesk-macOS-universal.zip)。解压后，将 **VPS Desk.app** 移到“应用程序”文件夹。如果是更新，请按 **⌘Q** 退出旧版，再重新打开应用。校验值见[发布页面](https://github.com/Dinar987/VPSDesk/releases/latest)。

它没有 Developer ID 签名，也未经 Apple 公证，因此 Gatekeeper 可能会阻止首次启动。

## 构建和启动

构建需要 Xcode 命令行工具，以及分别适用于两种 Mac 架构的 Python 3.12。请在仓库根目录运行以下命令。第一条命令使用 `uv` 下载这两个 Python 版本。

```sh
uv python install --no-bin cpython-3.12-macos-aarch64-none cpython-3.12-macos-x86_64-none
./build.sh
open "build/VPS Desk.app"
```

脚本会构建一个内置 Python 的通用 macOS 应用，并在本地进行 ad hoc 签名。 构建脚本会检查 ZIP 中是否包含 macOS 用户主目录路径。检查通过后，`VPSDesk-macOS-universal.zip` 和 `SHA256SUMS.txt` 会写入 `build/`。

## 首次使用

可在**设置 → 语言**中选择简体中文、英语或俄语。如果所选文件含有疑似密钥或令牌的文本，应用会列出相关文件。请仅勾选你愿意发送给智能体的文件。

1. 打开 **设置**，输入 VPS 地址，然后点击 **检查 SSH**。将显示的主机密钥指纹与托管服务商控制台中的指纹进行比对。请保留该控制台的访问权限，以便在需要时恢复访问。向导会启用 UFW 防火墙，禁止通过 SSH 以 root 身份登录，并关闭 SSH 密码认证。
2. 点击 **配置服务器**。安装完成后，从 **智能体用量限额**登录智能体账户。
3. 点击 **新建项目**，选择文件夹并勾选要发送的文件，然后在聊天窗口中发送任务。即使关闭应用，已启动的任务也会继续在 VPS 上运行，直到需要你的回复或 Mac 上的数据。
4. 点击 **检查更改**，勾选想保留的部分，然后点击 **应用到 Mac**。如果你在此期间也在 Mac 上修改了同一文件，应用会提示存在冲突。

工作副本保存在 VPS 上，会话历史和快照保存在 Mac 上。你可以单独为指定服务授予日志访问权限。如果授权，本地 MCP 服务器必须先移除日志中的密钥等敏感信息和个人数据，再将日志发送给智能体。

在聊天中打开 **MCP**，选择此 Mac 上的工具及其权限，或从 JSON 或 TOML 配置文件添加自己的 stdio 服务器。

关于 VPS 配置、数据存储、在同一个项目中使用多个聊天和下载文件，请参阅[俄语使用指南](docs/usage.md)。

## 测试

在装有 Python 3.11 或 3.12 的 Mac 上，从仓库根目录运行本地测试。

```sh
python3 -B -m unittest -q test_desk test_setup test_downloads
```

测试使用临时文件和模拟的智能体响应，无需连接 VPS。
