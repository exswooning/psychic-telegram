"""The seeder's own tests run in the same set-up as the rest (tests/conftest.py): a second copy of it here fell behind
twice, and once cost four minutes of waiting nobody could explain."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.conftest import _sandbox_is_unprotected, auth, db, settings  # noqa: E402,F401

# The profile seeder's fixture, shared with test_profile_sharing.py without a module-level import there (an imported
# fixture named as a test parameter reads as a redefinition to the linter).
from test_profile_seed import profile  # noqa: E402,F401
