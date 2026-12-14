"""Lets the tests run from the repo root too (python3 -m unittest tests.test_kb):
they import their shared fixture as plain `helpers`."""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
