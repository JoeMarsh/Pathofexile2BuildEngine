"""Every published score weighs the calculation and the fights alike."""
import re
from pathlib import Path

from poe2_engine import scoring

SWAPPED = re.compile(r"0?\.55 \* .*0?\.45 \* .*sim")


def test_no_module_swaps_the_weights_of_calculation_and_fights():
    """The starter and mid game checkpoints once had 0.55 and 0.45 the wrong way round, and their lists sorted by it."""
    assert scoring.joint_fitness(50., 60.) == 55.5
    found = [f"{path.name}:{n}" for path in Path(scoring.__file__).parent.glob("*.py") if path.name != "scoring.py"
             for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if SWAPPED.search(line)]
    assert not found
