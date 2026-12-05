"""Kill-test hook, used only by the chaos and demo drivers. The engine knows nothing about it."""
import os
import signal


def maybe_crash(point, key):
    """Test hook: FT_CRASH='after_send:po,...' SIGKILLs this process at that point for a matching key."""
    for spec in filter(None, os.environ.get("FT_CRASH", "").split(",")):
        where, _, needle = spec.partition(":")
        if where == point and (key == needle[1:] if needle.startswith("=") else needle in key):
            os.kill(os.getpid(), signal.SIGKILL)
