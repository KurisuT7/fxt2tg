from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

MediaKind = Literal["photo", "video", "animation"]
DraftMode = Literal["clean", "text"]


@dataclass(frozen=True, slots=True)
class MediaVariant:
    url: str
    width: int | None = None
    height: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> MediaVariant:
        return cls(
            url=value["url"],
            width=value.get("width"),
            height=value.get("height"),
        )


@dataclass(frozen=True, slots=True)
class MediaAsset:
    kind: MediaKind
    url: str
    width: int | None = None
    height: int | None = None
    file_id: str | None = None
    referer: str | None = None
    fallback_variants: tuple[MediaVariant, ...] = ()

    def variants(self) -> tuple[MediaVariant, ...]:
        ordered: list[MediaVariant] = [MediaVariant(self.url, self.width, self.height)]
        seen = {self.url}
        for variant in self.fallback_variants:
            if variant.url and variant.url not in seen:
                seen.add(variant.url)
                ordered.append(variant)
        return tuple(ordered)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> MediaAsset:
        raw_fallbacks = value.get("fallback_variants") or ()
        fallbacks = tuple(
            MediaVariant.from_dict(item)
            for item in raw_fallbacks
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item.get("url")
        )
        return cls(
            kind=value["kind"],
            url=value["url"],
            width=value.get("width"),
            height=value.get("height"),
            file_id=value.get("file_id"),
            referer=value.get("referer"),
            fallback_variants=fallbacks,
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
