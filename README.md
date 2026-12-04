# TotK Recomp — Discord Rich Presence

![Platform](https://img.shields.io/badge/platform-Windows_10+-0078D6)
![Game](https://img.shields.io/badge/TotK-1.1.0_·_1.2.1_·_1.4.3-2EA043)
![Languages](https://img.shields.io/badge/languages-17-EA6C00)
![License](https://img.shields.io/badge/license-MIT-blue)

Document language: **English** · [Русский](README.ru.md)

An extension for [TotK Recomp](https://github.com/valentderah/totk-pc-recomp) that adds full Discord Rich
Presence to The Legend of Zelda: Tears of the Kingdom: localized loading and main-menu statuses, the current
location name, Link's health, the map-compass coordinates and an idle indicator. The patcher ships as a
single self-contained executable, detects the installed game automatically and supports a full rollback.

- [Features](#features)
- [Screenshots](#screenshots)
- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [Configuration](#configuration)
- [Localization](#localization)
- [Building from source](#building-from-source)
- [Project layout](#project-layout)
- [Architecture](#architecture)
- [License](#license)
- [Acknowledgements](#acknowledgements)

## Features

| Game state | Displayed status |
|---|---|
| Loading screens (shaders, save loading, teleporting) | "Loading..." / «Загружается...» |
| Main menu | "Main Menu" / «Главное меню» |
| In game, first line | the localized location name |
| In game, second line | "♥ 13¾ / 15 (+3) · -0293, 0137, 0025 · AFK" |

- The coordinates follow the in-game map compass format: `floor(X)`, `floor(−Z)` (north positive), the
  altitude `floor(Y − 106)`; each value is zero-padded to four digits.
- The location name is localized to the game language; all 17 languages of the TotK Recomp repository are
  supported.
- Opening the inventory, the map or the pause menu does not override the status.
- Every part of the status is disabled by a separate `totk.ini` key, no rebuild required.
- All modified files are restored from the `*.orig` backups in a single action.

## Screenshots

<p align="center">
  <img src="docs/loadingEN.jpg" width="400" alt="Loading status">
  <img src="docs/menuEN.jpg" width="400" alt="Main menu status">
  <img src="docs/playingEN.jpg" width="400" alt="Playing status">
</p>



## Requirements

| Component | Requirement |
|---|---|
| Operating system | Windows 10 or newer, x64 |
| TotK Recomp | 0.5.1 or newer, installed through TotK-Setup (the `build-kit\` directory is required) |
| Game | The Legend of Zelda: Tears of the Kingdom 1.1.0, 1.2.1 or 1.4.3 |
| Discord | the desktop client, running |
| Python 3 | only at patch time: `build-kit\python\python.exe`, or `python3.exe`, `python.exe`, `py.exe -3` from `PATH` |

## Installation

1. Download `TotK-Discord-Patcher.exe` from the Releases page or build it from source
   ([Building from source](#building-from-source)).
2. Run the executable. The patcher detects the installed game, fills in the path and starts patching after
   5 seconds; pressing any button cancels the auto-start. The path can be passed as a command-line
   argument, in which case the auto-start is not armed.
3. Wait for completion: updating the components and relinking `totk.exe` takes 5–15 seconds.

The rollback is performed by the "Restore (undo the patch)" button or by the command shown in the next
section.

## Usage

### Graphical interface

| Element | Action |
|---|---|
| "Patch" | updates the `libtotkrt*.a` archives, copies the sources into `build-kit\runtime\`, appends the keys to `totk.ini` and relinks `totk.exe` |
| "Restore (undo the patch)" | restores `totk.exe`, the runtime libraries and the sources from the `*.orig` backups of the last patch |
| The language list | switches the interface language without a restart |

The game directory is detected automatically; if needed, enter it in the input field or pass it as an
argument. The progress and the `apply_patch.py` output are shown in the window's log.

### Command line

```text
TotK-Discord-Patcher.exe                            # GUI mode with auto-detection
TotK-Discord-Patcher.exe "C:\Games\TotK"            # explicit game path (auto-start disabled)
TotK-Discord-Patcher.exe --lang ru                  # interface language
TotK-Discord-Patcher.exe --restore "C:\Games\TotK"  # rollback without the GUI
```

## Configuration

The settings live in `totk.ini`, section `[discord]`. The patcher appends the missing keys when patching
and never modifies user-set values. Changes apply during gameplay without a restart.

| Key | Default | Purpose |
|---|---|---|
| `discord_rpc` | 1 | enables Rich Presence |
| `discord_location` | 1 | the location name |
| `discord_hearts` | 1 | Link's health |
| `discord_coords` | 1 | the compass coordinates |
| `discord_afk` | 1 | the AFK suffix after ~60 s without movement |

```ini
[discord]
discord_rpc      = 1
discord_location = 1
discord_hearts   = 1
discord_coords   = 1
discord_afk      = 1
```

## Localization

Rich Presence and the patcher's interface support one set of 17 languages: ja, en-US, en-GB, fr, fr-CA, de,
it, es, es-419, nl, pt, pt-BR, ru, ko, zh-Hans, zh-Hant, vi. The `zh-CN` and `zh-TW` aliases normalize to
`zh-Hans` and `zh-Hant`.

The location name comes from the Mals language archives in the player's RomFS: the game language is used,
falling back to the matching regional variant and then to en-US. The status language switches during play.

The patcher's interface language is resolved in the following order: the `--lang` parameter, the
`TOTK_MENU_LANG` environment variable, the Windows display language, en-US.

## Building from source

### Dependencies

| Component | Version | Notes |
|---|---|---|
| Python | 3.8+ | the standard library only |
| llvm-mingw | the `20261020` tag (clang 23.1.4), target `x86_64-w64-mingw32` (UCRT) | clang is required: the `runtime/` headers use its builtins; the version is pinned for object compatibility with the `libtotkrt*.a` archives shipped by TotK-Setup |
| zstd headers | `v1.5.6` (`zstd.h`, `zstd_errors.h`, `zdict.h`) | used by `romfs.c` when compiling the objects |
| a host gcc or clang | any | only for the `--host-test` self-check |

On Linux the toolchain and the headers are downloaded on the first build and cached in `build/`; pass
`--llvm` and `--zstd-include` explicitly for an offline build. On Windows and macOS point `--llvm` at a
local toolchain (the directory must contain `bin/x86_64-w64-mingw32-clang`).

### Commands

```bash
# Linux / WSL / CI
python3 src/build.py --host-test

# Windows / macOS
python3 src/build.py --llvm C:/llvm-mingw-20261020-ucrt-windows --out TotK-Discord-Patcher.exe
```

The `src/build.py` script performs the following steps:

1. creates `build/gen/layout.h` with the `MOD_MAIN_BASE` constant (the single value taken from the game
   repository's generated headers);
2. compiles the payload objects for the v2 and v3 variants;
3. produces `build/payload.h` — 18 entries in the format
   `<u32 count>{<u16 name_len><name><u32 data_len><data>}*`;
4. compiles the GUI and links `TotK-Discord-Patcher.exe`;
5. with `--host-test`, additionally runs the payload parser self-check.

## Project layout

```
src/TotK-RPC-Patcher.c        the GUI: game detection, payload extraction, apply_patch.py invocation, localization
src/apply_patch.py            patching and rollback: llvm-ar, ninja, totk.ini
src/make_payload.py           payload.h generation
src/build.py                  the build script
runtime/                      the runtime sources: discord_state.c, discord_rpc.c, cfg.c, menu_cursor.c, romfs.c, headers
tests/discord_state_check.py  the runtime self-test (runs on a host with gcc or clang, no Windows required)
totk.ini.example              a documented configuration example
THIRD_PARTY_NOTICES.md        third-party licenses
```

## Architecture

- `apply_patch.py` detects the directory type: an installed game (`build-kit\runtime\libtotkrt.a` plus a
  ninja cache) — updating the archives with `llvm-ar` and relinking `totk.exe`; a TotK-Setup directory —
  modifying the kit before installation; a game repository checkout — copying the sources. A `*.orig`
  copy is created before every modification.
- The runtime module (`discord_state.c`, `discord_rpc.c`) reads GameDataMgr, the player actor,
  `eui::ScreenMgr` and the RomFS location tables on a background thread through `plat_mem_read`. Guest
  memory reads are bounds-checked; the screen polling is disabled before the first frame and additionally
  guarded by SEH.
- Discord is reached over native IPC through a named pipe; no external libraries or tokens are involved.
- All components are embedded in the executable as a payload blob and unpacked into a temporary directory
  only while the patcher runs.

## Troubleshooting

| Symptom | Cause and resolution |
|---|---|
| The patch exits with a non-zero code | see the window log; the typical causes are a missing Python 3 or a wrong directory |
| The "Python 3 not found" message | install Python from python.org (the "Add to PATH" option) or run the patcher from the game directory — `build-kit\python\python.exe` will be found |
| The game is not detected automatically | point the patcher manually at a directory with `build-kit\` (an installed game) or at the TotK-Setup directory |
| Discord does not show the status | start Discord; enable displaying game activity as a status message in its settings |
| The antivirus flags the executable | the file is not code-signed; rebuild it yourself from these sources if in doubt |
| The coordinates are missing | check `discord_coords = 1`; the coordinates are shown only during gameplay |

## Limitations

- The status is not overridden in the inventory, on the map or in the pause menu.
- The RomFS, the saves and the game assets are not modified; the changes are limited to the runtime
  archives, the sources in `build-kit\`, the `totk.ini` keys and the `totk.exe` relink.
- Only the listed game versions are supported: the offset addresses are validated against known values.
- The only network exchange is the IPC with a running Discord client.

## Contributing

Report issues and proposals through Issues. Before submitting a PR, make sure
`python3 tests/discord_state_check.py --cc gcc` passes and the build with `--host-test` succeeds. Runtime
changes must not break compatibility with the TotK-Setup `libtotkrt*.a` archives.

## License

The project is distributed under the [MIT](LICENSE) license. The `runtime/` sources are inherited from
totk-pc-recomp (MIT); the third-party components and their terms are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

This project is not affiliated with Nintendo. The Legend of Zelda and Nintendo Switch are trademarks of
Nintendo.

## Acknowledgements

- [raseruda/totk-recomp-purah-pad](https://github.com/raseruda/totk-recomp-purah-pad) and
  [marcrobledo/savegame-editors](https://github.com/marcrobledo/savegame-editors) — the GameDataMgr and
  FixedSafeString structure layouts;
- [llvm-mingw](https://github.com/mstorsjo/llvm-mingw) and [zstd](https://github.com/facebook/zstd) — the
  build tooling;
- the TotK Recomp community — testing and feedback.
