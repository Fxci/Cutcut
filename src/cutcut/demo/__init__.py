"""CS2 .dem parsing and highlight detection subsystem."""

from cutcut.demo.detector import detect_highlights
from cutcut.demo.parser import CS2DemoParser, parse_demo

__all__ = ["CS2DemoParser", "detect_highlights", "parse_demo"]
