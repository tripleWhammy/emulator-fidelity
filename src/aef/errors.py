"""Exit codes and the tool-error exception."""

EXIT_OK = 0
EXIT_LIMIT = 1
EXIT_TOOL = 2


class AefError(Exception):
    """A tool error (bad input, missing Docker, suite commit mismatch). `aef` prints it and exits 2."""
