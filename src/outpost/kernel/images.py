"""The owner's environment for a real repository, and the images it may name."""

import re
from dataclasses import dataclass
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from outpost.kernel.validation import PATH_SEGMENT_PATTERN

# Installed packages. They are never part of a change.
PACKAGE_FOLDERS = ("node_modules", ".venv", "venv")
_FOLDER = re.compile(rf"\.|{PATH_SEGMENT_PATTERN}(?:/{PATH_SEGMENT_PATTERN})*")
_MAX_FOLDERS = 5


@dataclass(frozen=True)
class Image:
    reference: str
    tools: str  # What the agent is told it has.


# The owner pulls these once. The digest covers every platform of the image.
IMAGES = {
    "node-22-alpine": Image(
        "node@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400",
        "Node 22 and npm",
    ),
}


class Environment(BaseModel):
    """Set by the owner in the core. Neither the agent nor the repository can."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    image: str
    folders: tuple[str, ...] = ()  # Each holds a package-lock.json to install.

    @model_validator(mode="after")
    def supported(self) -> Self:
        if self.image not in IMAGES:
            raise ValueError("unknown image")
        if len(self.folders) > _MAX_FOLDERS or len(set(self.folders)) != len(
            self.folders
        ):
            raise ValueError("too many or repeated install folders")
        for folder in self.folders:
            if not _FOLDER.fullmatch(folder) or set(folder.split("/")) & set(
                PACKAGE_FOLDERS
            ):
                raise ValueError("invalid install folder")
        return self
