"""Pytest configuration for the SIR Management System test suite."""
from __future__ import annotations

import os

# Provide a test-only session secret before app.py is imported.
os.environ.setdefault("SESSION_SECRET", "pytest-session-secret-only")
