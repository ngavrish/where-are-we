from dataclasses import dataclass
from typing import Protocol


class Read(Protocol):

    def __call__(self, rel: str, limit: int = ...) -> str: ...


@dataclass(frozen=True)
class Ctx:

    repo: str
    code_files: tuple[str, ...]
    read: Read

    def __post_init__(self) -> None:
        files: tuple[str, ...] = tuple(self.code_files)
        object.__setattr__(self, "code_files", files)
