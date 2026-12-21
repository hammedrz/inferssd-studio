# InferSSD Studio

<img src="io.github.hammedrz.InferSSDStudio.svg" width="96" alt="">

A GNOME desktop app for [InferSSD](https://github.com/wici-ai/inferssd): download a mixture-of-experts (MoE) model,
run it with its experts on your SSD, chat with it, and use it from coding agents and any other app that speaks the
OpenAI or Anthropic API.

> [!NOTE]
> **Unofficial.** InferSSD Studio is an independent project. It is not affiliated with or endorsed by WiCi AI, the
> authors of InferSSD. It runs the `inferssd` command you install separately and contains none of its code.

![The chat page with the models at the left and the live readings and drive map at the right](docs/chat.png)

| Drive map | Engine |
| --- | --- |
| ![The drive map: a row for each layer and a cell for each expert](docs/map.png) | ![The Engine page with an update and its commits](docs/engine.png) |

## Features

- **Chat** with streamed answers, Markdown, code and tables, thinking that can be turned off, images for models that
  take them, stop, answer again, and editing an earlier message. Chats are saved on this computer.
- **Readings** beside every page: tokens a second, SSD reads, memory, processor, and how full the context is.
- **Drive map:** a row for each layer and a cell for each of its experts, lit as the model uses them. Orange ones came
  from the SSD, the others from memory. It is drawn from the engine's own events, not estimated.
- **Models:** a catalogue with inferssd's speed estimates for your computer, any GGUF repository on Hugging Face, and
  downloads that pause, resume and are checked by SHA-256. Installed models are drawn to scale against your memory.
- **Apps:** opens Claude Code, Codex, OpenCode or Qwen Code in a terminal with the loaded model, for that session only.
  Their own settings and accounts are not changed. Qwen3.5's chat template refuses the second system message Codex
  sends, so Studio starts such a model with a copy of the template that accepts it.
- **Server:** the OpenAI-compatible address with an example request, port, context length, memory limit, CPU threads,
  image input, an API key, the disk prompt cache, serving on your local network, token use by app, and the log.
- **Engine:** checks for a newer inferssd, shows what is new, and updates it with a live log. It reruns the installer
  for an installed release. For a source checkout it moves the branch forward with git and builds it again; files you
  edited are never overwritten.

## Requirements

- Linux with GTK 4.16 or later, libadwaita 1.7 or later and PyGObject, for example Ubuntu 25.04 or later, or Fedora
  42 or later:

  ```sh
  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1    # Debian, Ubuntu
  sudo dnf install python3-gobject gtk4 libadwaita            # Fedora
  ```

  Optional: `gir1.2-secret-1` keeps a Hugging Face token in your keyring, and `gir1.2-webkit-6.0` shows the engine's
  own chat page in a window.

- **inferssd**, installed with its installer or built from source. The app finds it in the installer's location
  (`~/.local/share/inferssd/current`), in `$INFERSSD_DIR`, or in a folder you choose on the Engine page; a source
  checkout qualifies when it has `.venv/bin/inferssd` and `engine-resources.json`, as inferssd's quick start sets
  up.
  - Upstream [wici-ai/inferssd](https://github.com/wici-ai/inferssd) from December 2026 runs every model the
    app lists, NemoChonk Nano ("Mistral 5 Nano") included, and builds a CPU-only engine on Linux without a GPU:

    ```sh
    curl -fsSL https://raw.githubusercontent.com/wici-ai/inferssd/main/scripts/install.sh | sh
    ```
  - On a CPU-only engine, Studio keeps RAM free for the model's non-expert weights (Server page, "Memory kept
    free"; 0 sizes it from the model). Without that room, decode reads them from disk for every token.

## Install

```sh
git clone https://github.com/hammedrz/inferssd-studio.git
cd inferssd-studio
bash install.sh             # adds InferSSD Studio to your app grid
```

Or run it in place with `python3 inferssd_studio.py`. Remove the app-grid entry with `bash install.sh --uninstall`.

## Use

1. If inferssd is not installed yet, press **Install inferssd** on the **Engine** page.
2. Get a model on the **Models** page, or add a folder that has GGUF files from the menu.
3. Press the play button beside a model. The first load on a computer also measures its processor, memory and drive,
   which takes one to three minutes.
4. Ask it something, or open a coding agent with it from the left panel. An agent needs a context length of 32,768 or
   more, which you set on the **Server** page.

| Keys | Do |
| --- | --- |
| <kbd>Ctrl</kbd>+<kbd>1</kbd> to <kbd>6</kbd> | Chat, Models, Drive map, Apps, Server, Engine |
| <kbd>Ctrl</kbd>+<kbd>N</kbd> | New chat |
| <kbd>Enter</kbd>, <kbd>Shift</kbd>+<kbd>Enter</kbd>, <kbd>Esc</kbd> | Send, new line, stop the answer |
| <kbd>F9</kbd>, <kbd>F10</kbd> | Show or hide the left and right panels |
| <kbd>Ctrl</kbd>+<kbd>,</kbd>, <kbd>F5</kbd> | Preferences, refresh models |

## Files

| Path | Holds |
| --- | --- |
| `~/.config/inferssd-studio/settings.json` | Settings |
| `~/.local/share/inferssd-studio/chats/` | Your chats, a JSON file each |
| `~/.local/share/inferssd-studio/usage/` | The server's token counts |
| `~/.local/share/inferssd-studio/runs/` | Each load's run folder and `<run>.launcher.log` |
| `~/.local/share/inferssd-studio/web-data/` | Chats from versions before 0.3, in the engine's own chat page (in the menu) |

Studio goes online only to list and download models from Hugging Face and to check for or install inferssd from GitHub.

## How it works

Each load runs inferssd's launcher with a runtime policy for this machine and the settings from the Server page, and
waits for the server's `/health`. Eject sends the launcher Ctrl+C, as in a terminal, and it stops its server. The Chat
page is a client of the server's `/v1/chat/completions`. The drive map follows `native-events.jsonl` in the run folder,
where the engine writes the experts each layer used and which of them were in memory; that file grows by up to a few
hundred MB an hour while the model answers, and Preferences can turn it off. Local network serving is a plain TCP
forwarder in the app, because inferssd's launcher binds the server to localhost.

| File | Holds |
| --- | --- |
| `inferssd_studio.py` | The window and the Server page |
| `chatview.py`, `panels.py`, `pages.py`, `instruments.py`, `style.py` | The rest of the interface |
| `engine.py`, `chat.py`, `drivemap.py`, `hub.py`, `apps.py`, `update.py`, `system.py`, `markdown.py` | What runs behind it, without GTK |

Run the tests with `python3 -m unittest discover tests`. To try the window without loading a model, set
`INFERSSD_STUDIO_LAUNCHER` to a stand-in program that accepts `inferssd launch`'s command line and serves `/health`.

## License

[MIT](LICENSE). inferssd is Apache-2.0; it is installed separately and keeps its own license. Model weights remain under their publishers' licenses.
