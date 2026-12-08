# VPS Desk

[Русский](README.md) · [English](README.en.md) · [Español](README.es.md) · [简体中文](README.zh-CN.md)

VPS Desk is a macOS app for working with Claude Code and Antigravity on your own VPS. Choose project files on your Mac, give the agent a task in chat, and review its changes. You can apply an entire file or just the parts you want.

Suppose you have uncommitted changes in two files. You can send both files to the agent over SSH, ask it to fix a test, and bring back a single change. You can keep your work uncommitted and your GitHub access private.

## What you need

- An Apple Silicon or Intel Mac running macOS 12 or later.
- A dedicated VPS running Ubuntu Server 24.04 or 26.04 LTS with systemd. For the initial SSH connection, use root or a user with sudo access. The setup wizard assumes one owner per VPS. Each chat has its own working directory, and the agent processes share a system account.
- An account for the agent you plan to use. To open the remote desktop and sign in through it, install TigerVNC Viewer on your Mac.

## Download the app

[Download the ZIP for Apple Silicon and Intel](https://github.com/Dinar987/VPSDesk/releases/latest/download/VPSDesk-macOS-universal.zip). Unzip it and move **VPS Desk.app** to Applications. When updating, quit the old version with **⌘Q** and reopen the app. The checksum is on the [release page](https://github.com/Dinar987/VPSDesk/releases/latest).

The app has no Developer ID signature or Apple notarization, so Gatekeeper may block the first launch.

## Build and run

You need the Xcode Command Line Tools and Python 3.12 for both Mac architectures. Run these commands from the repository root. The first uses `uv` to download both Python builds.

```sh
uv python install --no-bin cpython-3.12-macos-aarch64-none cpython-3.12-macos-x86_64-none
./build.sh
open "build/VPS Desk.app"
```

The script builds a universal Mac app with its own Python runtime and signs it locally with an ad hoc signature. It also writes `VPSDesk-macOS-universal.zip` and `SHA256SUMS.txt` to `build/` after checking the ZIP for macOS home directory paths.

## Your first session

Choose English, Russian, or Simplified Chinese in **Settings → Language**. If the selected files contain text resembling a key or token, review the listed paths and check only the files you want to send to the agent.

1. Open **Settings**, enter the VPS address, and select **Check SSH**. Compare the host key fingerprint with the one in your hosting provider’s console. Keep access to that console for recovery. The wizard enables the UFW firewall and disables both root login and password authentication over SSH.
2. Select **Set up server**. Once setup finishes, sign in to your agent account from **Agent limits**.
3. Select **New project**, choose a folder, and select the files to send. Give the agent a task in chat. If you close the app, a running task continues on the VPS until it needs your input or data from your Mac.
4. Select **Review changes**, select the changes you want, and choose **Apply on Mac**. If you’ve edited the same file on your Mac in the meantime, the app flags the conflict.

The working copy lives on the VPS. Your Mac stores the session history and snapshots. You grant log access separately for a specific service. If you enable it, your local MCP server must remove secrets and personal data before sending logs to the agent.

Open **MCP** in a chat to choose tools and permissions from this Mac, or add your own stdio server from a JSON or TOML configuration.

For details on VPS setup, data storage, multiple chats per project, and file downloads, see the [user guide in Russian](docs/usage.md).

## Tests

Run the local tests from the repository root on a Mac with Python 3.11 or 3.12.

```sh
python3 -B -m unittest -q test_desk test_setup test_downloads
```

The tests use temporary files and simulated agent responses. They run without a VPS connection.
