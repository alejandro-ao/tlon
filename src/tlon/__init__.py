"""Run, resume and schedule autonomous agents on coding-agent harnesses."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("tlon")
except PackageNotFoundError:  # running from a checkout that isn't installed
    __version__ = "0.0.0"


class AgentError(Exception):
    """A user-facing error: printed without a traceback."""
