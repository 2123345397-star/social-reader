import json
from pathlib import Path

import httpx
import pytest
from yt_dlp.utils import DownloadError

from social_reader import keyframes
from social_reader.adapters import detect_platform, resolve_link
from social_reader.adapters import _ytdlp
from social_reader.adapters import instagram as ig_adapter
from social_reader.adapters.instagram import (
    download_instagram_video,
    instagram_target,
    resolve_instagram,
    shortcode_to_pk,
)
from social_reader.config import Settings
from social_reader.schemas import MediaItem, ResolveResult
from social_reader.transcript import _id_url, _needs_redirect_network, get_transcript
from social_reader.url_guard import UrlGuardError

PUBLIC_DNS = lambda _: ["93.184.216.34"]
COOKIE_HEADER = "# Netscape HTTP Cookie File\n"
JPEG_1X1 = (
    b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xd9"
)


def _cookie_file(tmp_path: Path, *, secret: str = "ig_secret_session_987") -> Path:
    path = tmp_path / "ig.cookies"
    path.write_text(
        COOKIE_HEADER
        + f".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\t{secret}\n"
        + f".instagr.am\tTRUE\t/\tTRUE\t0\tleaked\t{secret}\n"
        + f".cdninstagram.com\tTRUE\t/\tTRUE\t0\tcdn_leaked\t{secret}\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# URL parsing, canonicalization, shortcodes, short links, non-post rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected_id", "expected_canonical"),
    [
        ("https://www.instagram.com/p/DLpwscZRshj/", "DLpwscZRshj", "https://www.instagram.com/p/DLpwscZRshj/"),
        ("https://instagram.com/p/DLpwscZRshj?igsh=abc", "DLpwscZRshj", "https://www.instagram.com/p/DLpwscZRshj/"),
        ("https://www.instagram.com/reel/CmXl7Usr6ww/", "CmXl7Usr6ww", "https://www.instagram.com/reel/CmXl7Usr6ww/"),
        ("https://www.instagram.com/reels/CmXl7Usr6ww/", "CmXl7Usr6ww", "https://www.instagram.com/reel/CmXl7Usr6ww/"),
        ("https://www.instagram.com/tv/B_12345abc/", "B_12345abc", "https://www.instagram.com/tv/B_12345abc/"),
        ("https://www.instagram.com/alice.dev/p/DLpwscZRshj/", "DLpwscZRshj", "https://www.instagram.com/p/DLpwscZRshj/"),
        ("https://www.instagram.com/alice.dev/reel/CmXl7Usr6ww/", "CmXl7Usr6ww", "https://www.instagram.com/reel/CmXl7Usr6ww/"),
        ("https://www.instagram.com/alice.dev/reels/CmXl7Usr6ww/", "CmXl7Usr6ww", "https://www.instagram.com/reel/CmXl7Usr6ww/"),
    ],
)
def test_instagram_target_canonicalizes_post_urls(raw_url, expected_id, expected_canonical):
    assert detect_platform(raw_url) == "instagram"
    shortcode, canonical = instagram_target(raw_url, settings=Settings(), resolver=PUBLIC_DNS)
    assert shortcode == expected_id
    assert canonical == expected_canonical


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://www.instagram.com/alice/",
        "https://www.instagram.com/explore/tags/coffee/",
        "https://www.instagram.com/reels/audio/1234567890/",
        "https://www.instagram.com/accounts/p/DLpwscZRshj/",
        "https://www.instagram.com/explore/p/DLpwscZRshj/",
        "https://www.instagram.com/stories/p/DLpwscZRshj/",
        "https://www.instagram.com/api/p/DLpwscZRshj/",
        "https://www.instagram.com/graphql/reel/CmXl7Usr6ww/",
        "https://www.instagram.com/static/p/DLpwscZRshj/",
        "https://www.instagram.com/oembed/p/DLpwscZRshj/",
    ],
)
def test_instagram_rejects_non_post_and_reserved_user_urls(bad_url):
    result = resolve_instagram(bad_url, settings=Settings(), resolver=PUBLIC_DNS)
    assert not result.ok
    assert result.platform == "instagram"
    if "/stories/" in bad_url:
        assert result.error.code == "auth_required"
    else:
        assert result.error.code == "invalid_input"
        assert "/p/<shortcode>/" in result.error.message


@pytest.mark.parametrize(
    "stories_url",
    [
        "https://www.instagram.com/stories/alice/123456789/",
        "https://www.instagram.com/stories/highlights/17987654321/",
    ],
)
def test_instagram_stories_return_clear_auth_required(stories_url):
    result = resolve_instagram(stories_url, settings=Settings(), resolver=PUBLIC_DNS)
    assert not result.ok
    assert result.error.code == "auth_required"
    assert "Stories" in result.error.message
    assert result.error.hint and "/p/" in result.error.hint


def test_instagram_login_url_returns_auth_required():
    result = resolve_instagram(
        "https://www.instagram.com/accounts/login/?next=%2Fp%2FDLpwscZRshj%2F",
        settings=Settings(),
        resolver=PUBLIC_DNS,
    )
    assert not result.ok
    assert result.error.code == "auth_required"
    assert "login wall" in result.error.message.lower()


def test_instagram_short_and_share_link_expansion():
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "instagr.am" or request.url.path.startswith("/share/"):
            return httpx.Response(302, headers={"Location": "https://www.instagram.com/reel/CmXl7Usr6ww/"})
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        sc1, canon1 = instagram_target(
            "https://instagr.am/p/shortkey/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS
        )
        sc2, canon2 = instagram_target(
            "https://www.instagram.com/share/BA12345/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS
        )
    assert (sc1, canon1) == ("CmXl7Usr6ww", "https://www.instagram.com/reel/CmXl7Usr6ww/")
    assert (sc2, canon2) == ("CmXl7Usr6ww", "https://www.instagram.com/reel/CmXl7Usr6ww/")


def test_instagram_share_link_redirecting_to_login_returns_auth_required():
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/share/"):
            return httpx.Response(
                302,
                headers={"Location": "https://www.instagram.com/accounts/login/?next=%2Fshare%2FBA12345%2F"},
            )
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = resolve_instagram(
            "https://www.instagram.com/share/BA12345/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS
        )
    assert not result.ok
    assert result.error.code == "auth_required"
    assert "login wall" in result.error.message.lower()
    assert result.error.hint and "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in result.error.hint


def test_shortcode_to_pk_valid_and_invalid():
    # Known base64 decoding: 'B' -> 1, 'BA' -> 64, 'P__________' -> 2**64 - 1
    assert shortcode_to_pk("B") == 1
    assert shortcode_to_pk("BA") == 64
    assert shortcode_to_pk("P__________") == (1 << 64) - 1
    pk = shortcode_to_pk("DLpwscZRshj")
    assert isinstance(pk, int) and 1 <= pk < (1 << 64)
    # Out-of-range 64-bit values (0 or >= 2**64) return None
    assert shortcode_to_pk("AAAAAAAAAAA") is None
    assert shortcode_to_pk("QAAAAAAAAAA") is None
    assert shortcode_to_pk("ZZZZZZZZZZZ") is None
    # Long (>28 chars) private shortcodes return None
    assert shortcode_to_pk("A" * 29) is None
    assert shortcode_to_pk("") is None
    assert shortcode_to_pk("bad!code") is None


# ---------------------------------------------------------------------------
# Unauthenticated extraction: Embed JSON, Embed DOM, Public Page (Relay, LD+JSON, OG)
# ---------------------------------------------------------------------------


def test_embed_additional_data_photo_post():
    payload = {
        "shortcode_media": {
            "__typename": "GraphImage",
            "shortcode": "DLpwscZRshj",
            "is_video": False,
            "display_url": "https://scontent.cdninstagram.com/v/photo1.jpg",
            "accessibility_caption": "Coffee on a wooden table",
            "dimensions": {"width": 1080, "height": 1350},
            "taken_at_timestamp": 1700000000,
            "owner": {"id": "42", "username": "alice", "full_name": "Alice Doe"},
            "edge_media_to_caption": {"edges": [{"node": {"text": "Morning brew #coffee #tokyo"}}]},
            "edge_media_preview_like": {"count": 123},
            "edge_media_to_comment": {"count": 9},
        }
    }
    html = f"<html><script>window.__additionalDataLoaded('extra', {json.dumps(payload)});</script></html>"

    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.headers.get("Cookie") is None
        return httpx.Response(200, text=html)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram(
            "https://www.instagram.com/p/DLpwscZRshj/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS
        )

    assert res.ok
    assert res.platform == "instagram"
    assert res.id == "DLpwscZRshj"
    assert res.canonical_url == "https://www.instagram.com/p/DLpwscZRshj/"
    assert res.media_status == "confirmed_non_av"
    assert res.text_content == "Morning brew #coffee #tokyo"
    assert res.tags == ["coffee", "tokyo"]
    assert res.author.handle == "alice" and res.author.name == "Alice Doe" and res.author.id == "42"
    assert res.public_metrics == {"likes": 123, "comments": 9}
    assert res.published_at == "2023-11-14T22:13:20+00:00"
    assert len(res.media_urls) == 1
    assert res.media_urls[0].type == "image"
    assert res.media_urls[0].width == 1080 and res.media_urls[0].height == 1350
    assert seen == ["https://www.instagram.com/p/DLpwscZRshj/embed/captioned/"]


def test_embed_context_json_carousel_photo_only_and_mixed():
    photo_carousel = {
        "gql_data": {
            "shortcode_media": {
                "__typename": "GraphSidecar",
                "shortcode": "CarouPhoto1",
                "is_video": False,
                "owner": {"username": "bob"},
                "edge_media_to_caption": {"edges": [{"node": {"text": "Photo set"}}]},
                "edge_sidecar_to_children": {
                    "edges": [
                        {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/1.jpg", "dimensions": {"width": 800, "height": 800}}},
                        {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/2.jpg", "dimensions": {"width": 800, "height": 800}}},
                    ]
                },
            }
        }
    }
    mixed_carousel = {
        "gql_data": {
            "shortcode_media": {
                "__typename": "GraphSidecar",
                "shortcode": "CarouMixed1",
                "is_video": False,
                "owner": {"username": "bob"},
                "edge_media_to_caption": {"edges": [{"node": {"text": "Mixed set"}}]},
                "edge_sidecar_to_children": {
                    "edges": [
                        {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/1.jpg"}},
                        {
                            "node": {
                                "is_video": True,
                                "display_url": "https://scontent.cdninstagram.com/cover.jpg",
                                "video_url": "https://scontent.fbcdn.net/v/clip.mp4",
                                "video_duration": 12.5,
                            }
                        },
                    ]
                },
            }
        }
    }
    html_photo = f'<script>{{"contextJSON":{json.dumps(json.dumps(photo_carousel))}}}</script>'
    html_mixed = f'<script>{{"contextJSON":{json.dumps(json.dumps(mixed_carousel))}}}</script>'

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_photo if "CarouPhoto1" in str(request.url) else html_mixed)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        r_photo = resolve_instagram("https://www.instagram.com/p/CarouPhoto1/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)
        r_mixed = resolve_instagram("https://www.instagram.com/p/CarouMixed1/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert r_photo.ok and r_photo.media_status == "confirmed_non_av"
    assert [m.type for m in r_photo.media_urls] == ["image", "image"]
    assert r_mixed.ok and r_mixed.media_status == "confirmed_av"
    assert [m.type for m in r_mixed.media_urls] == ["image", "video"]
    assert r_mixed.media_urls[1].duration_sec == 12.5


def test_embed_dom_fallback_photo_and_reel():
    dom_photo = """
    <html><body>
      <span class="UsernameText">charlie</span>
      <img class="EmbeddedMediaImage" src="https://scontent.cdninstagram.com/pic.jpg" alt="Sunset" />
      <div class="Caption">
        <a class="CaptionUsername">charlie</a>
        Golden hour<br/>in Kyoto #japan
        <div class="CaptionComments">View all 5 comments</div>
      </div>
    </body></html>
    """
    dom_reel = """
    <html><body>
      <a class="Username">dana</a>
      <span class="VideoSpritePlayButton"></span>
      <video src="https://scontent.fbcdn.net/reel.mp4"></video>
      <img class="EmbeddedMediaImage" src="https://scontent.cdninstagram.com/poster.jpg" />
      <div class="Caption">Quick demo</div>
    </body></html>
    """

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=dom_photo if "/p/" in str(request.url) else dom_reel)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        r_photo = resolve_instagram("https://www.instagram.com/p/DomPhoto12/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)
        r_reel = resolve_instagram("https://www.instagram.com/reel/DomReel123/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert r_photo.ok
    assert r_photo.media_status == "confirmed_non_av"
    assert r_photo.author.handle == "charlie"
    assert r_photo.text_content == "Golden hour\nin Kyoto #japan"
    assert r_photo.media_urls[0].type == "image" and r_photo.media_urls[0].alt_text == "Sunset"

    assert r_reel.ok
    assert r_reel.media_status == "confirmed_av"
    assert r_reel.author.handle == "dana"
    assert r_reel.media_urls[0].type == "video" and r_reel.media_urls[0].cover_url == "https://scontent.cdninstagram.com/poster.jpg"


def test_public_page_fallback_ld_json_and_og():
    ld_html = """
    <html><head>
      <script type="application/ld+json">
      {
        "@type": "VideoObject",
        "caption": "Cooking ramen from scratch",
        "author": {"@type": "Person", "name": "Chef Ken", "alternateName": "@chefken"},
        "uploadDate": "2026-03-01T12:00:00Z",
        "contentUrl": "https://scontent.fbcdn.net/ramen.mp4",
        "thumbnailUrl": "https://scontent.cdninstagram.com/ramen.jpg",
        "duration": "PT45S",
        "interactionStatistic": [
          {"interactionType": "http://schema.org/LikeAction", "userInteractionCount": 500}
        ]
      }
      </script>
    </head></html>
    """
    og_html = """
    <html><head>
      <meta property="og:title" content="Eve (@eve_art) on Instagram: &quot;Sketchbook page&quot;" />
      <meta name="description" content="42 likes, 3 comments - eve_art on April 1, 2026: &quot;Sketchbook page&quot;." />
      <meta property="og:image" content="https://scontent.cdninstagram.com/sketch.jpg" />
    </head></html>
    """
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url.endswith("/embed/captioned/"):
            return httpx.Response(200, text="<html><body>View this post on Instagram</body></html>")
        if "LdReel1234" in url:
            return httpx.Response(200, text=ld_html)
        return httpx.Response(200, text=og_html)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        r_ld = resolve_instagram("https://www.instagram.com/reel/LdReel1234/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)
        r_og = resolve_instagram("https://www.instagram.com/p/OgPost1234/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert r_ld.ok and r_ld.media_status == "confirmed_av"
    assert r_ld.text_content == "Cooking ramen from scratch"
    assert r_ld.author.handle == "chefken" and r_ld.author.name == "Chef Ken"
    assert r_ld.public_metrics == {"likes": 500}
    assert r_ld.media_urls[0].type == "video" and r_ld.media_urls[0].duration_sec == 45.0

    # Partial OG on /p/ MUST remain media_status="unknown"
    assert r_og.ok and r_og.media_status == "unknown"
    assert r_og.author.handle == "eve_art" and r_og.author.name == "Eve"
    assert r_og.text_content == "Sketchbook page"
    assert r_og.public_metrics == {"likes": 42, "comments": 3}
    assert r_og.media_urls[0].type == "image"
    assert len(seen) == 4


def test_public_page_relay_polaris_json():
    polaris = {
        "xig_polaris_media": {
            "if_not_gated_logged_out": {
                "code": "RelayReel1",
                "media_type": 2,
                "caption": {"text": "Polaris reel caption"},
                "user": {"username": "polaris_user", "full_name": "Polaris User", "pk": "999"},
                "taken_at": 1710000000,
                "like_count": 77,
                "play_count": 1200,
                "video_duration": 18.2,
                "video_versions": [{"url": "https://scontent.fbcdn.net/v/p.mp4", "width": 720, "height": 1280}],
                "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/p.jpg", "width": 720, "height": 1280}]},
            }
        }
    }
    html = f'<script type="application/json">{json.dumps(polaris)}</script>'

    def respond(request: httpx.Request) -> httpx.Response:
        if "/embed/" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, text=html)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/reel/RelayReel1/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert res.ok and res.media_status == "confirmed_av"
    assert res.text_content == "Polaris reel caption"
    assert res.public_metrics == {"likes": 77, "views": 1200}
    assert res.media_urls[0].type == "video" and res.media_urls[0].url == "https://scontent.fbcdn.net/v/p.mp4"


# ---------------------------------------------------------------------------
# Ruling Diagnostic & Step 2 Skip Optimization
# ---------------------------------------------------------------------------


def test_login_wall_skips_step2_and_ruling_404_returns_not_found():
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/embed/captioned/" in str(request.url):
            return httpx.Response(
                302, headers={"Location": "https://www.instagram.com/accounts/login/?next=%2Fp%2FMissing123%2F&is_from_rle"}
            )
        if "get_ruling_for_content" in str(request.url):
            assert request.headers.get("X-IG-App-ID") == ig_adapter.IG_APP_ID
            return httpx.Response(404, json={"message": "Media cannot be found", "status": "fail"})
        pytest.fail(f"Unexpected Step 2 request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/p/Missing123/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert not res.ok
    assert res.error.code == "not_found"
    assert "could not find" in res.error.message.lower()
    assert res.error.hint
    assert len(seen) == 2


def test_login_wall_ruling_restricted_returns_detailed_auth_required():
    def respond(request: httpx.Request) -> httpx.Response:
        if "/embed/captioned/" in str(request.url):
            return httpx.Response(302, headers={"Location": "https://www.instagram.com/accounts/login/?is_from_rle"})
        if "get_ruling_for_content" in str(request.url):
            return httpx.Response(200, json={"title": "Restricted Video", "description": "You must be 18 years old", "status": "ok"})
        pytest.fail(f"Unexpected request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/reel/AgeGated12/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert not res.ok
    assert res.error.code == "auth_required"
    assert "Restricted Video" in res.error.message and "18 years old" in res.error.message
    assert "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in res.error.hint


def test_login_wall_ruling_public_returns_cloud_ip_explanation():
    def respond(request: httpx.Request) -> httpx.Response:
        if "/embed/captioned/" in str(request.url):
            return httpx.Response(302, headers={"Location": "https://www.instagram.com/accounts/login/?is_from_rle"})
        if "get_ruling_for_content" in str(request.url):
            return httpx.Response(200, json={"title": "", "description": "", "status": "ok"})
        pytest.fail(f"Unexpected request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/p/DLpwscZRshj/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert not res.ok
    assert res.error.code == "auth_required"
    assert "login wall" in res.error.message.lower()
    assert "datacenter" in res.error.message.lower()
    assert "residential" in res.error.hint.lower()
    assert "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in res.error.hint


def test_429_skips_step2_and_returns_rate_limited():
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/embed/captioned/" in str(request.url):
            return httpx.Response(429)
        if "get_ruling_for_content" in str(request.url):
            return httpx.Response(200, json={"title": "", "description": "", "status": "ok"})
        pytest.fail(f"Unexpected request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/p/DLpwscZRshj/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert not res.ok
    assert res.error.code == "rate_limited"
    assert "429" in res.error.message
    assert "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in res.error.hint
    assert len(seen) == 2


# ---------------------------------------------------------------------------
# Zero-Hallucination Guard
# ---------------------------------------------------------------------------


def test_zero_hallucination_rejects_generic_oembed_and_login_shell():
    generic_html = """
    <html><head>
      <meta property="og:title" content="Instagram" />
      <meta property="og:description" content="View this post on Instagram" />
      <meta property="og:image" content="https://static.cdninstagram.com/rsrc.php/v3/yI/r/VsNE-OHk_8a.png" />
    </head><body>
      <div>View this post on Instagram</div>
    </body></html>
    """

    def respond(request: httpx.Request) -> httpx.Response:
        if "get_ruling_for_content" in str(request.url):
            return httpx.Response(200, json={"title": "", "description": "", "status": "ok"})
        return httpx.Response(200, text=generic_html)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/p/EmptyShell1/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert not res.ok
    assert res.error.code == "auth_required"
    assert res.error.hint


def test_shortcode_mismatch_in_json_is_rejected():
    payload = {
        "shortcode_media": {
            "shortcode": "OTHER_CODE",
            "is_video": False,
            "display_url": "https://scontent.cdninstagram.com/other.jpg",
            "owner": {"username": "other"},
        }
    }
    html = f"<script>window.__additionalDataLoaded('extra', {json.dumps(payload)});</script>"

    def respond(request: httpx.Request) -> httpx.Response:
        if "get_ruling_for_content" in str(request.url):
            return httpx.Response(200, json={"title": "", "description": "", "status": "ok"})
        return httpx.Response(200, text=html)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram("https://www.instagram.com/p/WantedCode1/", settings=Settings(), http_client=client, resolver=PUBLIC_DNS)

    assert not res.ok


# ---------------------------------------------------------------------------
# Authenticated BYO Cookie Path & Secret Redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("media_type", "extra", "expected_status", "expected_types"),
    [
        (
            1,
            {"image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/p.jpg", "width": 1080, "height": 1080}]}},
            "confirmed_non_av",
            ["image"],
        ),
        (
            2,
            {
                "video_duration": 22.4,
                "video_versions": [{"url": "https://scontent.fbcdn.net/v/r.mp4", "width": 720, "height": 1280}],
                "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/r.jpg", "width": 720, "height": 1280}]},
            },
            "confirmed_av",
            ["video"],
        ),
        (
            8,
            {
                "carousel_media": [
                    {"media_type": 1, "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/c1.jpg", "width": 640, "height": 640}]}},
                    {"media_type": 1, "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/c2.jpg", "width": 640, "height": 640}]}},
                ]
            },
            "confirmed_non_av",
            ["image", "image"],
        ),
    ],
)
def test_byo_cookie_media_info_api_types(tmp_path, media_type, extra, expected_status, expected_types):
    secret = "ig_secret_session_987"
    jar = _cookie_file(tmp_path, secret=secret)
    cfg = Settings(instagram_cookies_file=str(jar))
    seen_headers = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.url.host, request.url.path, request.headers.get("Cookie"), request.headers.get("X-IG-App-ID")))
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "code": "DLpwscZRshj",
                        "media_type": media_type,
                        "caption": {"text": "Authenticated caption #ig"},
                        "user": {"username": "auth_user", "full_name": "Auth User", "pk": "101"},
                        "taken_at": 1720000000,
                        "like_count": 321,
                        "comment_count": 14,
                        **extra,
                    }
                ],
                "status": "ok",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram(
            "https://www.instagram.com/p/DLpwscZRshj/",
            settings=cfg,
            http_client=client,
            resolver=PUBLIC_DNS,
            use_byo_cookie=True,
        )

    assert res.ok
    assert res.auth_mode_used == "byo_cookie"
    assert res.media_status == expected_status
    assert [m.type for m in res.media_urls] == expected_types
    assert res.text_content == "Authenticated caption #ig"
    assert seen_headers[0][0] == "www.instagram.com"
    assert seen_headers[0][1].startswith("/api/v1/media/")
    assert seen_headers[0][2] == f"sessionid={secret}"
    assert seen_headers[0][3] == ig_adapter.IG_APP_ID
    assert secret not in res.model_dump_json()


def test_byo_cookie_auto_fallback_and_expired_cookie_error(tmp_path):
    secret = "expired_session_xyz"
    jar = _cookie_file(tmp_path, secret=secret)
    cfg = Settings(instagram_cookies_file=str(jar))
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, bool(request.headers.get("Cookie"))))
        if "get_ruling_for_content" in request.url.path:
            return httpx.Response(200, json={"title": "", "description": "", "status": "ok"})
        if request.headers.get("Cookie"):
            return httpx.Response(401, json={"message": "login_required", "require_login": True})
        return httpx.Response(302, headers={"Location": "https://www.instagram.com/accounts/login/?is_from_rle"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram(
            "https://www.instagram.com/p/DLpwscZRshj/",
            settings=cfg,
            http_client=client,
            resolver=PUBLIC_DNS,
            use_byo_cookie=False,
        )

    assert not res.ok
    assert res.auth_mode_used == "byo_cookie"
    assert res.error.code == "auth_required"
    assert "expired" in res.error.message.lower() or "rejected" in res.error.message.lower()
    assert "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in res.error.hint
    assert secret not in res.model_dump_json()
    assert any(has_cookie for _, has_cookie in seen)


@pytest.mark.parametrize("shortcode", ["ZZZZZZZZZZZ", "AAAAAAAAAAA"])
def test_impossible_64bit_shortcode_returns_not_found_without_ruling_call(shortcode):
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/embed/captioned/" in str(request.url):
            return httpx.Response(
                302, headers={"Location": f"https://www.instagram.com/accounts/login/?next=%2Fp%2F{shortcode}%2F&is_from_rle"}
            )
        pytest.fail(f"Unexpected request for impossible shortcode {shortcode}: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram(
            f"https://www.instagram.com/p/{shortcode}/",
            settings=Settings(),
            http_client=client,
            resolver=PUBLIC_DNS,
        )

    assert not res.ok
    assert res.error.code == "not_found"
    assert "could not find" in res.error.message.lower()
    assert seen == [f"https://www.instagram.com/p/{shortcode}/embed/captioned/"]


def test_long_private_shortcode_login_wall_stays_auth_required():
    long_sc = "B" * 35
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://www.instagram.com/accounts/login/?is_from_rle"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram(
            f"https://www.instagram.com/p/{long_sc}/",
            settings=Settings(),
            http_client=client,
            resolver=PUBLIC_DNS,
        )

    assert not res.ok
    assert res.error.code == "auth_required"
    assert "long shortcode" in res.error.message.lower()
    assert seen == [f"https://www.instagram.com/p/{long_sc}/embed/captioned/"]


def test_api_path_scoped_cookie_is_never_forwarded_to_post_page(tmp_path):
    secret = "api_only_secret_456"
    jar = tmp_path / "api_only.cookies"
    jar.write_text(
        COOKIE_HEADER + f".instagram.com\tTRUE\t/api/v1/\tTRUE\t0\tsessionid\t{secret}\n",
        encoding="utf-8",
    )
    cfg = Settings(instagram_cookies_file=str(jar))
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Cookie")))
        if request.url.path.startswith("/api/v1/media/"):
            return httpx.Response(404)
        pytest.fail(f"Must not forward /api/v1/ cookie to non-API path: {request.url.path}")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res = resolve_instagram(
            "https://www.instagram.com/p/DLpwscZRshj/",
            settings=cfg,
            http_client=client,
            resolver=PUBLIC_DNS,
            use_byo_cookie=True,
        )

    assert not res.ok
    assert res.error.code == "auth_required"
    assert secret not in res.model_dump_json()
    assert len(seen) == 1 and seen[0][0].startswith("/api/v1/media/") and seen[0][1] == f"sessionid={secret}"


# ---------------------------------------------------------------------------
# Video download, Settings, _ytdlp, transcript, and keyframes routing
# ---------------------------------------------------------------------------


def test_download_instagram_video_and_photo_error(tmp_path):
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers.get("Referer"), request.headers.get("Cookie")))
        return httpx.Response(200, content=b"fake-mp4-bytes")

    video_post = ResolveResult(
        platform="instagram",
        id="CmXl7Usr6ww",
        canonical_url="https://www.instagram.com/reel/CmXl7Usr6ww/",
        media_status="confirmed_av",
        media_urls=[MediaItem(type="video", url="https://scontent.fbcdn.net/v/reel.mp4")],
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        out = download_instagram_video(video_post, tmp_path, Settings(), client, PUBLIC_DNS)
    assert out.read_bytes() == b"fake-mp4-bytes"
    assert seen == [("https://www.instagram.com/", None)]

    photo_post = ResolveResult(
        platform="instagram",
        id="DLpwscZRshj",
        canonical_url="https://www.instagram.com/p/DLpwscZRshj/",
        media_status="confirmed_non_av",
        media_urls=[MediaItem(type="image", url="https://scontent.cdninstagram.com/pic.jpg")],
    )
    with pytest.raises(UrlGuardError) as raised:
        download_instagram_video(photo_post, tmp_path, Settings(), None, PUBLIC_DNS)
    assert raised.value.code == "invalid_input"
    assert "image post" in raised.value.message.lower()


def test_settings_and_ytdlp_instagram_plumbing(monkeypatch):
    monkeypatch.setenv("SOCIAL_READER_INSTAGRAM_COOKIES_FILE", "/tmp/ig.txt")
    monkeypatch.setenv("SOCIAL_READER_INSTAGRAM_PROXY", " http://proxy.example:8080 ")
    cfg = Settings.from_env()
    assert cfg.instagram_cookies_file == "/tmp/ig.txt"
    assert cfg.instagram_proxy == "http://proxy.example:8080"
    assert cfg.proxy_for("instagram") == "http://proxy.example:8080"

    opts = _ytdlp.options(cfg, "instagram")
    assert opts["http_headers"] == {"Referer": "https://www.instagram.com/"}
    assert opts["proxy"] == "http://proxy.example:8080"

    photo_err = _ytdlp.access_error(DownloadError("ERROR: [Instagram] DLpwscZRshj: There is no video in this post"), "instagram")
    assert photo_err.code == "invalid_input"
    assert "image post" in photo_err.message.lower()

    rate_err = _ytdlp.access_error(DownloadError("HTTP Error 429: Too Many Requests"), "instagram")
    assert rate_err.code == "rate_limited"
    assert "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in rate_err.hint

    login_err = _ytdlp.access_error(DownloadError("Please login to view this video"), "instagram")
    assert login_err.code == "auth_required"
    assert "SOCIAL_READER_INSTAGRAM_COOKIES_FILE" in login_err.hint


def test_transcript_instagram_id_redirect_and_subtitle_note():
    assert _id_url("ig:DLpwscZRshj") == "https://www.instagram.com/p/DLpwscZRshj/"
    assert _id_url("instagram:CmXl7Usr6ww") == "https://www.instagram.com/p/CmXl7Usr6ww/"
    assert _needs_redirect_network("https://instagr.am/p/DLpwscZRshj/", Settings(), None, None, False) is True
    assert _needs_redirect_network("https://www.instagram.com/share/BA12345/", Settings(), None, None, False) is True
    assert _needs_redirect_network("https://www.instagram.com/p/DLpwscZRshj/", Settings(), None, None, False) is False

    tr = get_transcript("ig:DLpwscZRshj", allow_local_asr=False, settings=Settings(), resolver=PUBLIC_DNS)
    assert not tr.ok
    assert tr.platform == "instagram"
    assert tr.id == "DLpwscZRshj"
    assert tr.canonical_url == "https://www.instagram.com/p/DLpwscZRshj/"
    assert tr.error.code == "no_transcript"
    assert any("Instagram adapter does not expose public subtitle tracks" in w for w in tr.warnings)


def test_keyframes_instagram_fallback_photo_and_video(monkeypatch, tmp_path):
    # Force yt-dlp download to fail with 429 so _remote_media exercises Instagram fallback
    monkeypatch.setattr(keyframes, "_binary", lambda name, *_: f"/usr/bin/{name}")
    monkeypatch.setattr(keyframes, "_download_video", lambda *a, **kw: (_ for _ in ()).throw(DownloadError("HTTP Error 429")))

    photo_payload = {
        "shortcode_media": {
            "__typename": "GraphImage",
            "shortcode": "PhotoKeyf1",
            "is_video": False,
            "display_url": "https://scontent.cdninstagram.com/pic.jpg",
            "owner": {"username": "alice"},
        }
    }
    video_payload = {
        "shortcode_media": {
            "__typename": "GraphVideo",
            "shortcode": "VideoKeyf1",
            "is_video": True,
            "display_url": "https://scontent.cdninstagram.com/cover.jpg",
            "video_url": "https://scontent.fbcdn.net/v/clip.mp4",
            "video_duration": 10.0,
            "owner": {"username": "bob"},
        }
    }

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "PhotoKeyf1" in url:
            return httpx.Response(200, text=f"<script>window.__additionalDataLoaded('extra', {json.dumps(photo_payload)});</script>")
        if "VideoKeyf1" in url:
            return httpx.Response(200, text=f"<script>window.__additionalDataLoaded('extra', {json.dumps(video_payload)});</script>")
        if request.url.host == "scontent.fbcdn.net" or request.headers.get("Host") == "scontent.fbcdn.net":
            return httpx.Response(200, content=b"mp4-content")
        return httpx.Response(404)

    def fake_extract(ffmpeg, video, output, width, timestamp, count, timeout):
        output.write_bytes(JPEG_1X1)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        res_photo = keyframes.extract_keyframes(
            "https://www.instagram.com/p/PhotoKeyf1/",
            count=1,
            output_dir=str(tmp_path / "photo_out"),
            settings=Settings(media_cache_ttl_sec=0),
            http_client=client,
            resolver=PUBLIC_DNS,
            probe_duration=lambda *_: 10.0,
            frame_extractor=fake_extract,
        )
        res_video = keyframes.extract_keyframes(
            "https://www.instagram.com/reel/VideoKeyf1/",
            count=1,
            output_dir=str(tmp_path / "video_out"),
            settings=Settings(media_cache_ttl_sec=0),
            http_client=client,
            resolver=PUBLIC_DNS,
            probe_duration=lambda *_: 10.0,
            frame_extractor=fake_extract,
        )

    assert not res_photo.ok
    assert res_photo.error.code == "invalid_input"
    assert "image post" in res_photo.error.message.lower()

    assert res_video.ok
    assert res_video.platform == "instagram"
    assert len(res_video.frames) == 1


def test_resolve_link_dispatches_to_instagram(monkeypatch):
    called = []

    def fake_resolve(url, *, settings=None, use_byo_cookie=False):
        called.append((url, use_byo_cookie))
        return ResolveResult(platform="instagram", id="DLpwscZRshj", canonical_url="https://www.instagram.com/p/DLpwscZRshj/")

    monkeypatch.setattr(ig_adapter, "resolve_instagram", fake_resolve)
    res = resolve_link("https://www.instagram.com/p/DLpwscZRshj/", settings=Settings())
    assert res.ok and res.platform == "instagram"
    assert called == [("https://www.instagram.com/p/DLpwscZRshj/", False)]
