"""This module exclusively contains constants."""

import logging
import os
from pathlib import Path

LOG_LEVEL = logging.INFO

# Auto thread configuration.
AUTO_THREADS_PER_CPU = 8
AUTO_THREADS_FLOOR = 8
AUTO_THREADS_CAP = 64

SWEB_BUILD_DIR = Path(os.environ.get("TORTILLAS_BUILD_DIR", "/tmp/sweb"))
TEST_RUN_DIR = Path(f"{SWEB_BUILD_DIR}/tortillas")

TEST_FOLDER_PATH = "userspace/tests"
QEMU_VMSTATE_TAG = "tortillas"

TORTILLAS_EXPECT_PREFIX = "TORTILLAS EXPECT: "
INT_SYSCALL = 0x80
