"""Small, in-process contracts. External IDs are opaque, never filesystem paths."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TYPE_CHECKING
from .quality import min_chars

if TYPE_CHECKING:
    from ..vision.sampler import FrameFetcher


class ProviderStop(RuntimeError):
    """A provider requested a hard stop; never convert it to missing evidence."""


@dataclass(frozen=True, slots=True)
class MediaIdentity:
    platform: str
    external_id: str
    part_id: str = ''

    def __post_init__(self):
        if not self.platform.strip() or not self.external_id.strip():
            raise ValueError('媒体来源和内容标识不能为空')


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    media: MediaIdentity
    watched_seconds: int | None = None
    force: bool = False


@dataclass(frozen=True, slots=True)
class MediaMetadata:
    identity: MediaIdentity
    title: str
    creator: str = ''
    duration: int = 0
    description: str = ''
    category: str = ''
    tags: tuple[str, ...] = ()
    stats: dict[str, Any] = field(default_factory=dict)

    def summary_fields(self) -> dict[str, Any]:
        return dict(title=self.title, up_name=self.creator, duration=self.duration,
                    desc=self.description, category=self.category, tags=list(self.tags), stat=self.stats)


@dataclass(slots=True)
class TextEvidence:
    source: str = 'none'
    text: str = ''
    segments: list[dict[str, Any]] = field(default_factory=list)
    coverage: float = 0.0
    language: str = ''
    notes: str = ''
    duration: int = 0

    @property
    def chars(self) -> int:
        return len(self.text)

    @property
    def usable(self) -> bool:
        return self.chars >= min_chars(self.duration)


@dataclass(frozen=True, slots=True)
class FrameSource:
    fetcher: FrameFetcher
    key: str
    directory: Path


@dataclass(frozen=True, slots=True)
class Materials:
    metadata: MediaMetadata
    transcript: TextEvidence = field(default_factory=TextEvidence)
    frames: FrameSource | None = None


class MediaProvider(Protocol):
    async def prepare(self, request: AnalysisRequest) -> Materials:
        """Return materials for exactly one identity; frame fetches stay lazy."""
        ...
