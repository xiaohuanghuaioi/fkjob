import sys
from pathlib import Path

bundle_root = getattr(sys, "_MEIPASS", None)
EXTENSION_DIR = (
    Path(bundle_root) if bundle_root else Path(__file__).resolve().parents[4]
) / "extension"
