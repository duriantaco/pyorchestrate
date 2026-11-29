import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from stagehands.daemon import Service
from stagehands.errors import OrchestrateError


@unittest.skipUnless(shutil.which("git"), "Git is required to register test repositories")
class WorkflowApplyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.service = Service(root / "state")
        self.addAsyncCleanup(self.service.close)
        for alias in ("api", "web"):
            checkout = root / alias
            subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)
            self.service.store.add_repo(alias, checkout)
        self.plan = {
            "task": "checkout-v2",
            "repo": "api",
            "agents": {
                "implementer": {
                    "provider": "codex",
                    "prompt": "Update the checkout API.",
                    "expected_outcome": "The API tests pass.",
                },
                "reviewer": {
                    "provider": "claude",
                    "repo": "web",
                    "prompt": "Review the checkout integration.",
                    "expected_outcome": "Summarize the test findings.",
                },
            },
        }

    async def apply(self):
        return await self.service.dispatch("workflow.apply", self.plan)

    async def test_independent_roles_use_saved_assignments_without_starting(self):
        first = await self.apply()
        self.assertEqual(first["task"], "checkout-v2")
        self.assertEqual(first["handoffs"], [])
        implementer, reviewer = first["roles"]
        self.assertEqual((implementer["repo"], reviewer["repo"]), ("api", "web"))
        self.assertEqual(implementer["assignment"], "Update the checkout API.\n\nExpected outcome:\nThe API tests pass.")
        self.assertEqual([role["trigger_mode"] for role in first["roles"]], ["manual", "manual"])
        self.assertEqual({role["state"] for role in await self.service.dispatch("ps", {})}, {"unstarted"})
        self.assertTrue(all(role["worktree_id"] is None for role in first["roles"]))
        before = self.service.store.events()
        self.assertEqual(await self.apply(), first)
        self.assertEqual(self.service.store.events(), before)

    async def test_manual_and_automatic_links_set_only_the_reviewers_policy(self):
        self.plan["handoffs"] = [
            {"from": "implementer", "to": "reviewer", "wake": "on-handoff"},
            {"from": "reviewer", "to": "implementer"},
        ]
        first = await self.apply()
        self.assertEqual([role["trigger_mode"] for role in first["roles"]], ["manual", "on_event"])
        self.assertEqual([link["wake_policy"] for link in first["handoffs"]], ["on-handoff", "manual"])
        self.assertEqual({role["state"] for role in await self.service.dispatch("ps", {})}, {"unstarted"})
        self.assertEqual(await self.apply(), first)

    async def test_unknown_repository_rolls_back_new_task_roles_and_events(self):
        self.plan["agents"]["reviewer"]["repo"] = "missing"
        before = self.service.store.events()
        with self.assertRaisesRegex(OrchestrateError, "Unknown repository.*missing"):
            await self.apply()
        self.assertEqual(await self.service.dispatch("task.list", {}), [])
        self.assertEqual(self.service.store.roles(), [])
        self.assertEqual(self.service.store.events(), before)

    async def test_conflicts_preserve_existing_content_and_rolled_back_changes(self):
        self.plan["handoffs"] = [{"from": "implementer", "to": "reviewer"}]
        original = await self.apply()
        before = self.service.store.events()
        self.plan["agents"]["another"] = {
            "provider": "codex",
            "prompt": "Check compatibility.",
            "expected_outcome": "Report any breaking change.",
        }
        self.plan["handoffs"][0]["wake"] = "on-handoff"
        with self.assertRaisesRegex(OrchestrateError, "conflicts with saved settings.*trigger_mode"):
            await self.apply()
        self.assertEqual(self.service.store.roles(), original["roles"])
        self.assertEqual(self.service.store.events(), before)

        self.plan["handoffs"][0]["wake"] = "manual"
        self.service.routing.unlink("checkout-v2/implementer", "checkout-v2/reviewer")
        before = self.service.store.events()
        with self.assertRaisesRegex(OrchestrateError, "conflicts with the saved link"):
            await self.apply()
        self.assertEqual(self.service.store.roles(), original["roles"])
        self.assertEqual(self.service.store.events(), before)

    async def test_apply_pins_base_ref_and_orders_shared_read_only_checkout(self):
        repo = Path(self.service.store.repos()[0]["path"])
        (repo / "version.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "version.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "-c", "commit.gpgsign=false", "commit", "-qm", "v1"],
            check=True,
        )
        v1 = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        (repo / "version.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "version.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "-c", "commit.gpgsign=false", "commit", "-qm", "v2"],
            check=True,
        )

        # Declare reviewer BEFORE implementer to verify topological creation order.
        plan = {
            "task": "pinned",
            "repo": "api",
            "agents": {
                "reviewer": {
                    "provider": "claude",
                    "access": "read",
                    "checkout_of": "implementer",
                    "model": "sonnet",
                    "prompt": "Review v1.",
                    "expected_outcome": "Findings.",
                },
                "implementer": {
                    "provider": "codex",
                    "base": v1,
                    "model": "gpt-5",
                    "prompt": "Work on v1.",
                    "expected_outcome": "Patch.",
                },
            },
        }
        applied = await self.service.dispatch("workflow.apply", plan)
        reviewer, implementer = applied["roles"]
        self.assertEqual(reviewer["access"], "read")
        self.assertEqual(reviewer["checkout_of"], "pinned/implementer")
        self.assertEqual(implementer["base_ref"], v1)
        self.assertEqual(implementer["model"], "gpt-5")
        # Re-applying before provisioning is idempotent.
        self.assertEqual(await self.service.dispatch("workflow.apply", plan), applied)

        # Provision worktree and confirm it is pinned to v1 rather than HEAD (v2).
        worktree = self.service.store.ensure_worktree(implementer)
        self.assertEqual((Path(worktree["path"]) / "version.txt").read_text(encoding="utf-8"), "v1\n")
        self.assertEqual(worktree["base_ref"], v1)
        # Re-applying after provisioning preserves the worktree and emits no new events.
        before = self.service.store.events()
        reapplied = await self.service.dispatch("workflow.apply", plan)
        self.assertEqual(reapplied["roles"][1]["worktree_id"], worktree["id"])
        self.assertEqual(self.service.store.events(), before)
