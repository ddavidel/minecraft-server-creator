[![License: CC BY-NC-SA 4.0](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-lightgrey)](./LICENSE)

![MCSC dashboard](https://raw.githubusercontent.com/ddavidel/minecraft-server-creator/main/assets/screenshots/dashboard.png)
# MCSC - Minecraft Server Creator
MCSC is a user-friendly tool written in Python with a GUI that simplifies the process of creating and managing Minecraft servers. Whether you're a beginner or experienced, MCSC allows you to easily set up, run, and control multiple Minecraft servers from a single interface.
> **Warning**: MCSC is still in development, thus it may not be completely error free.

## Features
- **Dashboard**: The app opens on a page that shows what is going on: servers and players online, RAM and disk space used, CPU, RAM and players of all the servers over time, and the recent activity (also what happened while the window was closed). It tells you when a server crashed, the disk is almost full or a server you use has no recent backup (after 7 days, can be changed in the App Settings), and starts the last used server in one click. The activity is kept for 30 days in the app data folder and never leaves your PC.
- **Create Multiple Servers**: Set up and manage multiple Minecraft servers from within the app.
- **Start/Stop Servers**: Easily start and stop your Minecraft servers directly from the GUI.
- **Automatic Java**: No need to install Java. Creating a server is instant: on its first start MCSC downloads the server files and the Java that Minecraft version needs (Eclipse Temurin, shared by all servers, in the app data folder under `java/`), with the progress in the console. Existing servers keep their Java as long as it works; if it's missing or too old they are moved to the automatic Java. Each server's Java (automatic, system or a custom path) can be changed in its settings.
- **Console Interaction**: Read the console output in real-time and send commands to the Minecraft server console.
- **Edit server.properties**: Customize your Minecraft server settings by editing the `server.properties` file with a built-in editor.
- **User-Friendly GUI**: A simple and intuitive interface designed for both beginners and experienced users.
- **Manage Server Instances**: Keep track of all your servers in one place.
- **Backups**: Back up a server with one click and restore it later (the current state is saved first). Backups can also be automatic, when a server starts or stops (app-wide or per server), keeping the latest ones. They are stored in the app data folder, under `backups/<server id>/`.
- **Runs in the background**: Closing the window keeps the app and its servers running in the system tray; quit from the tray icon's menu (can be turned off in the App Settings).
- **Start with Windows**: MCSC starts in the tray when you log in (on by default, can be changed in the App Settings or from Task Manager). On Linux it uses an autostart entry.
- **Auto start servers**: Choose which servers start by themselves when the app opens (Server settings, or the context menu in the Servers page).
- **Online players**: See how many players are online on each server card, and who they are on the server page. MCSC turns on the Minecraft Query protocol (`enable-query` and `query.port` in `server.properties`) at every start; turn off "Track online players" in the server settings to leave the file alone (only the player count is shown then).
- **Players**: Each server has a Players section to kick, ban or make operator the players online, and to edit the whitelist (and turn it on or off), the operators (with their level) and the banned players, without touching `whitelist.json`, `ops.json` or `banned-players.json`. While the server runs MCSC uses the console commands, so the change applies at once; while it is stopped it edits the files, looking up the player's UUID (players who joined before, offline mode, or Mojang).
- **Stats history**: Online players, CPU and RAM are saved every minute while a server runs (for 30 days, in the app data folder) and shown as trend charts from the server page and, for all the servers together, in the Dashboard.
- **Play over the internet**: MCSC opens the port of the server on the router (UPnP), and the server page shows the public address to share and checks that the server can really be reached. Turn off "Open the port automatically" in the server settings to play only on your network: the page then shows the local address. It's on by default, except for servers with `online-mode=false`, which don't verify who joins. The port is open only while the server runs: MCSC checks with the router that it was closed, and if the app is killed or the PC is turned off the router closes it by itself within 5 minutes. Routers that can only open ports permanently are not used. If the router refuses the server's port (some providers give each customer only a slice of the ports) MCSC finds one it accepts and forwards it to the server: the address to share shows it, and stays the same.
- **Several servers at once**: Every new or cloned server gets its own port. If a server starts while its port is taken, it moves to a free one and tells you the new address.
- **Export and Import**: Export a server to a single `.zip` to move it to another PC, then import it there, or import an existing server folder made outside MCSC (it is copied, never moved).
- **Mods and plugins from Modrinth**: Search [Modrinth](https://modrinth.com) from the Mods (Fabric, Forge) or Plugins (Paper) section of a server and install what fits its loader and Minecraft version, together with the projects it requires. "Check for updates" recognizes the files already installed, even the ones added by hand, and updates them one by one or all together. A `.jar` of your own can still be added or dragged in.
- **Update server version**: Move an existing server to a newer Minecraft version of the same type (Vanilla, Paper, Fabric, Forge) from the server settings or the context menu in the Servers page, keeping worlds, settings, players, plugins and mods. A backup is made first and the server is put back as it was if the update fails. Older versions (downgrade) can be chosen too, with a mandatory backup. Plugins and mods are not updated.

## Screenshots
| Servers |
| --- |
| ![Servers page](https://raw.githubusercontent.com/ddavidel/minecraft-server-creator/main/assets/screenshots/servers.png) |

| Server console and resources | Config editor |
| --- | --- |
| ![Server detail page](https://raw.githubusercontent.com/ddavidel/minecraft-server-creator/main/assets/screenshots/server.png) | ![server.properties editor](https://raw.githubusercontent.com/ddavidel/minecraft-server-creator/main/assets/screenshots/editor.png) |

| New server |
| --- |
| ![New server dialog](https://raw.githubusercontent.com/ddavidel/minecraft-server-creator/main/assets/screenshots/new-server.png) |

## Installation
### Windows installer (no Python needed)
Download `mcsc-setup-<version>.exe` from the [latest release](https://github.com/ddavidel/minecraft-server-creator/releases/latest)
and run it. It installs MCSC with its own private Python, adds it to the Start menu and keeps
it up to date from the app. No admin rights are needed. Uninstall it from *Settings > Apps*:
your servers and settings are kept. Java doesn't need to be installed: MCSC downloads
the right Java for each Minecraft version by itself (Eclipse Temurin).

### From PyPI
MCSC requires Python 3.12+. Java is downloaded automatically when a server first starts.

Install it from PyPI and run it:
```bash
pip install minecraft-server-creator
mcsc
```

To run it from the source code:
1. Clone the repository:
`git clone https://github.com/ddavidel/minecraft-server-creator.git`

2. Navigate to the project folder and install it with its dependencies:
`pip install -e .`

3. Run the application with `mcsc` or `python scripts/start.py` (add `--debug` to log to the console).

## Project structure
- `src/mcsc_gui`: the desktop app (Qt/PySide6 interface, translations, settings, telemetry, updates).
- Server management (creating, running, monitoring and configuring servers) is provided by the
  [pymcsc](https://pypi.org/project/pymcsc/) library, imported as `mcsc`.

## Release notes
The "What's New" popup (shown once after an update) and the changelog in the App Settings
read `src/mcsc_gui/static/changelog.json`. The notes are written **once per release**, not in
every PR — just keep using conventional commit messages (`feat(scope): …`, `fix: …`).

1. In the release PR (`develop` → `main`), draft the entry from the commits since the last tag:
   `python scripts/draft_changelog.py` (`--dry-run` to only print it, `--include-fixes` to list
   the fixes too, `--version X.Y.Z` to choose the version).
2. Edit the draft: user-facing wording, remove internal changes, add the `it` translation
   (missing languages fall back to English).
3. Commit it in the release PR. The release workflow fails on a minor/major release without
   notes (patch releases only get a warning, and the app shows nothing for them).

## Code signing policy
Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by
[SignPath Foundation](https://signpath.org/).

- Committers and reviewers: [repository members](https://github.com/ddavidel/minecraft-server-creator/graphs/contributors)
- Approvers: [ddavidel](https://github.com/ddavidel)

The Windows installer is built from this repository by GitHub Actions
(`.github/workflows/installer.yml`) and signed only after an approver confirms the release.

## Privacy policy
When it starts, MCSC sends an anonymous usage event to `mcscreator.altervista.org`. The event
holds a random client ID generated on first run, the event name, a timestamp and the app
version. It doesn't send personal data, server contents or files. It also checks PyPI for updates and downloads Minecraft server files when you create a
server. Nothing else is sent to other networked systems unless you ask for it, except for what follows.

"Play over the internet" uses these services. Only the check waits for your click: the others are
used by default, unless "Open the port automatically" is off in the server settings:
- [ipify](https://www.ipify.org/) receives a request from your public IP address, and returns
  it, when you open the page of a server open to the internet, when you open the dialog (even
  with the option off) or when a port is about to be opened on the router.
- [mcstatus.io](https://mcstatus.io/) receives your public IP address and the port of the server
  when you click "Check", and tries to connect to it.
- Your router is asked to open and close the port when "Open the port automatically" is on.

The usage event for this feature only holds the action and its result: never addresses, ports or
the router model. Your public address is not written in the logs.

[Modrinth](https://modrinth.com) is contacted only when you open "Search on Modrinth", install, or
click "Check for updates" or "Update". It receives your search, the loader and Minecraft version of
the server and the hashes of the installed `.jar` files (never the files or their names), to
recognize them. The usage events hold only how many files were installed or updated.

## Upcoming Features
- **Support for more server types**: In the future updates, MCSC will support creating and managing many popular Minecraft server types.
