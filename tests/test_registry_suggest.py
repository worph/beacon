import unittest

from mcp_aggregator.discovery import DiscoveryResponse
from mcp_aggregator.registry import Registry, _words

NC = "nextcloud-mcp"


def _registry() -> Registry:
    reg = Registry()
    reg.update_from_discovery(
        [
            DiscoveryResponse(
                NC,
                "",
                [{"name": "deck_get_card"}, {"name": "deck_get_card_comments"}, {"name": "deck_list_boards"}],
                "10.0.0.6",
                80,
            ),
            DiscoveryResponse("tasks", "", [{"name": "list_tasks"}, {"name": "add_task"}], "10.0.0.7", 80),
        ]
    )
    return reg


class SuggestToolsTest(unittest.TestCase):
    """The "did you mean" list is what keeps an agent from deciding a tool does not exist."""

    def setUp(self) -> None:
        self.reg = _registry()

    def test_typo_ranks_intended_tool_first(self) -> None:
        self.assertEqual(
            self.reg.suggest_tools(f"{NC}__deck_get_crad"),
            [f"{NC}__deck_get_card", f"{NC}__deck_get_card_comments", f"{NC}__deck_list_boards"],
        )

    def test_limit_caps_the_list(self) -> None:
        self.assertEqual(self.reg.suggest_tools(f"{NC}__deck_get_crad", limit=1), [f"{NC}__deck_get_card"])

    def test_dropped_word_ranks_tool_with_all_words_first(self) -> None:
        self.assertEqual(
            self.reg.suggest_tools(f"{NC}__deck_get_comments"),
            [f"{NC}__deck_get_card_comments", f"{NC}__deck_get_card"],
        )

    def test_bare_name_searches_every_server(self) -> None:
        self.assertEqual(self.reg.suggest_tools("deck_get_card")[0], f"{NC}__deck_get_card")

    def test_wrong_server_prefix_compares_bare_tool_name(self) -> None:
        self.assertEqual(self.reg.suggest_tools("nextcloud__deck_get_card")[0], f"{NC}__deck_get_card")

    def test_unrelated_server_prefix_still_finds_tool_by_bare_name(self) -> None:
        # The whole name looks nothing like nextcloud-mcp__deck_get_card; only
        # comparing the part after `__` finds it.
        suggestions = self.reg.suggest_tools("my_personal_kanban_server__deck_get_card")
        self.assertEqual(suggestions[:1], [f"{NC}__deck_get_card"])

    def test_known_server_limits_suggestions_to_that_server(self) -> None:
        # deck_get_card exists, but on another server than the one named.
        self.assertEqual(self.reg.suggest_tools("tasks__deck_get_card"), [])

    def test_exact_name_is_not_suggested_to_itself(self) -> None:
        self.assertEqual(
            self.reg.suggest_tools(f"{NC}__deck_get_card"),
            [f"{NC}__deck_get_card_comments", f"{NC}__deck_list_boards"],
        )

    def test_nothing_close_enough_suggests_nothing(self) -> None:
        self.assertEqual(self.reg.suggest_tools("nowhere__zzz"), [])
        self.assertEqual(self.reg.suggest_tools("zzz"), [])

    def test_camel_case_guess_finds_snake_case_tool(self) -> None:
        self.assertEqual(_words("commentsCardDeckGet"), {"comments", "card", "deck", "get"})
        self.assertEqual(
            self.reg.suggest_tools(f"{NC}__commentsCardDeckGet")[0], f"{NC}__deck_get_card_comments"
        )

    def test_equal_scores_are_ordered_by_name(self) -> None:
        reg = Registry()
        reg.update_from_discovery(
            [DiscoveryResponse("srv", "", [{"name": "list_b"}, {"name": "list_a"}], "10.0.0.8", 80)]
        )
        self.assertEqual(reg.suggest_tools("srv__list_c"), ["srv__list_a", "srv__list_b"])

    def test_tightest_match_ranks_before_one_with_extra_words(self) -> None:
        # Both tools contain every word of the reordered guess; the one that adds
        # no extra word must come first, although the name tie-break alone would
        # put board_card_get first.
        reg = Registry()
        reg.update_from_discovery(
            [DiscoveryResponse("kb", "", [{"name": "board_card_get"}, {"name": "card_get"}], "10.0.0.9", 80)]
        )
        self.assertEqual(reg.suggest_tools("kb__get_card"), ["kb__card_get", "kb__board_card_get"])


class SuggestServersTest(unittest.TestCase):
    def test_close_server_names_are_suggested(self) -> None:
        reg = _registry()
        self.assertEqual(reg.suggest_servers("nextcloud"), [NC])
        self.assertEqual(reg.suggest_servers("task"), ["tasks"])
        self.assertEqual(reg.suggest_servers("zzzz"), [])


class UnknownToolHintTest(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = _registry()

    def test_suggestions_when_close_names_exist(self) -> None:
        self.assertEqual(
            self.reg.unknown_tool_hint(f"{NC}__deck_get_comments"),
            f"Did you mean: {NC}__deck_get_card_comments, {NC}__deck_get_card?",
        )

    def test_known_server_points_to_server_doc(self) -> None:
        self.assertEqual(
            self.reg.unknown_tool_hint("tasks__x"),
            'Call server_doc with server_name="tasks" for its tools.',
        )

    def test_missing_separator_explains_namespacing(self) -> None:
        self.assertEqual(
            self.reg.unknown_tool_hint("zzz"),
            "Tool names are namespaced as <server>__<tool>; call overview for the list.",
        )

    def test_unknown_server_points_to_overview(self) -> None:
        self.assertEqual(self.reg.unknown_tool_hint("nowhere__zzz"), "Call overview for the list of tools.")


if __name__ == "__main__":
    unittest.main()
