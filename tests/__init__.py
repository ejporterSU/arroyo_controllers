"""Test suite. Runs with no hardware and no third-party test runner:

    python -m unittest discover -s tests -t .
"""

import logging

# The transport logs a warning every time it recovers from a desync, which is
# correct behaviour and exactly what several tests provoke on purpose. Keep it
# out of the test output.
logging.getLogger("arroyoctl").setLevel(logging.CRITICAL)
logging.getLogger("arroyoctl").addHandler(logging.NullHandler())
