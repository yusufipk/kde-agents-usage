# Agents Usage

A KDE Plasma 6 widget showing remaining Claude, Codex and Gemini quotas and their reset times. Choose local CLI logins (Claude Code, Codex CLI, Gemini via T3 Code Antigravity or Gemini CLI) or a CLI Proxy API panel in the widget's Quota sources settings, and enable each source separately. For a panel, enter its address and the path to a text file containing its management key, owned by you with `chmod 600` permissions. Both current v8 and legacy v0 panels are supported. The second tab counts tokens from local Claude Code, Codex and Gemini (Gemini CLI & T3 Code Antigravity) logs, excluding claude.ai chats, and estimates API cost including cache using LiteLLM's daily price list. English and Turkish follow the system language. Local sources read existing CLI logins; expired Codex tokens are renewed and saved, while Claude and Gemini credential files are only read. Failed account requests show cached numbers. It refreshes every 5 minutes and when opened.

![Light theme](docs/screenshot-light.png)
![Dark theme](docs/screenshot-dark.png)

## Install

Needs Plasma 6, `python3`, and `msgfmt` (gettext) for the Turkish translation.

```sh
git clone https://github.com/yusufipk/kde-agents-usage.git
cd kde-agents-usage
./install.sh
```

Then add "Agents Usage" to a panel (right click the panel, Add Widgets), or open the system tray arrow, Configure System Tray, and set it to always shown. To update, run `git pull && ./install.sh` and restart Plasma with `systemctl --user restart plasma-plasmashell`.
