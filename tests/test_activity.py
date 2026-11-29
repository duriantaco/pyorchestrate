from datetime import datetime, timezone
import unittest

from stagehands.activity import format_elapsed, project


def event(kind, seconds, payload=None, *, turn="turn-a", actor="operator"):
    return {
        "event": kind,
        "turn_id": turn,
        "actor_id": actor,
        "timestamp": f"2026-11-27T12:00:{seconds:02d}+00:00",
        "payload": payload or {},
    }


def item(kind, seconds, id="tool-a", turn="turn-a", **fields):
    return event(kind, seconds, {"item": {"type": "commandExecution", "id": id, **fields}}, turn=turn)


class ActivityTests(unittest.TestCase):
    def test_running_command_and_duration(self):
        projection = project([
            event("turn.started", 2),
            item("item.started", 3, command="python -m unittest"),
        ], role={"state": "working"})

        current = projection.current
        self.assertEqual(current.label, "Running command")
        self.assertEqual(current.detail, "python -m unittest")
        self.assertEqual(format_elapsed(current.elapsed(datetime(2026, 11, 27, 12, 0, 10, tzinfo=timezone.utc))), "7s")

    def test_tool_lifecycle_is_grouped_by_turn_and_item(self):
        projection = project([
            event("turn.started", 2),
            item("item.started", 3, command="python -m unittest"),
            item("item.completed", 6, exitCode=1, durationMs=2300, aggregatedOutput="private command output"),
            item("item.completed", 6, exitCode=1, durationMs=2300),
            event("turn.completed", 7),
            event("turn.started", 8, turn="turn-b"),
            item("item.started", 9, turn="turn-b", command="true"),
        ], role={"state": "working"})

        self.assertEqual([entry.label for entry in projection.entries], [
            "Turn started", "Command failed", "Turn completed", "Turn started", "Running command",
        ])
        command = projection.entries[1]
        self.assertEqual(command.detail, "python -m unittest · exit 1")
        self.assertEqual(command.status, "failed")
        self.assertEqual(command.elapsed(), 2.3)
        self.assertEqual(projection.entries[2].elapsed(), 5)
        self.assertEqual(projection.current.detail, "true")
        self.assertNotIn("private command output", repr(projection))

    def test_waiting_for_approval_and_recording_decline(self):
        events = [event("turn.started", 2), event("approval.requested", 3, {"id": "approval"})]
        view = project(events, role={"state": "waiting"})
        self.assertEqual(view.current.label, "Waiting for approval")
        self.assertEqual(view.current.timestamp, events[-1]["timestamp"])

        events.append(event("approval.resolved", 4, {"id": "approval", "decision": "decline"}))
        view = project(events, role={"state": "working"})
        self.assertEqual(view.current.label, "Working")
        self.assertEqual(view.entries[-1].label, "Denied")

    def test_interrupted_turn_clears_unfinished_items(self):
        view = project([
            event("turn.started", 2),
            item("item.started", 3, command="sleep 2"),
            event("turn.interrupted", 4, {"reason": "daemon restarted"}),
        ], role={"state": "recoverable"})

        self.assertIsNone(view.current)
        self.assertEqual(view.entries[-2].label, "Tool result unavailable")
        self.assertEqual(view.entries[-2].status, "info")
        self.assertEqual(view.entries[-1].detail, "daemon restarted")

    def test_pending_handoff_is_visible_before_the_recipient_session_starts(self):
        handoff = {
            "id": "handoff", "source": "task/implementation", "target": "task/review",
            "created_at": "2026-11-27T12:00:01+00:00", "state": "pending",
        }
        view = project([], role={"state": "unstarted"}, inbox=[handoff])

        self.assertEqual(view.current.label, "Handoff pending")
        self.assertEqual(view.entries[0].detail, "task/implementation → task/review")

        handoff["state"] = "delivered"
        view = project([
            event("handoff.delivered", 3, {"handoff_id": "handoff"}),
        ], role={"state": "idle"}, inbox=[handoff], has_incoming_link=True)
        self.assertEqual(view.current.label, "Waiting for handoff")
        self.assertEqual([entry.label for entry in view.entries], ["Handoff received in inbox", "Handoff delivered"])
        self.assertEqual(view.entries[0].detail, view.entries[1].detail)

    def test_newest_pending_handoff_is_independent_of_inbox_order(self):
        newer = {"id": "newer", "state": "pending", "created_at": "2026-11-27T12:00:02+00:00", "source": "task/api"}
        older = {"id": "older", "state": "pending", "created_at": "2026-11-27T12:00:01+00:00", "source": "task/ui"}
        view = project([], role={"state": "idle"}, inbox=[newer, older])
        self.assertEqual(view.current.detail, "task/api")

    def test_old_and_unknown_items_leave_provider_payload_out_of_view(self):
        view = project([
            event("item.completed", 5, {"item": {"type": "future", "secret": "ignore"}}),
            item("item.completed", 6, type="toolCall", name="Read", path="src/main.py"),
        ])
        self.assertEqual(len(view.entries), 1)
        self.assertEqual(view.entries[0].detail, "Read · src/main.py")
        self.assertIsNone(view.entries[0].elapsed())
