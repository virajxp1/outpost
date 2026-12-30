"""The owner's environment for a real repository, and the images it may name."""

import re
from dataclasses import dataclass
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from outpost.kernel.validation import PATH_SEGMENT_PATTERN

# Installed packages. They are never part of a change.
PACKAGE_FOLDERS = ("node_modules", ".venv", "venv")
_FOLDER = re.compile(rf"\.|{PATH_SEGMENT_PATTERN}(?:/{PATH_SEGMENT_PATTERN})*")
_MAX_FOLDERS = 5
MAX_CHECKS = 5
# The commands stand in a public draft, one on each line of a code block.
_COMMAND = re.compile(r"(?! )[ -~]{0,199}[!-~]")
# All checks run twice per task: on the untouched base and on the change. This is the
# limit for one run, with its containers and packages. Both fit in a task's hour.
RUN_SECONDS = 900
_START_SECONDS = 30
_FOLDER_SECONDS = 90  # A real web project took up to 81 seconds.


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
    checks: tuple[str, ...] = Field(min_length=1, max_length=MAX_CHECKS)
    check_seconds: int = Field(default=300, ge=1, le=600)  # For each command.

    @field_validator("checks")
    @classmethod
    def plain_commands(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not _COMMAND.fullmatch(line) or "<!--" in line for line in value):
            raise ValueError("a check must be one line of up to 200 ASCII characters")
        return value

    @model_validator(mode="after")
    def supported(self) -> Self:
        if self.image not in IMAGES:
            raise ValueError(f"unknown image, use {' or '.join(IMAGES)}")
        if len(self.folders) > _MAX_FOLDERS or len(set(self.folders)) != len(
            self.folders
        ):
            raise ValueError("too many or repeated install folders")
        for folder in self.folders:
            if not _FOLDER.fullmatch(folder) or set(folder.split("/")) & set(
                PACKAGE_FOLDERS
            ):
                raise ValueError("invalid install folder")
        packages = _START_SECONDS + _FOLDER_SECONDS * len(self.folders)
        need = len(self.checks) * (packages + self.check_seconds)
        if need > RUN_SECONDS:
            raise ValueError(
                f"{len(self.checks)} checks of {self.check_seconds} seconds, each with "
                f"{packages} seconds to start and install, need {need} seconds, over "
                f"the {RUN_SECONDS // 60} minutes for one run. Set fewer checks or a "
                "lower check_seconds"
            )
        return self
