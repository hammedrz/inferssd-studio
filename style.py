# SPDX-License-Identifier: MIT
"""The app's look: quiet neutrals, ink for what is, and one orange that means the SSD is being read."""

from gi.repository import Adw, Gdk

LIGHT = {"canvas": "#e6e8e3", "sheet": "#fbfcfa", "raised": "#eff1ec", "ink": "#191c1a", "paper": "#fbfcfa",
         "hot": "#ef5320", "good": "#1c7a4a", "warn": "#9a5b00", "bad": "#b9261c"}
DARK = {"canvas": "#111312", "sheet": "#1a1d1b", "raised": "#252926", "ink": "#eceee9", "paper": "#151816",
        "hot": "#ff7040", "good": "#6fcf97", "warn": "#f0b04e", "bad": "#ff8a7a"}

RULES = """
:root {
  --window-bg-color: @canvas; --window-fg-color: @ink; --view-bg-color: @sheet; --view-fg-color: @ink;
  --headerbar-bg-color: @canvas; --headerbar-backdrop-color: @canvas; --headerbar-fg-color: @ink;
  --headerbar-shade-color: transparent; --headerbar-border-color: transparent;
  --sidebar-bg-color: @canvas; --sidebar-backdrop-color: @canvas; --sidebar-border-color: transparent;
  --secondary-sidebar-bg-color: @canvas; --secondary-sidebar-backdrop-color: @canvas;
  --secondary-sidebar-border-color: transparent;
  --card-bg-color: @raised; --card-fg-color: @ink; --card-shade-color: alpha(@ink, 0.08);
  --dialog-bg-color: @sheet; --dialog-fg-color: @ink; --popover-bg-color: @sheet; --popover-fg-color: @ink;
  --accent-bg-color: @ink; --accent-fg-color: @paper; --accent-color: @ink;
  --success-color: @good; --warning-color: @warn; --error-color: @bad;
}
link, link:visited, link:hover { color: @ink; }
.sheet { background: @sheet; border-radius: 16px; }
.figure { font-family: "Ubuntu Sans Mono", "Adwaita Mono", monospace; font-size: 40pt; font-weight: 300;
          letter-spacing: -2px; }
.mono { font-family: "Ubuntu Sans Mono", "Adwaita Mono", monospace; }
.tile { background: alpha(@ink, 0.05); border-radius: 14px; padding: 12px; }
button.tile { font-weight: normal; }
button.tile:hover { background: alpha(@ink, 0.08); }
.section { font-weight: 700; font-size: 9.5pt; }
.quiet { opacity: 0.66; }
.hot { color: @hot; }
.card, .boxed-list, .boxed-list-separate > row { box-shadow: none; }
.card, .boxed-list { border-radius: 14px; }
.tag { padding: 2px 8px; border-radius: 99px; background: alpha(currentColor, 0.1); }

.rail { background: transparent; }
.rail > row { border-radius: 12px; padding: 0; margin: 1px 0; }
.rail > row:selected { background: @ink; color: @paper; }
.rail.chats > row:selected { background: alpha(@ink, 0.1); color: @ink; }
.rail > row button.flat { min-height: 28px; min-width: 28px; padding: 0; }
.chip { padding: 4px 12px; border-radius: 99px; min-height: 22px; }

.question { background: @raised; border-radius: 18px 18px 6px 18px; padding: 10px 16px; }
.prose { font-size: 11.5pt; }
.prose .h1 { font-size: 17pt; font-weight: 700; }
.prose .h2 { font-size: 14.5pt; font-weight: 700; }
.prose .h3 { font-size: 12.5pt; font-weight: 700; }
.prose .quoted { border-left: 3px solid alpha(@ink, 0.2); padding-left: 14px; opacity: 0.8; }
.prose .code { background: @raised; border-radius: 12px; }
.prose .code label { font-family: "Ubuntu Sans Mono", "Adwaita Mono", monospace; font-size: 10pt; }
.prose .cell { padding: 7px 14px 7px 0; border-bottom: 1px solid alpha(@ink, 0.12); }
.prose .cell.first { font-weight: 700; }
.composer { background: @raised; border-radius: 20px; padding: 6px; }
.composer:focus-within { box-shadow: inset 0 0 0 2px alpha(@ink, 0.35); }
.composer textview, .composer textview text { background: transparent; font-size: 11.5pt; }
.log-view { font-family: monospace; font-size: 9pt; padding: 8px; background: transparent; }
.example-view { font-family: monospace; font-size: 9.5pt; padding: 10px; border-radius: 14px; }
"""


def dark():
    return Adw.StyleManager.get_default().get_dark()


def css():
    """The style sheet for the theme in use."""
    text = RULES
    for name, value in (DARK if dark() else LIGHT).items():
        text = text.replace("@" + name, value)
    return text


def color(name):
    """One of the theme's colours as (red, green, blue), each 0 to 255."""
    value = (DARK if dark() else LIGHT)[name]
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def mix(over, under, amount):
    return tuple(round(a * amount + b * (1 - amount)) for a, b in zip(over, under))


def rgba(name, alpha=1.0):
    r, g, b = color(name)
    result = Gdk.RGBA()
    result.red, result.green, result.blue, result.alpha = r / 255, g / 255, b / 255, alpha
    return result
