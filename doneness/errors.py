"""Exit codes and exception types.

One table of exit codes serves the whole tool. The rule that matters most: an internal failure is never
reported with a code that reads as a verdict.
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_NOT_DONE = 1
EXIT_USAGE = 2
EXIT_UNPROVEN = 3
EXIT_ESCALATED = 4
EXIT_ABORTED = 5
EXIT_INTERNAL = 70
EXIT_BUSY = 75
EXIT_GUARD_KILLED = 124
EXIT_SIGINT = 130
EXIT_SIGTERM = 143


class DonenessError(Exception):
    """Base class for failures that have a clear message and a fixed exit code."""

    exit_code = EXIT_INTERNAL


class UsageError(DonenessError):
    """The caller asked for something that cannot be done as asked."""

    exit_code = EXIT_USAGE


class ConfigError(UsageError):
    """The configuration is invalid. The message names the offending key."""


class BusyError(DonenessError):
    """Another process holds the workspace lock, or no run slot is free."""

    exit_code = EXIT_BUSY


class GitError(DonenessError):
    """A git command failed in a way the caller did not anticipate."""

    exit_code = EXIT_USAGE


class PatchError(DonenessError):
    """An in-place experiment could not be set up. Nothing was changed."""

    exit_code = EXIT_USAGE


class PatchConflict(PatchError):
    """Something else wrote to a file while it was patched, so it was not overwritten."""


class Terminated(BaseException):
    """Raised in the main thread by the SIGTERM handler, so that ``finally`` blocks run.

    It derives from BaseException for the same reason KeyboardInterrupt does: no ``except Exception`` between
    the signal and the top level may swallow it.
    """


class DeadlineReached(BaseException):
    """Raised in the main thread when the time given to ``util.deadline`` is up."""
