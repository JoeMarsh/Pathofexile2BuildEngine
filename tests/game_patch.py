"""Which patch the skill data of the Path of Building in use belongs to, for tests whose number a patch changed."""
from poe2_engine.config import POB_SRC


def since_1_0_1() -> bool:
    """Patch 1.0.1 added the support Break Posture. No tested number decides this."""
    return '"Break Posture"' in (POB_SRC / "Data" / "Gems.lua").read_text(encoding="utf-8")
