"""The search pane recognises the same keyword-only prefixes as the engine.

The pane strips a recognised prefix to find the term it highlights and forwards
the query, prefix included, to the engine, which runs it keyword-only. A prefix
known to one side only would highlight a term the engine searched differently.
"""
from __future__ import annotations

import unittest

from exegesis_engine.retrieval import service
from exegesis_textual.layout import search_controller


class SearchPrefixesMatchEngineTests(unittest.TestCase):
    def test_pane_and_engine_name_the_same_prefixes(self) -> None:
        pane = {f"{prefix}:" for prefix in search_controller._SEARCH_FTS_PREFIXES}
        self.assertEqual(pane, set(service._FTS_ONLY_QUERY_PREFIXES))

    def test_strict_prefixes_are_recognised_prefixes(self) -> None:
        self.assertLessEqual(
            set(search_controller._STRICT_SEARCH_PREFIXES),
            set(search_controller._SEARCH_FTS_PREFIXES),
        )


if __name__ == "__main__":
    unittest.main()
