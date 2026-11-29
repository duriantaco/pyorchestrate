from contextlib import redirect_stdout
import curses
import io
import unittest

from stagehands.board_input import Cancelled, edit


class Screen:
    def __init__(self, keys, width=20):
        self.keys = iter(keys)
        self.width = width
        self.rows = {}

    def getmaxyx(self):
        return 15, self.width

    def get_wch(self):
        try:
            return next(self.keys)
        except StopIteration:
            raise curses.error("No buffered input") from None

    def erase(self):
        self.rows.clear()

    def addstr(self, row, column, text, attributes):
        self.rows[row] = text

    def move(self, row, column):
        self.cursor = (row, column)

    def refresh(self):
        pass


class BoardInputTests(unittest.TestCase):
    def test_long_input_wraps_and_allows_editing_previous_row(self):
        screen = Screen([*("a" * 24), curses.KEY_UP, "b", "\r"])
        with redirect_stdout(io.StringIO()):
            value = edit(screen, "Assignment", multiline=True)
        self.assertEqual(value, "a" * 7 + "b" + "a" * 17)
        self.assertIn(value[:17], screen.rows.values())
        self.assertIn(value[17:], screen.rows.values())

    def test_multiline_paste_and_manual_newline_wait_for_enter(self):
        paste = "  first\r\nsecond\n\tthird"
        screen = Screen([*f"\x1b[200~{paste}\x1b[201~", "\x0e", *"fourth", "\n"])
        with redirect_stdout(io.StringIO()) as output:
            value = edit(screen, "Prompt", multiline=True)
        self.assertEqual(value, "  first\nsecond\n\tthird\nfourth")
        self.assertEqual(output.getvalue(), "\x1b[?2004h\x1b[?2004l")

    def test_single_line_input_keeps_enter_and_escape_controls(self):
        screen = Screen([*"\x1b[200~repo\nname\x1b[201~", "\r"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(edit(screen, "Name"), "repo name")
            with self.assertRaises(Cancelled):
                edit(Screen(["\x1b"]), "Name")
