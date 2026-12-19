"""Compatibility import path for the command-name lookups.

The lookups live in command_lookup; this module re-exports them, as the same
objects, for the test and script modules that import
exegesis_engine.api.commands.catalog by path.  The Milestone 3 demo-path
contract generator that used to be defined here is now test support
(tests/unit/command_demo_path_contract.py): no product path called it.
"""

from exegesis_engine.api.commands import command_lookup as _command_lookup
from exegesis_engine.api.commands.command_lookup import *  # noqa: F401,F403

__all__ = list(_command_lookup.__all__)
