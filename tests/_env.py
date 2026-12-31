"""Import before app: every test run gets its own empty data folder, so none can
read or change the real config, vocabulary or meetings.

Nothing here or in the tests deletes folders. Each run leaves one mt-test-*
folder in the system's temporary directory, which macOS cleans by itself."""
import logging
import os
import sys
import tempfile

# Many tests provoke failures on purpose; their tracebacks would bury a real one.
logging.getLogger("mt").addHandler(logging.NullHandler())
logging.getLogger("mt").propagate = False

if "app" not in sys.modules:
    RUN_DIR = tempfile.mkdtemp(prefix="mt-test-")
    os.environ["MT_DATA_DIR"] = os.path.join(RUN_DIR, "data")
    os.environ["MT_NO_TOKEN"] = "1"
    os.environ.pop("GROQ_API_KEY", None)
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
