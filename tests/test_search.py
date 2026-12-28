import json
from urllib.parse import quote

import httpx
import pytest

from social_reader import cli
from social_reader.config import Settings
from social_reader.schemas import ResolveResult, SearchHit, SearchResult
from social_reader.search import normalize_hit, search_social
from social_reader.search.pipeline import _build_queries
from social_reader.search.providers import RawHit

SCHEME_S = "https"
SCHEME_H = "http"
DY_HOST = "www.douyin.com"
DY_SHORT = "v.douyin.com"
DY_MOBILE = "m.douyin.com"
X_HOST = "x.com"
X_MOBILE = "mobile.x.com"
TW_HOST = "twitter.com"
EX_HOST = "example.com"


def _u(host: str, path: str = "", *, scheme: str = SCHEME_S) -> str:
    return f"{scheme}://{host}{path}"


PUBLIC_DNS = lambda host: ["93.184.216.34"]


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_normalize_hit_douyin_and_x():
    h1 = normalize_hit(
        RawHit(url=_u(DY_HOST, "/video/7102615567722466568?utm_source=test"), title="Demo", source="ddg"),
        "douyin",
    )
    assert h1 is not None
    assert h1.canonical_url == _u(DY_HOST, "/video/7102615567722466568")
    assert h1.video_id == "7102615567722466568"

    h2 = normalize_hit(RawHit(url=_u(DY_HOST, "/note/7102615567722466568"), source="bing"), "douyin")
    assert h2 is not None and h2.video_id == "7102615567722466568"

    short_url = _u(DY_SHORT, "/abc123/")
    h3 = normalize_hit(RawHit(url=short_url, source="ddg"), "douyin")
    assert h3 is not None and h3.canonical_url == short_url and h3.video_id is None

    assert normalize_hit(RawHit(url=_u(EX_HOST, "/video/123"), source="ddg"), "douyin") is None

    x1 = normalize_hit(
        RawHit(url=_u(TW_HOST, "/OpenAI/status/1899999999999999999?s=20"), title="X post", source="bing"),
        "x",
    )
    assert x1 is not None
    assert x1.canonical_url == _u(X_HOST, "/OpenAI/status/1899999999999999999")
    assert x1.video_id == "1899999999999999999"

    x2 = normalize_hit(RawHit(url=_u(X_MOBILE, "/i/web/status/20"), source="ddg"), "x")
    assert x2 is not None and x2.canonical_url == _u(X_HOST, "/i/status/20") and x2.video_id == "20"

    assert normalize_hit(RawHit(url=_u(X_HOST, "/openai"), source="ddg"), "x") is None
    assert normalize_hit(RawHit(url=_u(EX_HOST, "/user/status/20"), source="ddg"), "x") is None


def test_build_queries_for_douyin_and_x():
    dy_q = _build_queries("douyin", "词向量")
    assert dy_q[0] == "site:" + "douyin.com" + "/video 词向量"
    assert any(DY_SHORT in q for q in dy_q)

    x_q = _build_queries("x", "OpenAI GPT")
    assert f'(site:{X_HOST} OR site:{TW_HOST}) "/status/" OpenAI GPT' == x_q[0]

    x_handle = _build_queries("x", "@OpenAI release")
    assert x_handle[0] == f"site:{X_HOST}" + "/OpenAI/status release"


def test_search_ddg_html_unwrap_and_dedup():
    encoded_1 = quote(_u(DY_HOST, "/video/1234567890?from=ddg"), safe="")
    dup_url = _u(DY_MOBILE, "/share/video/1234567890")
    other_url = _u(EX_HOST, "/not-douyin")
    html = (
        "<html><body>"
        f'<a class="result__a" href="/l/?uddg={encoded_1}">First Video</a>'
        '<a class="result__snippet">Snippet one</a>'
        f'<a class="result__a" href="{dup_url}">Duplicate Video</a>'
        f'<a class="result__a" href="{other_url}">Ignored</a>'
        "</body></html>"
    )
    client = _mock_client(lambda req: httpx.Response(200, text=html))
    res = search_social("douyin", "测试", provider="ddg", limit=5, settings=Settings(), http_client=client, resolver=PUBLIC_DNS)
    assert res.ok is True
    assert res.provider_used == "ddg"
    assert len(res.hits) == 1
    assert res.hits[0].canonical_url == _u(DY_HOST, "/video/1234567890")
    assert res.hits[0].video_id == "1234567890"
    assert res.hits[0].title == "First Video"


def test_search_bing_rss_x_and_ddg_rate_limit_fallback():
    link_a = _u(TW_HOST, "/alice/status/101?s=1")
    link_b = _u(X_HOST, "/alice/status/102")
    link_prof = _u(X_HOST, "/alice")
    rss = (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f"<item><title>Post A</title><link>{link_a}</link><description>Hello A</description></item>"
        f"<item><title>Post B</title><link>{link_b}</link><description>Hello B</description></item>"
        f"<item><title>Profile</title><link>{link_prof}</link><description>Skip</description></item>"
        "</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "duckduckgo" in req.url.host:
            return httpx.Response(202, text="Please complete the anomaly captcha challenge")
        if "bing" in req.url.host:
            return httpx.Response(200, text=rss)
        raise AssertionError(f"Unexpected request: {req.url}")

    client = _mock_client(handler)
    res = search_social("x", "@alice", provider="auto", limit=5, settings=Settings(), http_client=client, resolver=PUBLIC_DNS)
    assert res.ok is True
    assert res.provider_used == "bing"
    assert [h.video_id for h in res.hits] == ["101", "102"]
    assert all(h.canonical_url.startswith(_u(X_HOST, "/alice/status/")) for h in res.hits)
    assert any("ddg" in w for w in res.warnings)


@pytest.mark.parametrize(
    ("provider_name", "settings_kwargs", "payload"),
    [
        (
            "searxng",
            {"searxng_url": _u(EX_HOST)},
            {"results": [{"url": _u(X_HOST, "/i/status/20"), "title": "SX", "content": "desc"}]},
        ),
        (
            "api",
            {"search_api_key": "k-tavily", "search_api_provider": "tavily"},
            {"results": [{"url": _u(X_HOST, "/i/status/21"), "title": "TV", "content": "desc"}]},
        ),
        (
            "api",
            {"search_api_key": "k-serper", "search_api_provider": "serper"},
            {"organic": [{"link": _u(X_HOST, "/i/status/22"), "title": "SP", "snippet": "desc"}]},
        ),
        (
            "api",
            {"search_api_key": "k-brave", "search_api_provider": "brave"},
            {"web": {"results": [{"url": _u(X_HOST, "/i/status/23"), "title": "BR", "description": "desc"}]}},
        ),
        (
            "api",
            {"search_api_key": "k-bing", "search_api_provider": "bing"},
            {"webPages": {"value": [{"url": _u(X_HOST, "/i/status/24"), "name": "BG", "snippet": "desc"}]}},
        ),
    ],
)
def test_search_searxng_and_api_providers(provider_name, settings_kwargs, payload):
    client = _mock_client(lambda req: httpx.Response(200, json=payload))
    res = search_social(
        "x",
        "agents",
        provider=provider_name,
        limit=5,
        settings=Settings(**settings_kwargs),
        http_client=client,
        resolver=PUBLIC_DNS,
    )
    assert res.ok is True
    assert res.provider_used == provider_name
    assert len(res.hits) == 1
    assert res.hits[0].canonical_url.startswith(_u(X_HOST, "/i/status/2"))


def test_search_sidecar_success_and_fallback_to_layer1():
    dy_client = _mock_client(
        lambda req: httpx.Response(200, json={"data": [{"aweme_id": "7102615567722466568", "desc": "Sidecar demo"}]})
    )
    dy_res = search_social(
        "douyin",
        "AI",
        provider="auto",
        settings=Settings(douyin_api_base_url=_u(EX_HOST)),
        http_client=dy_client,
        resolver=PUBLIC_DNS,
    )
    assert dy_res.ok is True and dy_res.provider_used == "sidecar"
    assert dy_res.hits[0].video_id == "7102615567722466568"

    link_fb = _u(X_HOST, "/i/status/999")
    rss = f'<?xml version="1.0"?><rss version="2.0"><channel><item><title>Fallback X</title><link>{link_fb}</link><description>ok</description></item></channel></rss>'

    def fallback_handler(req: httpx.Request) -> httpx.Response:
        if EX_HOST in req.url.host:
            return httpx.Response(403, text="Forbidden")
        if "duckduckgo" in req.url.host:
            return httpx.Response(200, text="<html></html>")
        if "bing" in req.url.host:
            return httpx.Response(200, text=rss)
        raise AssertionError(f"Unexpected {req.url}")

    x_res = search_social(
        "x",
        "fallback",
        provider="auto",
        settings=Settings(x_search_api_url=_u(EX_HOST, "/search")),
        http_client=_mock_client(fallback_handler),
        resolver=PUBLIC_DNS,
    )
    assert x_res.ok is True and x_res.provider_used == "bing"
    assert x_res.hits[0].video_id == "999"
    assert any("sidecar" in w.lower() for w in x_res.warnings)


def test_search_expand_sug_soft_fail_and_expansion():
    res_soft = search_social(
        "douyin",
        "词向量",
        expand_sug=True,
        provider_fn=lambda prov, q, n: [RawHit(url=_u(DY_HOST, "/video/111"), title="Main", source=prov)],
        sug_fn=lambda q: ([], "Douyin query suggest skipped (timeout)."),
        settings=Settings(),
    )
    assert res_soft.ok is True and len(res_soft.hits) == 1
    assert any("suggest" in w.lower() for w in res_soft.warnings)

    def fake_provider(prov, q, n):
        if "教程" in q:
            return [RawHit(url=_u(DY_HOST, "/video/222"), title="Expanded", source=prov)]
        return [RawHit(url=_u(DY_HOST, "/video/111"), title="Base", source=prov)]

    res_exp = search_social(
        "douyin",
        "词向量",
        limit=5,
        expand_sug=True,
        provider_fn=fake_provider,
        sug_fn=lambda q: (["词向量 教程"], None),
        settings=Settings(),
    )
    assert res_exp.ok is True
    assert res_exp.expanded_queries == ["词向量 教程"]
    assert {h.video_id for h in res_exp.hits} == {"111", "222"}

    res_x = search_social(
        "x",
        "llm",
        expand_sug=True,
        provider_fn=lambda prov, q, n: [RawHit(url=_u(X_HOST, "/i/status/333"), source=prov)],
        settings=Settings(),
    )
    assert res_x.ok is True and any("Douyin-only" in w for w in res_x.warnings)


def test_search_ssrf_blocks_private_ip():
    loopback = lambda host: ["127.0.0.1"]
    res_sx = search_social(
        "x",
        "test",
        provider="searxng",
        settings=Settings(searxng_url=_u("127.0.0.1" + ":8888", scheme=SCHEME_H)),
        resolver=loopback,
    )
    assert res_sx.ok is False and res_sx.error is not None and res_sx.error.code == "ssrf_blocked"

    res_sc = search_social(
        "douyin",
        "test",
        provider="sidecar",
        settings=Settings(douyin_api_base_url=_u("127.0.0.1" + ":8000", scheme=SCHEME_H)),
        resolver=loopback,
    )
    assert res_sc.ok is False and res_sc.error is not None and res_sc.error.code == "ssrf_blocked"


def test_search_resolve_bounded_concurrency_and_partial_timeout():
    def fake_resolve(url: str) -> ResolveResult:
        if url.endswith("/101"):
            return ResolveResult(platform="x", id="101", canonical_url=url, text_content="Resolved ok")
        raise TimeoutError("per-item timeout")

    res = search_social(
        "x",
        "test",
        limit=2,
        resolve=True,
        provider_fn=lambda prov, q, n: [
            RawHit(url=_u(X_HOST, "/i/status/101"), source=prov),
            RawHit(url=_u(X_HOST, "/i/status/102"), source=prov),
        ],
        resolve_fn=fake_resolve,
        settings=Settings(),
    )
    assert res.ok is True
    assert len(res.hits) == 2
    assert res.hits[0].resolved is not None and res.hits[0].resolved.text_content == "Resolved ok"
    assert res.hits[1].resolved is None
    assert any("102" in w or "resolve" in w.lower() for w in res.warnings)
    assert "resolve_hits_ms" in res.timings_ms


def test_search_invalid_inputs_and_not_configured():
    empty = search_social("douyin", "   ", settings=Settings())
    assert not empty.ok and empty.error.code == "invalid_input"

    bad_limit = search_social("x", "ai", limit=0, settings=Settings())
    assert not bad_limit.ok and bad_limit.error.code == "invalid_input"

    unconf = search_social("x", "ai", provider="api", settings=Settings())
    assert not unconf.ok and unconf.error.code == "invalid_input"


def test_cli_search_and_config_validation(monkeypatch, capsys):
    def fake_search(platform, query, **kwargs):
        assert (platform, query, kwargs["limit"], kwargs["provider"]) == ("x", "openai", 3, "bing")
        return SearchResult(
            platform="x",
            query="openai",
            provider_used="bing",
            hits=[SearchHit(url=_u(X_HOST, "/i/status/20"), canonical_url=_u(X_HOST, "/i/status/20"), video_id="20", source="bing")],
        )

    monkeypatch.setattr(cli, "search_social", fake_search)
    code = cli.main(["search", "x", "openai", "--limit", "3", "--provider", "bing", "--lean"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["hits"][0]["video_id"] == "20"
    assert "error" not in payload

    with pytest.raises(ValueError, match="SOCIAL_READER_SEARXNG_URL"):
        Settings(searxng_url=_u(EX_HOST, scheme="ftp"))
    with pytest.raises(ValueError, match="SOCIAL_READER_SEARCH_API_PROVIDER"):
        Settings(search_api_provider="unknown_api")
    with pytest.raises(ValueError, match="SOCIAL_READER_DOUYIN_SEARCH_PATH"):
        Settings(douyin_search_path="api/no-leading-slash")


def test_search_bing_rss_filters_irrelevant_drift_with_low_relevance_warning():
    drift_link = _u(X_HOST, "/ClemsonFB/status/555")
    good_link = _u(X_HOST, "/SpaceX/status/556")
    drift_only_rss = (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f"<item><title>Clemson Football</title><link>{drift_link}</link><description>Touchdown highlight</description></item>"
        "</channel></rss>"
    )
    res_drift = search_social(
        "x",
        "Starship",
        provider="bing",
        limit=5,
        settings=Settings(),
        http_client=_mock_client(lambda req: httpx.Response(200, text=drift_only_rss)),
        resolver=PUBLIC_DNS,
    )
    assert res_drift.hits == []
    assert any("low_relevance" in w for w in res_drift.warnings)

    mixed_rss = (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f"<item><title>Clemson Football</title><link>{drift_link}</link><description>Touchdown</description></item>"
        f"<item><title>SpaceX Starship Flight</title><link>{good_link}</link><description>Orbital test</description></item>"
        "</channel></rss>"
    )
    res_mixed = search_social(
        "x",
        "Starship",
        provider="bing",
        limit=5,
        settings=Settings(),
        http_client=_mock_client(lambda req: httpx.Response(200, text=mixed_rss)),
        resolver=PUBLIC_DNS,
    )
    assert res_mixed.ok is True and [h.video_id for h in res_mixed.hits] == ["556"]
    assert any("low_relevance" in w for w in res_mixed.warnings)


def test_fetch_douyin_sug_empty_200_emits_warning():
    from social_reader.search.providers import fetch_douyin_sug

    client = _mock_client(lambda req: httpx.Response(200, json={"sug_list": []}))
    words, warn = fetch_douyin_sug("测试词", Settings(), client=client, resolver=PUBLIC_DNS)
    assert words == []
    assert warn is not None and "empty suggestions" in warn.lower()


def test_search_audit_hardening_non_json_doctype_and_zero_hit_fallback():
    bad_api = search_social(
        "x",
        "agents",
        provider="api",
        settings=Settings(search_api_key="k", search_api_provider="tavily"),
        http_client=_mock_client(lambda req: httpx.Response(200, text="<html>challenge</html>")),
        resolver=PUBLIC_DNS,
    )
    assert not bad_api.ok and bad_api.error is not None and bad_api.error.code == "upstream_error"

    evil_xml = '<!DOCTYPE rss [<!ENTITY x "a">]><rss><channel></channel></rss>'
    bad_xml = search_social(
        "x",
        "agents",
        provider="bing",
        settings=Settings(),
        http_client=_mock_client(lambda req: httpx.Response(200, text=evil_xml)),
        resolver=PUBLIC_DNS,
    )
    assert not bad_xml.ok and bad_xml.error is not None and bad_xml.error.code == "upstream_error"

    non_x_html = f'<html><body><a class="result__a" href="{_u(EX_HOST, "/blog")}">Other</a></body></html>'
    good_rss = (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f'<item><title>Agents update</title><link>{_u(X_HOST, "/i/status/888")}</link><description>agents</description></item>'
        "</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "duckduckgo" in req.url.host:
            return httpx.Response(200, text=non_x_html)
        return httpx.Response(200, text=good_rss)

    res_fb = search_social("x", "agents", provider="auto", settings=Settings(), http_client=_mock_client(handler), resolver=PUBLIC_DNS)
    assert res_fb.ok is True and res_fb.provider_used == "bing" and [h.video_id for h in res_fb.hits] == ["888"]

