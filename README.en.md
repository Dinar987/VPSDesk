# VPS Desk — run Claude Code and Antigravity on your VPS from a Mac

[Русский](README.md) · [English](README.en.md) · [Español](README.es.md) · [简体中文](README.zh-CN.md)

VPS Desk is a macOS app for working with AI coding agents on your own Ubuntu VPS. Pick files on your Mac, describe a task in chat, and review the patch before applying it. If you’re getting into vibe coding, you can go from “fix this test” to a change you can inspect. If you prefer the command line, open the agent’s CLI in the same project.

Suppose two files have uncommitted changes. Send them over SSH to the chat’s working copy, ask the agent to fix a test, and bring just one hunk back to your Mac. You can do this without a commit or giving the agent access to GitHub.

## Download the app

[Download the ZIP for Apple Silicon and Intel](https://github.com/Dinar987/VPSDesk/releases/latest/download/VPSDesk-macOS-universal.zip). Unzip it and move **VPS Desk.app** to Applications. When updating, quit the old version with **⌘Q** and reopen the app. The checksum is on the [release page](https://github.com/Dinar987/VPSDesk/releases/latest).

The app has no Developer ID signature or Apple notarization, so Gatekeeper may block the first launch.

## VPS Desk, an SSH terminal, or an SSHFS mount?

| Workflow | What happens to your files | A good fit when… |
| --- | --- | --- |
| SSH terminal | Log in to the VPS and start the CLI in a remote directory. Use Git or diff to compare versions and choose how to transfer your edits. | Your server is set up and a shell plus your own scripts covers the job. |
| SSHFS mount | Mount the VPS directory on your Mac over SFTP. Saving in the mounted folder writes to the remote file. | You want to edit remote files in place with your usual editor. [How SSHFS works](https://github.com/libfuse/sshfs) |
| VPS Desk | A wizard sets up the server. Pick files for a chat, let the agent edit its working copy, then review the diff and apply files or individual hunks on your Mac. | You want chat, a built-in terminal, and a say in which edits reach your local project. |

If you switch between your Mac editor and the remote agent, enable **Auto-send to VPS** for that chat. While the app is open, it sends saved edits and eligible new source files. Use the chat’s temporary copy or connect an existing Git checkout in a persistent VPS folder. The agent can access the entire connected folder. Review and approve the agent’s changes before bringing them back to your Mac.

## How MCP tools run through your Mac

Open **MCP** (Model Context Protocol) in a chat and choose the tools the agent can use for that task. VPS Desk on your Mac picks up the agent’s request from the VPS over SSH, checks the permission, shows you the arguments when approval is required, calls the local MCP server, and sends the result back to the agent. Keep the app open during the call.

MCP connection settings and credentials stay on your Mac. You control which tools the agent sees. Your MCP server controls the response content. Configure it to return only relevant lines and remove tokens and personal data before the response goes to the VPS. For diagnostics, the **Logs** tab lets you grant one hour of log access for a single service. You can revoke access early.

## What you need

- An Apple Silicon or Intel Mac running macOS 12 or later.
- A dedicated VPS running Ubuntu Server 24.04 or 26.04 LTS with systemd. For the initial SSH connection, use root or a user with sudo access. The setup wizard assumes one owner per VPS. Each chat has its own working directory, and the agent processes share a system account.
- An account for the agent you plan to use. To open the remote desktop and sign in through it, install TigerVNC Viewer on your Mac.

## First run and automatic VPS setup

The wizard installs Claude Code and Antigravity on your dedicated Ubuntu VPS and sets up SSH key authentication. Choose English, Russian, or Simplified Chinese in **Settings → Language**. If the selected files contain text resembling a key or token, review the listed paths and check only the files you want to send to the agent.

1. Open **Settings**, enter the VPS address, and select **Check SSH**. Compare the host key fingerprint with the one in your hosting provider’s console. Keep access to that console for recovery. The wizard enables the UFW firewall and disables both root login and password authentication over SSH.
2. Select **Set up server**. Once setup finishes, sign in to your agent account from **Agent limits**.
3. Select **New project**, choose a folder, and select the files to send. Give the agent a task in chat. If you close the app, a running task continues on the VPS until it needs your input or data from your Mac.
4. Select **Review changes**, select the changes you want, and choose **Apply on Mac**. If you’ve edited the same file on your Mac in the meantime, the app flags the conflict.

The working copy lives on the VPS. Your Mac stores the session history and snapshots.

For details on VPS setup, data storage, multiple chats per project, and file downloads, see the [user guide in Russian](docs/usage.md).

## Build and run

You need the Xcode Command Line Tools and Python 3.12 for both Mac architectures. Run these commands from the repository root. The first uses `uv` to download both Python builds.

```sh
uv python install --no-bin cpython-3.12-macos-aarch64-none cpython-3.12-macos-x86_64-none
./build.sh
open "build/VPS Desk.app"
```

The script builds a universal Mac app with its own Python runtime and signs it locally with an ad hoc signature. It also writes `VPSDesk-macOS-universal.zip` and `SHA256SUMS.txt` to `build/` after checking the ZIP for macOS home directory paths.

## Tests

Run the local tests from the repository root on a Mac with Python 3.11 or 3.12.

```sh
python3 -B -m unittest -q test_desk test_setup test_downloads test_chat_mcp test_terminal test_workspace_sync test_release_tools
```

The tests use temporary files and simulated agent responses. They run without a VPS connection.
