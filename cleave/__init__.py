"""Cleave — a segmented, resumable download manager modelled on Internet Download Manager."""
from .engine import Download, DownloadError, RateLimiter, probe
from .manager import Manager

__all__ = ["Download", "DownloadError", "RateLimiter", "probe", "Manager"]
__version__ = "1.6.1"
