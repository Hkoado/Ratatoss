import unittest

from ratatoss.manifest import DEFAULT_PIECE_SIZE
from ratatoss.paired_node import DEFAULT_BATCH_SIZE, batch_size_from_env, link_budget_for


class BatchBudgetTests(unittest.TestCase):
    def test_default_and_env(self):
        self.assertEqual(batch_size_from_env({}), DEFAULT_BATCH_SIZE)
        self.assertEqual(batch_size_from_env({"RATATOSS_BATCH_BYTES": str(64 * 1024**2)}), 64 * 1024**2)

    def test_rejects_invalid(self):
        for raw in ("abc", "0", "-4194304", str(DEFAULT_PIECE_SIZE + 1)):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                batch_size_from_env({"RATATOSS_BATCH_BYTES": raw})

    def test_budget_admits_every_allowed_batch(self):
        for size in (8, 16, 32, 64, 128):
            budget = link_budget_for(size * 1024**2)
            with self.subTest(size=size):
                result = budget.evaluate(size * 1024**2, remaining_lease_ms=budget.adapter_timeout_ms,
                                         remaining_adapter_ms=budget.adapter_timeout_ms)
                self.assertTrue(result.fits)

    def test_receiver_scales_timeout_to_incoming_batch(self):
        from ratatoss.paired_node import PairedAgent
        small = link_budget_for(DEFAULT_BATCH_SIZE)
        stub = type("Stub", (), {"budgets": {"direct": small}})()
        big = PairedAgent._budget_for(stub, "direct", 64 * 1024**2)
        self.assertTrue(big.evaluate(64 * 1024**2, remaining_lease_ms=big.adapter_timeout_ms,
                                     remaining_adapter_ms=big.adapter_timeout_ms).fits)
        self.assertIs(PairedAgent._budget_for(stub, "direct", DEFAULT_BATCH_SIZE), small)

    def test_default_budget_unchanged(self):
        self.assertEqual(link_budget_for(DEFAULT_BATCH_SIZE).adapter_timeout_ms, 180_000)


if __name__ == "__main__":
    unittest.main()
