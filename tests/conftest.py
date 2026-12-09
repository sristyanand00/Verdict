"""Fixtures shared by every test module.

pg_dsn, pg_store: PostgreSQL test databases (tests/pg_fixtures.py).
env: an app with a logged-in analyst (tests/test_api.py); uploads: an upload folder.
"""

import atexit
import os
import shutil
import tempfile

# Importing verdict.api.main builds the module-level app from the environment,
# which opens data/app.db in the repo. Tests build their own apps on temporary
# stores, so point the import-time one at a throwaway file instead.
if "VERDICT_APP_DB" not in os.environ:
    _scratch = tempfile.mkdtemp(prefix="verdict-tests-")
    os.environ["VERDICT_APP_DB"] = os.path.join(_scratch, "app.db")
    atexit.register(shutil.rmtree, _scratch, ignore_errors=True)

from tests.pg_fixtures import pg_dsn, pg_store  # noqa: F401
from tests.test_api import env  # noqa: F401
from tests.test_upload_limits import uploads  # noqa: F401
