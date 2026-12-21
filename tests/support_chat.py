import json
from copy import deepcopy
from pathlib import Path
from typing import Any

TRACE = json.loads((Path(__file__).parent / "fixtures/opencode/trace.json").read_text())


def request(index: int) -> dict[str, Any]:
    return deepcopy(TRACE["calls"][index]["request"] | {"tools": TRACE["tools"]})
