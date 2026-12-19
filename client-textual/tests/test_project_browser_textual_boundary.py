"""The project browser reaches Textual's private Tree internals only through its base."""

from __future__ import annotations

import ast
import inspect
import unittest

from textual.widgets import Tree
from textual.widgets._tree import TreeNode

from exegesis_textual.panes import project_browser_tree, wrapped_label_tree

# Underscore attributes TreeNode sets on instances in __init__, which the class
# namespace does not list.
_TREE_NODE_INSTANCE_PRIVATES = frozenset({
    "_tree", "_parent", "_id", "_label", "_line", "_expanded", "_children",
    "_hover_", "_selected_", "_allow_expand", "_updates",
})


def _textual_tree_privates() -> frozenset[str]:
    names = {
        name
        for cls in (Tree, TreeNode)
        for name in vars(cls)
        if name.startswith("_") and not name.startswith("__")
    }
    return frozenset(names | _TREE_NODE_INSTANCE_PRIVATES | {"_tree_lines_cached"})


def _module_tree(module) -> ast.Module:
    return ast.parse(inspect.getsource(module))


class ProjectBrowserTextualBoundaryTests(unittest.TestCase):
    def test_project_browser_imports_no_private_textual_module(self) -> None:
        for node in ast.walk(_module_tree(project_browser_tree)):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "textual":
                with self.subTest(module=node.module):
                    self.assertFalse(any(part.startswith("_") for part in node.module.split(".")))

    def test_project_browser_uses_no_private_tree_member(self) -> None:
        privates = _textual_tree_privates()
        used: set[str] = set()
        for node in ast.walk(_module_tree(project_browser_tree)):
            if isinstance(node, ast.Attribute):
                used.add(node.attr)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                used.add(node.name)
        self.assertEqual(sorted(used & privates), [])

    def test_wrapped_label_tree_names_the_members_it_adapts(self) -> None:
        # The adapter must still find what it wraps in this Textual version.
        for name in ("_toggle_node", "_on_click", "_tree_lines", "_build", "_render_line"):
            with self.subTest(name=name):
                self.assertTrue(hasattr(Tree, name))
        for name in ("_claim_click", "_sync_tree_lines", "_toggle_expansion"):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(wrapped_label_tree.WrappedLabelTree, name)))


if __name__ == "__main__":
    unittest.main()
