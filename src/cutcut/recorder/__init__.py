"""Automated game demo recording backends."""

from cutcut.recorder.base import RecorderBackend
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.recorder.netcon import CS2NetconClient
from cutcut.recorder.obs import OBSRecorderClient

__all__ = ["CS2NetconClient", "CS2OBSRecorder", "OBSRecorderClient", "RecorderBackend"]
