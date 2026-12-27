import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..config import Settings
from ..cookies import cookie_hint
from ..schemas import Author, ErrorCode, ErrorInfo, MediaItem, ResolveResult
from ._fields import epoch_utc, hashtags, http_url, identifier, integer, items, number, record, text

API = "https://api.fxtwitter.com"
STATUS_PATH = re.compile(
    r"/(?:(?P<handle>[A-Za-z0-9_]{1,30})/status(?:es)?/|i/web/status/)"
    r"(?P<id>[0-9]+)(?:/(?:photo|video)/[0-9]+)?/?"
)
HANDLE = re.compile(r"[A-Za-z0-9_]{1,30}")
FetchJSON = Callable[[str, float], tuple[int, dict | None]]


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_json(url: str, timeout: float, user_agent: str) -> tuple[int, dict | None]:
    opener = build_opener(ProxyHandler({}), _NoRedirects())
    request = Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(4 * 1024 * 1024 + 1)
            if len(body) > 4 * 1024 * 1024:
                return response.status, None
            return response.status, record(json.loads(body))
    except HTTPError as exc:
        with exc:
            return exc.code, None


def _published_at(tweet: dict) -> str | None:
    timestamp = epoch_utc(tweet.get("created_timestamp"))
    if timestamp:
        return timestamp
    created_at = text(tweet.get("created_at"))
    if created_at:
        try:
            date = datetime.fromisoformat(created_at)
        except ValueError:
            try:
                date = parsedate_to_datetime(created_at)
            except (TypeError, ValueError, OverflowError):
                return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return date.astimezone(UTC).isoformat()
    return None


def _article_text(article: dict) -> str | None:
    content = article.get("content")
    blocks = items(record(content).get("blocks") or content or article.get("blocks"))
    paragraphs = [text(record(block).get("text")) for block in blocks]
    return (
        "\n\n".join(filter(None, paragraphs))
        or text(content)
        or text(article.get("text"))
        or text(article.get("preview_text"))
    )


def _tweet_text(tweet: dict) -> str:
    article = record(tweet.get("article"))
    parts = [text(tweet.get("text")), _article_text(article)]
    return "\n\n".join(dict.fromkeys(filter(None, parts)))


def _media(tweet: dict) -> list[MediaItem]:
    media = record(tweet.get("media"))
    groups = (
        ("image", items(media.get("photos"))),
        ("video", items(media.get("videos"))),
        ("video", items(media.get("gifs"))),
        ("unknown", items(media.get("all"))),
    )
    by_url: dict[str, MediaItem] = {}
    for kind, entries in groups:
        for entry in entries:
            item = record(entry)
            url = http_url(item.get("url"))
            if not url or url in by_url:
                continue
            media_type = {
                "photo": "image", "image": "image", "video": "video", "gif": "video",
                "animated_gif": "video", "audio": "audio",
            }.get(text(item.get("type")), kind)
            duration = number(item.get("duration"))
            duration_ms = number(item.get("duration_ms"))
            by_url[url] = MediaItem(
                type=media_type,
                url=url,
                cover_url=http_url(item.get("thumbnail_url") or item.get("thumbnail")),
                width=integer(item.get("width")),
                height=integer(item.get("height")),
                duration_sec=duration if duration is not None else (
                    duration_ms / 1000 if duration_ms is not None else None
                ),
            )
    return list(by_url.values())


def _thread_text(payload: dict, tweet_id: str) -> str:
    containers = [payload, record(payload.get("data")), record(payload.get("tweet"))]
    containers.append(record(containers[1].get("post")))
    context = []
    seen = {tweet_id}
    for container in containers:
        for key in ("thread", "replies", "conversation"):
            value = container.get(key)
            entries = items(value) or items(record(value).get("posts") or record(value).get("tweets"))
            for entry in entries:
                post = record(entry)
                post_id = identifier(post.get("id"))
                content = _tweet_text(post)
                if not content or (post_id or content) in seen:
                    continue
                seen.add(post_id or content)
                handle = text(record(post.get("author")).get("screen_name"))
                context.append(f"@{handle}: {content}" if handle else content)
    return "\n\n".join(context)


def resolve_x(
    url: str,
    *,
    include_thread: bool = False,
    use_byo_cookie: bool = False,
    settings: Settings | None = None,
    fetch_json: FetchJSON | None = None,
) -> ResolveResult:
    match = STATUS_PATH.fullmatch(urlsplit(url).path)
    if match is None:
        return ResolveResult(
            ok=False,
            platform="x",
            error=ErrorInfo(code="invalid_input", message="Provide an X/Twitter post URL with a numeric ID."),
        )
    handle, tweet_id = match.group("handle", "id")
    handle = handle if handle and handle.lower() != "i" else None
    settings = settings or Settings.from_env()
    canonical_url = f"https://x.com/{handle or 'i'}/status/{tweet_id}"

    if use_byo_cookie:
        message = ("resolve_link reads X through public FxEmbed without cookies. "
                   "get_transcript and extract_keyframes use SOCIAL_READER_X_COOKIES_FILE with yt-dlp.")
        return ResolveResult(ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
                             error=ErrorInfo(code="auth_required", message=message, hint=cookie_hint("x")))

    def fetch(path: str) -> tuple[int, dict]:
        try:
            if fetch_json is None:
                status, payload = _fetch_json(f"{API}{path}", settings.timeout_sec, settings.user_agent)
            else:
                status, payload = fetch_json(f"{API}{path}", settings.timeout_sec)
        except (OSError, ValueError):
            return 0, {}
        payload = record(payload)
        return (integer(payload.get("code")) or status if status == 200 else status), payload

    status, payload = fetch(f"/{handle}/status/{tweet_id}" if handle else f"/status/{tweet_id}")
    tweet = record(payload.get("tweet"))
    if status != 200 or not tweet:
        code: ErrorCode = {
            401: "auth_required", 403: "auth_required", 404: "not_found", 429: "rate_limited",
        }.get(status, "upstream_error")
        message = {
            "auth_required": "FxEmbed could not access this post without a login.",
            "not_found": "FxEmbed could not find this post.",
            "rate_limited": "FxEmbed is rate limiting requests.",
            "upstream_error": "FxEmbed did not return usable post data.",
        }[code]
        return ResolveResult(
            ok=False, platform="x", id=tweet_id, canonical_url=canonical_url,
            error=ErrorInfo(code=code, message=message),
        )

    author_data = record(tweet.get("author"))
    author_handle = text(author_data.get("screen_name") or author_data.get("username"))
    author_url = http_url(author_data.get("url"))
    if author_handle and HANDLE.fullmatch(author_handle):
        canonical_url = f"https://x.com/{author_handle}/status/{tweet_id}"
        author_url = author_url or f"https://x.com/{author_handle}"

    content = _tweet_text(tweet)
    explicit_tags = items(tweet.get("hashtags")) or items(record(tweet.get("entities")).get("hashtags"))
    tags = hashtags(
        [text(tag) or text(record(tag).get("text") or record(tag).get("tag")) for tag in explicit_tags],
        content,
    )
    quote = record(tweet.get("quote") or tweet.get("quoted_tweet"))
    quoted_text = _tweet_text(quote)
    if quoted_text:
        quoted_handle = text(record(quote.get("author")).get("screen_name"))
        label = f"Quoted post by @{quoted_handle}" if quoted_handle else "Quoted post"
        content = "\n\n".join(filter(None, [content, f"{label}:\n{quoted_text}"]))

    result = ResolveResult(
        platform="x",
        id=tweet_id,
        canonical_url=canonical_url,
        title=text(record(tweet.get("article")).get("title")),
        author=Author(
            name=text(author_data.get("name")),
            handle=author_handle,
            id=identifier(author_data.get("id")),
            url=author_url,
        ) if author_data else None,
        published_at=_published_at(tweet),
        text_content=content,
        tags=tags,
        public_metrics={
            field: count
            for field in ("likes", "retweets", "replies", "views", "bookmarks")
            if (count := integer(tweet.get(field))) is not None
        },
        media_urls=_media(tweet),
    )
    if include_thread:
        status, payload = fetch(f"/2/status/{tweet_id}")
        context = _thread_text(payload, tweet_id) if status == 200 else ""
        if context:
            result.text_content = "\n\n".join(filter(None, [content, f"Thread and replies:\n{context}"]))
        else:
            result.warnings.append("FxEmbed v2 did not return thread or reply context. The original post is included.")
    return result
