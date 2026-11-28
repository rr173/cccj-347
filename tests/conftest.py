import os
import tempfile

# The app module creates a default app at import time.  Point it at a throwaway
# file so importing the test suite never touches a workspace database.
os.environ.setdefault(
    "TASTING_DB", os.path.join(tempfile.mkdtemp(prefix="tasting-import-"), "t.sqlite3")
)
