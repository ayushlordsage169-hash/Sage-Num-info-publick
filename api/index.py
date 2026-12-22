"""Vercel entrypoint.

Vercel looks for a WSGI callable named `app` inside api/. The real application
lives one level up, so make the project root importable first.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app  # noqa: E402,F401
