import curses
import unittest
from unittest.mock import Mock, call, patch

from stagehands.board_input import Cancelled
from stagehands.client import RequestFailed
from stagehands.terminal import _approval_action


class Screen:
    def __init__(self, keys):
        self.keys = iter(keys)
        self.lines = []

    def getmaxyx(self):
        return 24, 54

    def getch(self):
        return next(self.keys)

    def addnstr(self, row, column, text, width, attributes):
        self.lines.append(text)

    def erase(self):
        pass

    def refresh(self):
        pass


class BoardApprovalTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("stagehands.terminal.curses.has_colors", return_value=False))
        self.row = {"selector": "feature/agent", "session_id": "active-session"}
        self.approval = {
            **self.row,
            "id": "pending-request",
            "method": "claude/permission/request",
            "details": {"tool_name": "Bash", "input": {"command": "printf hello"}},
        }
        self.client = Mock()

    def test_enter_defaults_to_cancel(self):
        self.client.call.return_value = [self.approval]
        screen = Screen([10])
        with self.assertRaises(Cancelled):
            _approval_action(screen, self.client, self.row)
        self.assertIn("Claude permission for Bash", screen.lines)
        self.assertIn('    "command": "printf hello"', screen.lines)
        self.client.call.assert_called_once_with("approvals.list", autostart=False)

    def test_decision_is_scoped_to_the_selected_request_and_session(self):
        self.client.call.return_value = [
            {**self.approval, "id": "stale-request", "session_id": "previous-session"},
            {**self.approval, "id": "other-request", "selector": "feature/reviewer"},
            self.approval,
        ]
        action = _approval_action(Screen([curses.KEY_LEFT, 10]), self.client, self.row)
        self.assertEqual(action(), "Request denied.")
        self.assertEqual(self.client.call.call_args_list, [
            call("approvals.list", autostart=False),
            call("approvals.resolve", {
                **self.row, "approval_id": "pending-request", "decision": "deny",
            }, autostart=False),
        ])

    def test_expired_request_is_not_retried(self):
        self.client.call.side_effect = [
            [self.approval], RequestFailed("No pending approval", "request_failed"),
        ]
        action = _approval_action(Screen([curses.KEY_RIGHT, 10]), self.client, self.row)
        with self.assertRaisesRegex(RequestFailed, "No pending approval"):
            action()
        self.assertEqual(self.client.call.call_count, 2)
