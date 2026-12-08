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
class Post:
    status_id: str
    source_url: str
    text: str
    author_name: str
    author_handle: str
    media: tuple[MediaAsset, ...]
    article_url: str | None = None
    quoted_post: Post | None = None

    @property
    def all_media(self) -> tuple[MediaAsset, ...]:
        if self.quoted_post is None:
            return self.media
        return (*self.media, *self.quoted_post.media)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Post:
        raw_quote = value.get("quoted_post")
        quoted_post = cls.from_dict(raw_quote) if isinstance(raw_quote, dict) else None
        return cls(
            status_id=value["status_id"],
            source_url=value["source_url"],
            text=value["text"],
            author_name=value["author_name"],
            author_handle=value["author_handle"],
            media=tuple(MediaAsset.from_dict(item) for item in value["media"]),
            article_url=value.get("article_url"),
            quoted_post=quoted_post,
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
