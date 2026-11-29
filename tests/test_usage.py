import unittest

from stagehands.usage import account_usage_update, role_usage_update, summarize_account, summarize_role, usage_summary


def _event(kind, payload, timestamp, turn_id=None):
    return {"event": kind, "payload": payload, "timestamp": timestamp, "turn_id": turn_id}


class UsageTests(unittest.TestCase):
    def test_codex_thread_snapshots_are_cumulative(self):
        events = []
        for total, last in ((33, 11), (43, 10)):
            report = role_usage_update("codex", {
                "tokenUsage": {
                    "total": {"totalTokens": total, "inputTokens": 30, "cachedInputTokens": 10},
                    "last": {"totalTokens": last, "outputTokens": 3, "reasoningOutputTokens": 2},
                    "modelContextWindow": 123000,
                },
            })
            events.append(_event("usage.role", report, str(total), "same-turn"))
        result = summarize_role("codex", events)
        self.assertEqual(result["totals"], {"total_tokens": 43, "input_tokens": 30, "cached_input_tokens": 10})
        self.assertEqual(result["last"], {"total_tokens": 10, "output_tokens": 3, "reasoning_output_tokens": 2})
        self.assertEqual(result["context_window"], 123000)
        self.assertEqual(result["as_of"], "43")
        self.assertIsNone(result["cost_usd"])

    def test_claude_sums_one_result_per_observed_turn(self):
        events = []
        for turn, output, cost in (("a", 4, 0.125), ("a", 5, 0.25), ("b", 10, 0.5)):
            report = role_usage_update("claude", {
                "usage": {"input_tokens": 2, "output_tokens": output,
                          "cache_read_input_tokens": 14, "cache_creation_input_tokens": 4},
                "modelUsage": {"example-model": {"contextWindow": 200000}},
                "total_cost_usd": cost,
            })
            events.append(_event("usage.role", report, str(output), turn))
        result = summarize_role("claude", events)
        self.assertEqual(result["observed_turns"], 2)
        self.assertEqual(result["totals"], {
            "input_tokens": 4, "output_tokens": 15, "cached_input_tokens": 28, "cache_write_input_tokens": 8,
            "total_tokens": 55,
        })
        self.assertEqual(result["last"]["total_tokens"], 30)
        self.assertEqual(result["context_window"], 200000)
        self.assertEqual(result["cost_usd"], 0.75)

    def test_codex_account_rolls_reports_forward_and_expires_windows(self):
        first = account_usage_update("codex", {"rateLimits": {
            "limitId": "codex", "limitName": "Codex",
            "primary": {"usedPercent": 17, "windowDurationMins": 300, "resetsAt": 150},
            "secondary": {"usedPercent": 70, "windowDurationMins": 10080, "resetsAt": 500},
            "credits": {"hasCredits": True, "unlimited": False, "balance": "50.12"},
        }})
        later = account_usage_update("codex", {"rateLimits": {
            "limitId": "codex", "limitName": "Codex",
            "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 150},
            "secondary": None, "credits": None,
        }})
        events = [_event("usage.account", first, "first"), _event("usage.account", later, "later")]
        result = summarize_account("codex", events, now=110)
        self.assertEqual([window["remaining_percent"] for window in result["windows"]], [75, 30])
        self.assertEqual([window["as_of"] for window in result["windows"]], ["later", "first"])
        self.assertEqual(result["credits"]["balance"], "50.12")
        rolled = summarize_account("codex", events, now=150)
        self.assertIsNone(rolled["windows"][0]["remaining_percent"])
        self.assertTrue(rolled["windows"][0]["expired"])

    def test_claude_reports_window_status_without_inventing_credit_balance(self):
        event = account_usage_update("claude", {"rate_limit_info": {
            "status": "allowed_warning", "resetsAt": 300, "rateLimitType": "five_hour", "utilization": 0.9,
            "overageStatus": "rejected", "overageResetsAt": 600,
        }})
        result = summarize_account("claude", [_event("usage.account", event, "latest")], now=200)
        five_hour, extra = result["windows"]
        self.assertEqual((five_hour["remaining_percent"], five_hour["resets_at"]), (10, 300))
        self.assertEqual(extra["status"], "rejected")
        self.assertIsNone(extra["remaining_percent"])
        self.assertIsNone(result["credits"])

    def test_missing_or_invalid_metrics_remain_unavailable(self):
        self.assertFalse(summarize_role("claude", [])["available"])
        self.assertFalse(summarize_account("codex", [])["available"])
        self.assertIsNone(role_usage_update("codex", {"tokenUsage": {"total": {"totalTokens": True}}}))
        self.assertIsNone(role_usage_update("claude", {"total_cost_usd": float("inf")}))
        self.assertIsNone(account_usage_update("claude", {"rate_limit_info": {"utilization": 2}}))
        self.assertIsNone(account_usage_update("codex", {"rateLimits": {"primary": {"usedPercent": float("nan")}}}))

    def test_summary_labels_aged_allowance_and_unavailable_data(self):
        role = summarize_role("codex", [])
        account = summarize_account("codex", [])
        self.assertEqual(usage_summary({"role": role, "account": account}), [
            "Role usage unavailable", "Account allowance unavailable",
        ])
        payload = account_usage_update("codex", {"rateLimits": {
            "limitName": "Codex", "primary": {"usedPercent": 20, "resetsAt": 60, "windowDurationMins": 300},
            "credits": {"hasCredits": True, "unlimited": False, "balance": "1.23"},
        }})
        account = summarize_account("codex", [
            _event("usage.account", payload, "1970-01-01T00:00:10Z"),
        ], now=61)
        lines = usage_summary({"role": role, "account": account})
        self.assertIn("awaiting provider refresh", lines[2])
        self.assertIn("reset was 1970-01-01 00:01:00 UTC", lines[2])
        self.assertIn("reported 1970-01-01 00:00:10 UTC", lines[2])
        self.assertEqual(lines[3], "Credit balance 1.23 · reported 1970-01-01 00:00:10 UTC")
