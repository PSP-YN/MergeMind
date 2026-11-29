import re
import socket
from pathlib import Path

import pytest


def test_repository_mount_is_read_only():
    with pytest.raises(OSError):
        Path(__file__).write_text("should not be writable")


def test_network_is_disabled():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 80), timeout=1)


def test_no_new_privileges_is_enabled():
    status = Path("/proc/self/status").read_text()
    assert re.search(r"NoNewPrivs:\s+1", status)


def test_linux_capabilities_are_dropped():
    status = Path("/proc/self/status").read_text()
    assert re.search(r"CapEff:\s+0{16}", status)
