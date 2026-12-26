#!/usr/bin/env python3
"""Run the product's unprivileged policy and client regression suites."""
from pathlib import Path
import sys
import unittest

tests = Path(__file__).resolve().parents[1] / "source/tests"
sys.path.insert(0, str(tests))
modules = ("policy_cases", "personal_guarantee", "interactive_policy", "review_cases",
           "interactive_experience", "primary_sessions", "device_safety", "window_receipts", "native_records", "submit_cli", "cli_completion", "access_modes",
           "reference_queue", "capacity", "test_unified", "allocation_api", "container_jobs", "portal", "memory_cases", "resets", "replacement_cases")
suite = unittest.defaultTestLoader.loadTestsFromNames(modules)
sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
