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

# How long to wait for the test-completion marker to show up in the debug log.
# Keep this timeout big enough otherwise there might not be enough time to
# analyze / wait for logs under heavy load
COMPLETION_MARKER_TIMEOUT_SECS = 60.0
COMPLETION_MARKER_POLL_INTERVAL_SECS = 0.02

# Abort a test early when no progress is made for this many seconds
STALL_TIMEOUT_SECS = 10.0

# Timeout of worker that does not stop in time is reported as failed
WORKER_JOIN_TIMEOUT_SECS = 5.0

# Legacy/unsafe `retry` analyze mode
MAX_RETRY_ATTEMPTS = 10

QEMU_SHUTDOWN_TIMEOUT_SECS = 5.0
