"""The Exegesis application version the engine records.

Candidate records name the build that captured them (docs/M5A_TRUST_SUBSTRATE_GARDEN_PLAN.md:
"Candidate records must include ... Exegesis app version"). The packaged version
lives in pyproject.toml under [tool.briefcase]; tests/unit/test_app_version_source.py
keeps this constant equal to it.
"""

APP_VERSION = "0.1.0.dev3"
