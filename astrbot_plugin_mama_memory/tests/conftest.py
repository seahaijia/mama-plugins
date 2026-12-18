import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASTRBOT_ROOT = Path(os.environ.get("ASTRBOT_ROOT") or (ROOT.parent / "astrbot"))
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ASTRBOT_ROOT))
