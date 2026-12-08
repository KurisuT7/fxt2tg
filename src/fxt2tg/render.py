from __future__ import annotations

from collections.abc import Sequence
from html import escape
from unicodedata import east_asian_width

from .models import DraftMode, MediaAsset, Post

CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096
COLLAGE_LIMIT = 10
MAX_ALBUM_ROWS = 2
_ALBUM_MAX_WIDTH = 430
_ALBUM_MIN_WIDTH = 100
_ALBUM_SPACING = 4
# Texts estimated to run past this many lines on a phone are folded into an expandable quote.
FOLD_LINES = 6
LINE_WIDTH = 40


def is_long_text(text: str) -> bool:
    lines = 0
    for line in text.splitlines():
        width = sum(2 if east_asian_width(char) in "WF" else 1 for char in line)
        lines += max(1, -(-width // LINE_WIDTH))
    return lines > FOLD_LINES


def text_body(text: str, *, fold: bool | None = None) -> str:
    body = escape(text)
    if fold is None:
        fold = is_long_text(text)
    return f"<blockquote expandable>{body}</blockquote>" if fold else body


def article_title_and_note(post: Post) -> tuple[str, str]:
    title, _, note = post.text.partition("\n\n")
    title = title.strip() or post.author_name or post.author_handle or "Article"
    return title, note.strip()


def article_link(post: Post) -> str:
    title, _ = article_title_and_note(post)
    assert post.article_url is not None
    return f'<a href="{escape(post.article_url, quote=True)}">{escape(title)}</a>'


def source_link(post: Post) -> str:
    return f'❙ <a href="{escape(post.source_url, quote=True)}">Source</a>'


def quoted_source_link(post: Post) -> str:
    return f'❙ <a href="{escape(post.source_url, quote=True)}">Quoted Source</a>'


def post_source_links(post: Post) -> str:
    if post.quoted_post is None:
        return source_link(post)
    return f"{source_link(post)}\n{quoted_source_link(post.quoted_post)}"


def author_line(post: Post) -> str:
    name = escape(post.author_name or post.author_handle or "X")
    if not post.author_handle:
        return f"{name}:"
    handle = escape(post.author_handle.lstrip("@"))
    profile_url = escape(f"https://x.com/{handle}", quote=True)
    return f'<a href="{profile_url}">{name}</a>:'


def quoted_author_line(post: Post) -> str:
    return f"Quoted {author_line(post)}"


def _single_post_text_chunks(
    post: Post, *, author_prefix: str = "", mode: DraftMode = "text"
) -> list[str]:
    header = f"{author_prefix}{author_line(post)}"
    if post.article_url:
        _, note = article_title_and_note(post)
        body_note = note if mode == "text" else ""
        if not body_note:
            return [f"{header}\n\n{article_link(post)}"]
        chunks = split_message(body_note, 3500)
        fold = is_long_text(body_note)
        rendered: list[str] = []
        for index, chunk in enumerate(chunks):
            parts = [header, article_link(post)] if index == 0 else []
            parts.append(text_body(chunk, fold=fold))
            rendered.append("\n\n".join(parts))
        return rendered

    chunks = split_message(post.text, 3500) if post.text else [""]
    fold = is_long_text(post.text)
    rendered = []
    for index, chunk in enumerate(chunks):
        parts = [header] if index == 0 else []
        if chunk:
            parts.append(text_body(chunk, fold=fold))
        rendered.append("\n\n".join(parts))
    return rendered


def _pack_chunks(chunks: list[str], *, footer: str | None = None) -> list[str]:
    messages: list[str] = []
    current = ""
    for chunk in chunks:
        if not chunk:
            continue
        if current and len(current) + 2 + len(chunk) > MESSAGE_LIMIT:
            messages.append(current)
            current = chunk
        else:
            current = f"{current}\n\n{chunk}" if current else chunk
    if footer:
        if current and len(current) + 2 + len(footer) <= MESSAGE_LIMIT:
            current = f"{current}\n\n{footer}"
        else:
            if current:
                messages.append(current)
            current = footer
    if current:
        messages.append(current)
    return messages


def text_messages(
    post: Post, *, include_source: bool, mode: DraftMode = "text"
) -> list[str]:
    chunks = _single_post_text_chunks(post, mode=mode)
    if post.quoted_post is not None:
        chunks.extend(_single_post_text_chunks(post.quoted_post, author_prefix="Quoted ", mode="text"))
    return _pack_chunks(chunks, footer=post_source_links(post) if include_source else None)


def media_caption(post: Post, mode: DraftMode) -> tuple[str | None, str]:
    source = post_source_links(post)
    if mode == "clean":
        return None, source

    quote = post.quoted_post
    if quote is None:
        if not post.text:
            return None, source
        body = f"{author_line(post)}\n\n{text_body(post.text)}"
    else:
        if not post.text and not quote.text:
            return None, source
        parent_block = (
            f"{author_line(post)}\n\n{text_body(post.text)}" if post.text else author_line(post)
        )
        quoted_block = (
            f"{quoted_author_line(quote)}\n\n{text_body(quote.text)}"
            if quote.text
            else quoted_author_line(quote)
        )
        body = f"{parent_block}\n\n{quoted_block}"

    full = f"{body}\n\n{source}"
    if len(full) <= CAPTION_LIMIT:
        return None, full
    return body, source


def combined_text_messages(posts: tuple[Post, ...]) -> list[str]:
    messages: list[str] = []
    current = ""
    for index, post in enumerate(posts, 1):
        for chunk in text_messages(post, include_source=True, mode="text"):
            block = f"{index}. {chunk}"
            if current and len(current) + 2 + len(block) > MESSAGE_LIMIT:
                messages.append(current)
                current = ""
            current = f"{current}\n\n{block}" if current else block
    if current:
        messages.append(current)
    return messages


def combined_source_messages(posts: tuple[Post, ...]) -> list[str]:
    messages: list[str] = []
    current = ""
    for post in posts:
        if post.article_url:
            title, _ = article_title_and_note(post)
            block = (
                f'❙ <a href="{escape(post.article_url, quote=True)}">{escape(title)}</a>'
                f' · <a href="{escape(post.source_url, quote=True)}">Source</a>'
            )
        else:
            block = source_link(post)
        if post.quoted_post is not None:
            block = f"{block}\n{quoted_source_link(post.quoted_post)}"
        if current and len(current) + 1 + len(block) > MESSAGE_LIMIT:
            messages.append(current)
            current = ""
        current = f"{current}\n{block}" if current else block
    if current:
        messages.append(current)
    return messages


def combined_media_caption(posts: tuple[Post, ...], mode: DraftMode) -> tuple[list[str], str]:
    messages = combined_text_messages(posts) if mode == "text" else combined_source_messages(posts)
    if len(messages) == 1 and len(messages[0]) <= CAPTION_LIMIT:
        return [], messages[0]
    return messages, ""


def _rich_author_block(post: Post, index: int, *, numbered: bool) -> dict[str, object]:
    name = post.author_name or post.author_handle or "X"
    handle = post.author_handle.lstrip("@")
    author: list[object] = [f"{index}. "] if numbered else []
    if handle:
        author += [{"type": "url", "text": name, "url": f"https://x.com/{handle}"}, ":"]
    else:
        author.append(f"{name}:")
    return {"type": "paragraph", "text": author if len(author) > 1 else author[0]}


def _rich_quoted_author_block(post: Post) -> dict[str, object]:
    name = post.author_name or post.author_handle or "X"
    handle = post.author_handle.lstrip("@")
    if handle:
        return {
            "type": "paragraph",
            "text": ["Quoted ", {"type": "url", "text": name, "url": f"https://x.com/{handle}"}, ":"],
        }
    return {"type": "paragraph", "text": f"Quoted {name}:"}


def _append_rich_text_blocks(blocks: list[dict[str, object]], text: str) -> None:
    if is_long_text(text):
        blocks.append({"type": "expandable_blockquote", "text": text})
    else:
        blocks.extend(
            {"type": "paragraph", "text": line}
            for line in text.splitlines()
            if line.strip()
        )


def _layout_row_count(sizes: Sequence[tuple[int | None, int | None]]) -> int:
    """Estimates the row count Telegram's grouped-media layout uses for an album."""
    count = len(sizes)
    if count <= 1:
        return count
    if count > COLLAGE_LIMIT:
        return 4

    ratios = [
        (width / height) if (width and height and width > 0 and height > 0) else 1.0
        for width, height in sizes
    ]
    average_ratio = (sum(ratios) + 1.0) / count

    if count < 5 and all(ratio <= 2.0 for ratio in ratios):
        if count == 2:
            proportions = "".join(
                "w" if ratio > 1.2 else ("n" if ratio < 0.8 else "q") for ratio in ratios
            )
            if proportions == "ww" and average_ratio > 1.4 and (ratios[1] - ratios[0]) < 0.2:
                return 2
            return 1
        return 2

    max_height = _ALBUM_MAX_WIDTH * 4 / 3
    cropped = [
        min(max(ratio, 1.0), 2.75) if average_ratio > 1.1 else min(max(ratio, 0.6667), 1.0)
        for ratio in ratios
    ]

    def multi_height(offset: int, span: int) -> float:
        return (_ALBUM_MAX_WIDTH - (span - 1) * _ALBUM_SPACING) / sum(
            cropped[offset : offset + span]
        )

    attempts: list[tuple[tuple[int, ...], list[float]]] = []

    def add_attempt(line_counts: tuple[int, ...]) -> None:
        heights: list[float] = []
        offset = 0
        for span in line_counts:
            heights.append(multi_height(offset, span))
            offset += span
        attempts.append((line_counts, heights))

    for first in range(1, count):
        second = count - first
        if first <= 3 and second <= 3:
            add_attempt((first, second))

    max_middle = 4 if average_ratio < 0.85 else 3
    for first in range(1, count - 1):
        for second in range(1, count - first):
            third = count - first - second
            if first <= 3 and second <= max_middle and third <= 3:
                add_attempt((first, second, third))

    for first in range(1, count - 1):
        for second in range(1, count - first):
            for third in range(1, count - first - second):
                fourth = count - first - second - third
                if first <= 3 and second <= 3 and third <= 3 and fourth <= 3:
                    add_attempt((first, second, third, fourth))

    best_rows = count
    best_diff: float | None = None
    for line_counts, heights in attempts:
        row_count = len(line_counts)
        total_height = sum(heights) + _ALBUM_SPACING * (row_count - 1)
        bad1 = 1.5 if min(heights) < _ALBUM_MIN_WIDTH else 1.0
        bad2 = (
            1.5
            if any(line_counts[index - 1] > line_counts[index] for index in range(1, row_count))
            else 1.0
        )
        diff = abs(total_height - max_height) * bad1 * bad2
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best_rows = row_count
    return best_rows


def album_row_count(media: Sequence[MediaAsset]) -> int:
    return _layout_row_count([(item.width, item.height) for item in media])


def should_use_slideshow(media: Sequence[MediaAsset]) -> bool:
    return len(media) > 1 and album_row_count(media) > MAX_ALBUM_ROWS


def rich_message_blocks(
    posts: tuple[Post, ...],
    mode: DraftMode,
    media: list[dict[str, object]],
    *,
    slideshow: bool | None = None,
) -> list[dict[str, object]]:
    """Builds Bot API rich message blocks from InputMedia payloads in post order."""
    blocks: list[dict[str, object]] = []
    if slideshow is None:
        if len(media) <= 1:
            slideshow = False
        else:
            post_media = [asset for post in posts for asset in post.all_media]
            if len(post_media) == len(media):
                slideshow = should_use_slideshow(post_media)
            else:
                sizes = [
                    (
                        item.get("width") if isinstance(item.get("width"), int) else None,
                        item.get("height") if isinstance(item.get("height"), int) else None,
                    )
                    for item in media
                ]
                slideshow = _layout_row_count(sizes) > MAX_ALBUM_ROWS

    if slideshow and len(media) > 1:
        blocks.append(
            {
                "type": "slideshow",
                "blocks": [
                    {"type": str(payload["type"]), str(payload["type"]): payload}
                    for payload in media
                ],
            }
        )
    else:
        collage: list[dict[str, object]] = []

        def flush_collage() -> None:
            if collage:
                blocks.append(
                    collage[0]
                    if len(collage) == 1
                    else {"type": "collage", "blocks": collage.copy()}
                )
                collage.clear()

        for payload in media:
            kind = str(payload["type"])
            block = {"type": kind, kind: payload}
            if kind == "animation":
                flush_collage()
                blocks.append(block)
            else:
                collage.append(block)
                if len(collage) == COLLAGE_LIMIT:
                    flush_collage()
        flush_collage()

    for index, post in enumerate(posts, 1):
        quote = post.quoted_post
        if post.article_url:
            title, note = article_title_and_note(post)
            if mode == "text":
                blocks.append(_rich_author_block(post, index, numbered=len(posts) > 1))
                if note:
                    _append_rich_text_blocks(blocks, note)
                if quote is not None:
                    blocks.append(_rich_quoted_author_block(quote))
                    if quote.text:
                        _append_rich_text_blocks(blocks, quote.text)
            blocks.append(
                {
                    "type": "paragraph",
                    "text": [
                        {"type": "url", "text": f"❙ {title}", "url": post.article_url},
                        " · ",
                        {"type": "url", "text": "Source", "url": post.source_url},
                    ],
                }
            )
            if quote is not None:
                blocks.append(
                    {
                        "type": "paragraph",
                        "text": {"type": "url", "text": "❙ Quoted Source", "url": quote.source_url},
                    }
                )
            continue
        if mode == "text":
            if post.text or (quote is not None and quote.text):
                blocks.append(_rich_author_block(post, index, numbered=len(posts) > 1))
                if post.text:
                    _append_rich_text_blocks(blocks, post.text)
                if quote is not None:
                    blocks.append(_rich_quoted_author_block(quote))
                    if quote.text:
                        _append_rich_text_blocks(blocks, quote.text)
        blocks.append(
            {"type": "paragraph", "text": {"type": "url", "text": "❙ Source", "url": post.source_url}}
        )
        if quote is not None:
            blocks.append(
                {
                    "type": "paragraph",
                    "text": {"type": "url", "text": "❙ Quoted Source", "url": quote.source_url},
                }
            )
    return blocks


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        boundary = remaining.rfind("\n", 0, limit + 1)
        if boundary < limit // 2:
            boundary = limit
        chunks.append(remaining[:boundary])
        remaining = remaining[boundary:].lstrip("\n")
    return chunks
