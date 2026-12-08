from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

MediaKind = Literal["photo", "video", "animation"]
DraftMode = Literal["clean", "text"]


@dataclass(frozen=True, slots=True)
class UgoiraFrame:
    file: str
    delay: int

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "delay": self.delay}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> UgoiraFrame:
        return cls(file=str(value["file"]), delay=int(value["delay"]))


@dataclass(frozen=True, slots=True)
class UgoiraMeta:
    frames: tuple[UgoiraFrame, ...]
    fallback_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "frames": [frame.to_dict() for frame in self.frames],
            "fallback_url": self.fallback_url,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> UgoiraMeta:
        return cls(
            frames=tuple(UgoiraFrame.from_dict(item) for item in value["frames"]),
            fallback_url=value.get("fallback_url"),
        )


@dataclass(frozen=True, slots=True)
class MediaAsset:
    kind: MediaKind
    url: str
    width: int | None = None
    height: int | None = None
    file_id: str | None = None
    referer: str | None = None
    ugoira: UgoiraMeta | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.ugoira is None:
            data.pop("ugoira", None)
        return data

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> MediaAsset:
        raw_ugoira = value.get("ugoira")
        return cls(
            kind=value["kind"],
            url=value["url"],
            width=value.get("width"),
            height=value.get("height"),
            file_id=value.get("file_id"),
            referer=value.get("referer"),
            ugoira=UgoiraMeta.from_dict(raw_ugoira) if isinstance(raw_ugoira, dict) else None,
        )


@dataclass(frozen=True, slots=True)
class Post:
    status_id: str
    source_url: str
    text: str
    author_name: str
    author_handle: str
    media: tuple[MediaAsset, ...]
    article_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Post:
        return cls(
            status_id=value["status_id"],
            source_url=value["source_url"],
            text=value["text"],
            author_name=value["author_name"],
            author_handle=value["author_handle"],
            media=tuple(MediaAsset.from_dict(item) for item in value["media"]),
            article_url=value.get("article_url"),
        )


@dataclass(frozen=True, slots=True)
class Draft:
    id: int
    owner_id: int
    post: Post
    mode: DraftMode
    state: str
    published_message_ids: tuple[int, ...] = ()
    other_posts: tuple[Post, ...] = ()
    media_spoilers: tuple[bool, ...] = ()

    @property
    def posts(self) -> tuple[Post, ...]:
        return (self.post, *self.other_posts)
