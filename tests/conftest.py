import os
import sys

# Must be set before the app modules are imported.
os.environ["TEAM_PASSCODE"] = "test-pass"
os.environ["BODHAN_API_KEY"] = "x"
os.environ["RATE_LIMIT_PER_HOUR"] = "1000"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
