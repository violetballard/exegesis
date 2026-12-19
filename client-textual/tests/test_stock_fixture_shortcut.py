import importlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from exegesis_textual.actions.registry import app_action_specs, tool_action_specs
from exegesis_textual.layout.shell import QualShellApp

main = importlib.import_module("exegesis_textual.app.main")


class StockShortcutTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        state = self.root / ".codex/shell/stock-fixture/state.json"
        state.parent.mkdir(parents=True)
        self.target = self.root / "sqlite-stock-test"
        state.write_text(json.dumps({"target": str(self.target)}))
        self.app = SimpleNamespace(_repo_root=lambda: self.root, _project_root=self.target,
                                   _set_status=Mock(), push_screen_wait=AsyncMock(return_value="reset"),
                                   _save_and_exit=AsyncMock())
        env = patch.dict(os.environ, {"EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "1", "EXEGESIS_TEXTUAL_RELEASE_MODE": "0"})
        env.start()
        self.addCleanup(env.stop)

    async def test_confirmation_requests_shutdown_not_live_reset(self):
        await QualShellApp._confirm_stock_fixture_reset(self.app)
        self.app._save_and_exit.assert_awaited_once_with("reset_stock_fixture")

    async def test_cancel_and_escape_leave_project_open(self):
        for answer in ("cancel", None):
            self.app.push_screen_wait.return_value = answer
            await QualShellApp._confirm_stock_fixture_reset(self.app)
        self.app._save_and_exit.assert_not_awaited()

    async def test_other_project_cannot_reset(self):
        self.app._project_root = self.root / "other"
        await QualShellApp._confirm_stock_fixture_reset(self.app)
        self.app.push_screen_wait.assert_not_awaited()
        self.app._save_and_exit.assert_not_awaited()

    async def test_release_disables_both_actions_even_with_dev_environment(self):
        with patch.dict(os.environ, {"EXEGESIS_TEXTUAL_RELEASE_MODE": "1"}):
            for action in ("restart_exegesis", "reset_stock_fixture"):
                self.assertFalse(QualShellApp.check_action(self.app, action, ()))
            await QualShellApp._confirm_stock_fixture_reset(self.app)
        self.app.push_screen_wait.assert_not_awaited()

    def test_registry_visibility_and_shortcut(self):
        hidden = {"restart_exegesis", "reset_stock_fixture"}
        self.assertFalse(hidden & {s.id for s in app_action_specs()})
        self.assertFalse(hidden & {s.id for s in tool_action_specs()})
        specs = {s.id: s for s in app_action_specs(include_local_developer=True)}
        self.assertEqual(specs["reset_stock_fixture"].shortcut, "ctrl+alt+r")

    def test_exit_protocol_is_developer_only(self):
        with patch.object(main, "QualShellApp") as app:
            app.return_value.run.return_value = "reset_stock_fixture"
            self.assertEqual(main.main([]), 76)
            with patch.dict(os.environ, {"EXEGESIS_TEXTUAL_RELEASE_MODE": "1"}):
                self.assertEqual(main.main([]), 0)
                app.return_value.run.return_value = "restart"
                self.assertEqual(main.main([]), 0)

    def test_launcher_resets_after_exit_then_relaunches(self):
        runtime = self.root / "fake-python"
        runtime.write_text('''#!/bin/sh
if [ "$1" = "-" ]; then exit 0; fi
if [ "$1" = "-m" ]; then
  echo app >> "$TEST_EVENTS"
  if [ ! -f "$TEST_MARKER" ]; then touch "$TEST_MARKER"; exit 76; fi
  exit 0
fi
echo reset >> "$TEST_EVENTS"
exit 0
''')
        runtime.chmod(0o700)
        events = self.root / "events"
        launcher = Path(__file__).resolve().parents[2] / "scripts/run-textual-shell.sh"
        env = dict(os.environ, EXEGESIS_ROOT_DIR=str(self.root), EXEGESIS_TEXTUAL_PYTHON=str(runtime),
                   TEST_EVENTS=str(events), TEST_MARKER=str(self.root / "marker"))
        subprocess.run(["bash", str(launcher)], env=env, check=True, capture_output=True, timeout=10)
        self.assertEqual(events.read_text().splitlines(), ["app", "reset", "app"])
