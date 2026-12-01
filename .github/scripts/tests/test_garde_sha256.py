"""The auto-merge guard is a byte-for-byte copy of the common steamicc guard.

The reference is the sha256 of
https://github.com/steamicc/wiki_steami/blob/main/.github/scripts/garde-fusion-auto.sh
Never edit the guard here: change the common source, copy it everywhere and
update every reference.
"""

import hashlib
import os
from pathlib import Path

REFERENCE = "35c146bd209a4127ede43aabed5907e6e03c67c7efb0cbc4fa2ffda4cc10515d"
GUARD = Path(__file__).resolve().parents[1] / "garde-fusion-auto.sh"


def test_guard_is_the_common_copy():
    assert hashlib.sha256(GUARD.read_bytes()).hexdigest() == REFERENCE


def test_guard_is_executable():
    assert os.access(str(GUARD), os.X_OK)
