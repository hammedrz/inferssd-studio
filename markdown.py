# SPDX-License-Identifier: MIT
"""Markdown as models write it, to blocks whose texts are Pango markup. Nothing here touches GTK."""

import re
from dataclasses import dataclass, field

FENCE = re.compile(r"^( {0,3}|[ \t]+)(`{3,}|~{3,})\s*([^\s`]*)[^`]*$")
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
ITEM = re.compile(r"^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$")
RULE = re.compile(r"^ {0,3}([-*_])\s*(\1\s*){2,}$")
DIVIDER = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
TASK = re.compile(r"^\[([ xX])\]\s+")
INLINE = re.compile(
    r"(?P<escape>\\[\\`*_{}\[\]()#+\-.!|~>$])"
    r"|(?P<ticks>`+)(?P<code>.+?)(?<!`)(?P=ticks)(?!`)"
    r"|!?\[(?P<label>[^\[\]]*)\]\((?P<url>[^\s()]*(?:\([^\s()]*\)[^\s()]*)*)(?:\s+\"[^\"]*\")?\)"
    r"|<?(?P<bare>https?://[^\s<>\"'`]+[^\s<>\"'`.,;:!?)\]*_])>?"
    r"|(?P<b>\*\*|__)(?=\S)(?P<bold>.+?)(?<=\S)(?P=b)(?!\*)"
    r"|(?P<strike>~~)(?=\S)(?P<struck>.+?)(?<=\S)~~"
    r"|\*(?=[^\s*])(?P<star>.+?)(?<=[^\s*])\*(?!\*)"
    r"|(?<!\w)_(?=[^\s_])(?P<under>.+?)(?<=[^\s_])_(?!\w)", re.S)


@dataclass
class Block:
    """KIND is text, heading, item, quote, code, table or rule."""
    kind: str
    text: str = ""  # Pango markup; for code, the plain text
    level: int = 0  # of a heading, or an item's depth
    mark: str = ""  # an item's bullet or number; code's language
    rows: list = field(default_factory=list)  # a table's rows of markup, the header first


def escape(text):
    # XML, and so Pango, takes no control characters.
    text = "".join(c for c in text if c >= " " or c in "\n\t")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def inline(text, links=True):
    """One paragraph's Markdown as Pango markup, always well formed."""
    out, last = [], 0
    for m in INLINE.finditer(text):
        out.append(escape(text[last:m.start()]))
        last = m.end()
        if m["escape"]:
            out.append(escape(m["escape"][1]))
        elif m["code"] is not None:
            code = m["code"]
            code = code[1:-1] if code.strip() and code[0] == code[-1] == " " else code
            out.append(f"<tt>{escape(code)}</tt>")
        elif m["url"] is not None:
            label = inline(m["label"], links=False) or escape(m["url"])
            # Only web and mail links: a model's text should not open files or other handlers.
            web = links and m["url"].startswith(("https://", "http://", "mailto:"))
            out.append(f'<a href="{escape(m["url"])}">{label}</a>' if web else label)
        elif m["bare"]:
            url = escape(m["bare"])
            out.append(f'<a href="{url}">{url}</a>' if links else url)
        elif m["bold"] is not None:
            out.append(f"<b>{inline(m['bold'], links)}</b>")
        elif m["struck"] is not None:
            out.append(f"<s>{inline(m['struck'], links)}</s>")
        else:
            out.append(f"<i>{inline(m['star'] or m['under'], links)}</i>")
    out.append(escape(text[last:]))
    return "".join(out)


def cells(line):
    line = line.strip().removeprefix("|")
    line = line[:-1] if line.endswith("|") and not line.endswith("\\|") else line
    return [inline(c.strip()) for c in re.split(r"(?<!\\)\|", line)]


def parse(text):
    """The blocks of TEXT. An answer still being written parses too: an open code fence runs to the end."""
    lines = text.replace("\r\n", "\n").expandtabs(4).split("\n")
    blocks, paragraph, quote, i = [], [], [], 0
    item = None  # the list item that following indented lines belong to: (block, its lines, indent)

    def close():
        nonlocal item
        if paragraph:
            blocks.append(Block("text", inline("\n".join(paragraph))))
            paragraph.clear()
        if quote:
            blocks.append(Block("quote", inline("\n".join(quote).strip())))
            quote.clear()
        if item:
            block, texts, _ = item
            task = TASK.match(texts[0])
            if task:
                block.mark = "☐" if task[1] == " " else "☑"
                texts[0] = texts[0][task.end():]
            block.text = inline("\n".join(texts))
            item = None

    while i < len(lines):
        line = lines[i]
        i += 1
        if fence := FENCE.match(line):
            close()
            indent, code = len(fence[1]), []
            end = re.compile(rf"^\s*{re.escape(fence[2][0])}{{{len(fence[2])},}}\s*$")
            while i < len(lines) and not end.match(lines[i]):
                code.append(lines[i][min(indent, len(lines[i]) - len(lines[i].lstrip())):])
                i += 1
            i += 1
            blocks.append(Block("code", "\n".join(code), mark=fence[3]))
        elif not line.strip():
            close()
        elif heading := HEADING.match(line):
            close()
            blocks.append(Block("heading", inline(heading[2]), level=len(heading[1])))
        elif RULE.match(line):
            close()
            blocks.append(Block("rule"))
        elif line.lstrip().startswith(">"):
            if not quote:
                close()
            quote.append(line.lstrip()[1:].removeprefix(" "))
        elif "|" in line and i < len(lines) and "|" in lines[i] and DIVIDER.match(lines[i]):
            close()
            rows = [cells(line)]
            i += 1
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(cells(lines[i]))
                i += 1
            width = len(rows[0])
            blocks.append(Block("table", rows=[(r + [""] * width)[:width] for r in rows]))
        elif found := ITEM.match(line):
            close()
            mark = "•" if found[2] in "-*+" else found[2]
            block = Block("item", level=min(len(found[1]) // 2, 6), mark=mark)
            blocks.append(block)
            item = block, [found[3]], len(found[1])
        elif item:
            item[1].append(line.strip())
        elif quote:
            quote.append(line)
        else:
            paragraph.append(line.strip())
    close()
    return blocks
