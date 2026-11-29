"""Workflow templates and their YAML validation."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from stagehands.errors import OrchestrateError
from stagehands.workflow import load_workflow, parse_workflow, write_template


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "stagehands.yaml"

    def test_generated_template_creates_independent_roles_and_preserves_existing_file(self):
        self.assertEqual(write_template(self.path, repo="web"), self.path)
        original = self.path.read_text(encoding="utf-8")
        workflow = load_workflow(self.path)
        self.assertEqual(workflow.task, "example")
        self.assertEqual([agent.provider for agent in workflow.agents], ["codex", "claude"])
        self.assertEqual([agent.repo for agent in workflow.agents], ["web", "web"])
        self.assertEqual(workflow.handoffs, ())
        self.assertIn(workflow.agents[0].expected_outcome, workflow.agents[0].assignment)
        with self.assertRaisesRegex(OrchestrateError, "already exists"):
            write_template(self.path, repo="api")
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_yaml_applies_repo_overrides_and_explicit_routes(self):
        self.path.write_text(
            "task: release\n"
            "agents:\n"
            "  implementer:\n"
            "    provider: codex\n"
            "    repo: api\n"
            "    prompt: |\n"
            "      Edit the response.\n"
            "      Run its tests.\n"
            "    expected_outcome: Passing tests.\n"
            "  reviewer:\n"
            "    provider: claude\n"
            "    prompt: Review the change.\n"
            "    expected_outcome: Findings with file names.\n"
            "handoffs:\n"
            "  - from: implementer\n"
            "    to: reviewer\n",
            encoding="utf-8",
        )
        workflow = load_workflow(self.path, repo="web")
        self.assertEqual(workflow.agents[0].assignment,
                         "Edit the response.\nRun its tests.\n\nExpected outcome:\nPassing tests.")
        self.assertEqual(workflow.agents[1].repo, "web")
        self.assertEqual(workflow.as_payload()["handoffs"], [
            {"from": "implementer", "to": "reviewer", "wake": "manual"},
        ])
        self.assertEqual(parse_workflow(workflow.as_payload()), workflow)

    def test_missing_repo_and_unknown_link_are_rejected_before_apply(self):
        write_template(self.path)
        with self.assertRaisesRegex(OrchestrateError, "Set a repository alias"):
            load_workflow(self.path)
        payload = load_workflow(self.path, repo="web").as_payload()
        payload["handoffs"] = [{"from": "implementer", "to": "missing", "wake": "on-handoff"}]
        with self.assertRaisesRegex(OrchestrateError, "declared under agents"):
            parse_workflow(payload)
        payload["handoffs"] = [{"from": "implementer", "to": "reviewer", "wake": "on-handoff"}]
        self.assertEqual(parse_workflow(payload).handoffs[0].wake, "on-handoff")

    def test_duplicate_yaml_keys_fail(self):
        write_template(self.path, repo="web")
        self.path.write_text(self.path.read_text(encoding="utf-8") + "\ntask: second\n", encoding="utf-8")
        with self.assertRaisesRegex(OrchestrateError, "Duplicate YAML key"):
            load_workflow(self.path)

    def test_extended_agent_fields_access_checkout_of_model_and_base(self):
        payload = {
            "task": "rsi-v2",
            "repo": "method",
            "agents": {
                "reviewer": {
                    "provider": "claude",
                    "access": "read",
                    "checkout_of": "improver",
                    "model": "sonnet",
                    "prompt": "Inspect the proposed patch.",
                    "expected_outcome": "Structured review.",
                },
                "improver": {
                    "provider": "codex",
                    "base": "HEAD~1",
                    "model": "gpt-5",
                    "prompt": "Improve the workflow.",
                    "expected_outcome": "Updated workflow commit.",
                },
            },
        }
        workflow = parse_workflow(payload)
        reviewer, improver = workflow.agents
        self.assertEqual(reviewer.access, "read")
        self.assertEqual(reviewer.checkout_of, "improver")
        self.assertEqual(reviewer.repo, "method")
        self.assertEqual(reviewer.model, "sonnet")
        self.assertEqual(improver.base, "HEAD~1")
        self.assertEqual(improver.model, "gpt-5")
        self.assertEqual(parse_workflow(workflow.as_payload()), workflow)

        # Reject invalid combinations: write escalation from read-only, base with checkout_of, cycle.
        bad_escalation = {
            "task": "bad",
            "repo": "method",
            "agents": {
                "reader": {
                    "provider": "codex",
                    "access": "read",
                    "prompt": "Read only.",
                    "expected_outcome": "Notes.",
                },
                "writer": {
                    "provider": "claude",
                    "access": "write",
                    "checkout_of": "reader",
                    "prompt": "Try writing.",
                    "expected_outcome": "Fail.",
                },
            },
        }
        with self.assertRaisesRegex(OrchestrateError, "cannot request write access"):
            parse_workflow(bad_escalation)

        bad_base = {
            "task": "bad",
            "repo": "method",
            "agents": {
                "a": {"provider": "codex", "prompt": "A", "expected_outcome": "A"},
                "b": {"provider": "claude", "checkout_of": "a", "base": "HEAD", "prompt": "B", "expected_outcome": "B"},
            },
        }
        with self.assertRaisesRegex(OrchestrateError, "base cannot be combined with checkout_of"):
            parse_workflow(bad_base)
