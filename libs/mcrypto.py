"""Legacy import for the shared QD cryptography module."""

import sys

from libs._utils import crypto

# Both paths must resolve to the same mutable module for lazy backend state
# and applications that replace providers through the historical import.
sys.modules[__name__] = crypto
