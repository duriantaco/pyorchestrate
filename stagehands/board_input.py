"""Wrapped input fields for the terminal workspace."""

from bisect import bisect_right
from contextlib import suppress
import curses
from dataclasses import dataclass
import sys
import textwrap
import unicodedata


class Cancelled(Exception):
    pass


@dataclass
class _Line:
    start: int
    text: str
    columns: list[int]


def _display(character: str, column: int, width: int) -> tuple[str, int]:
    if character == "\t":
        cells = min(width, 4 - column % 4)
        return " " * cells, cells
    if unicodedata.category(character) in ("Mn", "Me", "Cf"):
        return character, 0
    if not character.isprintable():
        return "?", 1
    cells = 2 if unicodedata.east_asian_width(character) in ("W", "F") else 1
    return (character, cells) if cells <= width else ("?", 1)


def _layout(value: str, width: int) -> list[_Line]:
    lines, characters, columns = [], [], [0]
    start = 0
    for index, character in enumerate(value):
        shown, cells = _display(character, columns[-1], width)
        newline = character == "\n"
        if newline or columns[-1] + cells > width:
            lines.append(_Line(start, "".join(characters), columns))
            start = index + 1 if newline else index
            characters, columns = [], [0]
            shown, cells = _display(character, 0, width)
        if not newline:
            characters.append(shown)
            columns.append(columns[-1] + cells)
    lines.append(_Line(start, "".join(characters), columns))
    return lines


def _draw(screen, row: int, column: int, text: str, attributes: int = 0) -> None:
    with suppress(curses.error):
        screen.addstr(row, column, text, attributes)


def _terminal_mode(enabled: bool) -> None:
    # tmux forwards a paste as a delimited byte stream when the pane requests it.
    sys.stdout.write("\x1b[?2004" + ("h" if enabled else "l"))
    sys.stdout.flush()


def _escape_matches(screen, suffix: str) -> bool:
    received = []
    for expected in suffix:
        try:
            key = screen.get_wch()
        except curses.error:
            break
        received.append(key)
        if key != expected:
            break
    else:
        return True
    for key in reversed(received):
        with suppress(curses.error):
            if isinstance(key, int):
                curses.ungetch(key)
            else:
                curses.unget_wch(key)
    return False


def _text_character(key) -> bool:
    return isinstance(key, str) and (key.isprintable() or key in ("\u200c", "\u200d"))


def _read_paste(screen, multiline: bool) -> str:
    characters = []
    while True:
        try:
            key = screen.get_wch()
        except curses.error:
            continue
        if key == "\x1b" and _escape_matches(screen, "[201~"):
            break
        if _text_character(key) or key in ("\n", "\r", "\t"):
            characters.append(key)
    value = "".join(characters).replace("\r\n", "\n").replace("\r", "\n")
    return value if multiline else value.replace("\n", " ").replace("\t", " ")


def _render(screen, label: str, value: str, cursor: int, multiline: bool) -> tuple[list[_Line], int]:
    height, width = screen.getmaxyx()
    left = int(width >= 4)
    available = max(1, width - left - 2)
    lines = _layout(value, available)
    active = bisect_right([line.start for line in lines], cursor) - 1
    line = lines[active]
    screen.erase()

    title = "stagehands / configure"
    if height >= 4:
        _draw(screen, 0, left, title[:available], curses.A_BOLD)
    labels = textwrap.wrap(label, available)[:min(2, max(0, height - 5))]
    for row, text in enumerate(labels, start=2):
        _draw(screen, row, left, text)

    first_row = 3 + len(labels) if height >= 6 else int(height >= 4)
    controls = "Enter save  Esc cancel" + ("  ^N newline" if multiline else "") + "  ^U clear"
    footer = textwrap.wrap(controls, available)[:max(0, height - first_row - 2)]
    visible = height - first_row - len(footer)
    start = max(0, active - visible + 1)
    for row, displayed in enumerate(lines[start:start + visible], start=first_row):
        _draw(screen, row, left, displayed.text, curses.A_UNDERLINE)
    for row, text in enumerate(footer, start=height - len(footer)):
        _draw(screen, row, left, text, curses.A_DIM)
    with suppress(curses.error):
        screen.move(first_row + active - start, left + line.columns[cursor - line.start])
    screen.refresh()
    return lines, active


def edit(screen, label: str, initial: str = "", *, multiline: bool = False) -> str:
    """Edit a field with visual wrapping. Enter submits and Ctrl+N adds a line."""
    value = initial
    cursor = len(value)
    with suppress(curses.error):
        curses.curs_set(1)
    with suppress(curses.error):
        # Preserve CRLF so the paste parser can normalize it to one newline.
        curses.nonl()
    _terminal_mode(True)
    try:
        while True:
            lines, active = _render(screen, label, value, cursor, multiline)
            try:
                key = screen.get_wch()
            except curses.error:
                continue
            if key in ("\n", "\r", curses.KEY_ENTER):
                return value if multiline and value.strip() else value.strip()
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b") and cursor:
                value = value[:cursor - 1] + value[cursor:]
                cursor -= 1
            elif key == curses.KEY_DC and cursor < len(value):
                value = value[:cursor] + value[cursor + 1:]
            elif key == curses.KEY_LEFT:
                cursor = max(0, cursor - 1)
            elif key == curses.KEY_RIGHT:
                cursor = min(len(value), cursor + 1)
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                target = active + (1 if key == curses.KEY_DOWN else -1)
                if 0 <= target < len(lines):
                    current, destination = lines[active], lines[target]
                    column = current.columns[cursor - current.start]
                    cursor = destination.start + bisect_right(destination.columns, column) - 1
                    if target + 1 < len(lines) and cursor == lines[target + 1].start:
                        cursor -= 1
            elif key == curses.KEY_HOME:
                cursor = 0
            elif key == curses.KEY_END:
                cursor = len(value)
            elif key == "\x15":
                value, cursor = "", 0
            else:
                if key == "\x1b":
                    if not _escape_matches(screen, "[200~"):
                        raise Cancelled()
                    text = _read_paste(screen, multiline)
                elif key == "\x0e" and multiline:
                    text = "\n"
                elif _text_character(key):
                    text = key
                else:
                    continue
                value = value[:cursor] + text + value[cursor:]
                cursor += len(text)
    finally:
        _terminal_mode(False)
        with suppress(curses.error):
            curses.curs_set(0)
        with suppress(curses.error):
            curses.nl()
