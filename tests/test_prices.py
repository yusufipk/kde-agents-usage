"""Check price list parsing and its cache with an invented list, without network access."""

import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "prices", Path(__file__).resolve().parents[1] / "package/contents/code/prices.py")
prices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prices)


def model(provider, inp=3e-06, outp=1.5e-05, read=1.5e-07):
    return {"litellm_provider": provider, "input_cost_per_token": inp, "output_cost_per_token": outp,
            "cache_read_input_token_cost": read}


class PriceListTests(unittest.TestCase):
    def test_gemini_prefix_is_dropped(self):
        out = prices._from_litellm({"gemini/gemini-test-1": model("gemini")})
        self.assertEqual(list(out), ["gemini-test-1"])
        for got, want in zip(out["gemini-test-1"], [3, 15, 0.15, 0, 0]):
            self.assertAlmostEqual(got, want)

    def test_plain_gemini_name_wins_in_either_order(self):
        prefixed = ("gemini/gemini-test-1", model("gemini", inp=9e-06))
        plain = ("gemini-test-1", model("vertex_ai-language-models", inp=2e-06))
        for items in ((prefixed, plain), (plain, prefixed)):
            out = prices._from_litellm(dict(items))
            self.assertEqual(list(out), ["gemini-test-1"])
            self.assertAlmostEqual(out["gemini-test-1"][0], 2)

    def test_unusable_plain_entry_does_not_hide_the_prefixed_one(self):
        out = prices._from_litellm({
            "gemini-test-1": {"litellm_provider": "gemini"},
            "gemini/gemini-test-1": model("gemini"),
        })
        self.assertAlmostEqual(out["gemini-test-1"][0], 3)

    def test_other_prefixed_names_stay_out(self):
        self.assertEqual(prices._from_litellm({
            "openrouter/google/gemini-test-1": model("openrouter"),
            "vertex_ai/gemini-test-1": model("vertex_ai-language-models"),
            "gemini/tuned/gemini-test-1": model("gemini"),
            "gemini/gemini-test-2": model("openrouter"),
            "openai/gpt-test-1": model("openai"),
        }), {})

    def store_old_list(self, cache_dir):
        old = Path(cache_dir) / "prices-v2.json"
        old.write_text(json.dumps({"fetchedAt": time.time() - 60, "triedAt": time.time() - 60,
                                   "models": {"gpt-test-1": [1, 2, 3, 4, 5]}}))
        return old

    def test_list_stored_by_an_older_version_is_replaced_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = self.store_old_list(tmp)
            with patch.object(prices, "_fetch", return_value={"gemini-test-1": [3, 15, 0.15, 0, 0]}) as fetch:
                for _ in range(2):
                    lookup, _ = prices.load(tmp)
                    self.assertAlmostEqual(lookup("gemini-test-1")[1], 15)
                    self.assertIsNone(lookup("gpt-test-1"))
            self.assertEqual(fetch.call_count, 1)
            self.assertFalse(old.exists())

    def test_older_list_stays_in_use_until_a_fetch_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = self.store_old_list(tmp)
            with patch.object(prices, "_fetch", side_effect=OSError("offline")) as fetch:
                for _ in range(2):
                    lookup, as_of = prices.load(tmp)
                    self.assertAlmostEqual(lookup("gpt-test-1")[0], 1)
                    self.assertEqual(as_of, time.strftime("%Y-%m-%d", time.localtime(json.loads(old.read_text())["fetchedAt"])))
                self.assertEqual(fetch.call_count, 1)
            self.assertTrue(old.exists())
            # The next try is due an hour later, not a day after the old fetch.
            with patch.object(prices, "_fetch", return_value={"gpt-test-1": [6, 7, 8, 9, 10]}), \
                    patch.object(prices.time, "time", return_value=time.time() + prices.RETRY_AFTER + 1):
                self.assertAlmostEqual(prices.load(tmp)[0]("gpt-test-1")[0], 6)
                self.assertAlmostEqual(prices.load(tmp)[0]("gpt-test-1")[0], 6)
            self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
