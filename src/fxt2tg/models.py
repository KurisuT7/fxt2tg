from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

MediaKind = Literal["photo", "video", "animation"]
DraftMode = Literal["clean", "text"]


@dataclass(frozen=True, slots=True)
class MediaAsset:
    kind: MediaKind
    url: str
    width: int | None = None
    height: int | None = None
    file_id: str | None = None
    referer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> MediaAsset:
        return cls(
            kind=value["kind"],
            url=value["url"],
            width=value.get("width"),
            height=value.get("height"),
            file_id=value.get("file_id"),
            referer=value.get("referer"),
        )


@dataclass(frozen=True, slots=True)
class PollChoice:
    label: str
    count: int = 0
    percentage: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> PollChoice:
        return cls(
            label=str(value["label"]),
            count=int(value.get("count", 0)),
            percentage=float(value.get("percentage", 0.0)),
        )


@dataclass(frozen=True, slots=True)
class Poll:
    choices: tuple[PollChoice, ...]
    total_votes: int = 0
    ends_at: str | None = None
    time_left: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Poll:
        return cls(
            choices=tuple(PollChoice.from_dict(item) for item in value.get("choices", ())),
            total_votes=int(value.get("total_votes", 0)),
            ends_at=value.get("ends_at"),
            time_left=value.get("time_left"),
        )


@dataclass(frozen=True, slots=True)
class QuotedPost:
    status_id: str
    source_url: str
    text: str
    author_name: str
    author_handle: str
    media: tuple[MediaAsset, ...] = ()
    poll: Poll | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> QuotedPost:
        raw_poll = value.get("poll")
        return cls(
            status_id=str(value.get("status_id", "")),
            source_url=str(value.get("source_url", "")),
            text=str(value.get("text", "")),
            author_name=str(value.get("author_name", "")),
            author_handle=str(value.get("author_handle", "")),
            media=tuple(MediaAsset.from_dict(item) for item in value.get("media", ())),
            poll=Poll.from_dict(raw_poll) if isinstance(raw_poll, dict) else None,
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
    quote: QuotedPost | None = None
    poll: Poll | None = None

    @property
    def all_media(self) -> tuple[MediaAsset, ...]:
        if self.quote and self.quote.media:
            return (*self.media, *self.quote.media)
        return self.media

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Post:
        raw_quote = value.get("quote")
        raw_poll = value.get("poll")
        return cls(
            status_id=value["status_id"],
            source_url=value["source_url"],
            text=value["text"],
            author_name=value["author_name"],
            author_handle=value["author_handle"],
            media=tuple(MediaAsset.from_dict(item) for item in value["media"]),
            article_url=value.get("article_url"),
            quote=QuotedPost.from_dict(raw_quote) if isinstance(raw_quote, dict) else None,
            poll=Poll.from_dict(raw_poll) if isinstance(raw_poll, dict) else None,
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
