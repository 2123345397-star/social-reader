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
        f'<a class="result__a" href="/l/?uddg={encoded_1}">First 测试 Video</a>'
        '<a class="result__snippet">Snippet one</a>'
        f'<a class="result__a" href="{dup_url}">Duplicate 测试 Video</a>'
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
    assert res.hits[0].title == "First 测试 Video"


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
            {"results": [{"url": _u(X_HOST, "/i/status/20"), "title": "SX agents", "content": "desc"}]},
        ),
        (
            "api",
            {"search_api_key": "k-tavily", "search_api_provider": "tavily"},
            {"results": [{"url": _u(X_HOST, "/i/status/21"), "title": "TV agents", "content": "desc"}]},
        ),
        (
            "api",
            {"search_api_key": "k-serper", "search_api_provider": "serper"},
            {"organic": [{"link": _u(X_HOST, "/i/status/22"), "title": "SP agents", "snippet": "desc"}]},
        ),
        (
            "api",
            {"search_api_key": "k-brave", "search_api_provider": "brave"},
            {"web": {"results": [{"url": _u(X_HOST, "/i/status/23"), "title": "BR agents", "description": "desc"}]}},
        ),
        (
            "api",
            {"search_api_key": "k-bing", "search_api_provider": "bing"},
            {"webPages": {"value": [{"url": _u(X_HOST, "/i/status/24"), "name": "BG agents", "snippet": "desc"}]}},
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
        provider_fn=lambda prov, q, n: [RawHit(url=_u(DY_HOST, "/video/111"), title="词向量 讲解", source=prov)],
        sug_fn=lambda q: ([], "Douyin query suggest skipped (timeout)."),
        settings=Settings(),
    )
    assert res_soft.ok is True and len(res_soft.hits) == 1
    assert any("suggest" in w.lower() for w in res_soft.warnings)

    def fake_provider(prov, q, n):
        if "教程" in q:
            return [RawHit(url=_u(DY_HOST, "/video/222"), title="词向量 教程", source=prov)]
        return [RawHit(url=_u(DY_HOST, "/video/111"), title="词向量 基础", source=prov)]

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
            return ResolveResult(platform="x", id="101", canonical_url=url, text_content="Resolved test ok")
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
    assert res.hits[0].resolved is not None and res.hits[0].resolved.text_content == "Resolved test ok"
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


def test_search_ddg_rate_limit_then_bing_empty_is_no_results_not_rate_limited():
    irrelevant_items = "".join(
        f"<item><title>Weather Update {i}</title><link>{_u(X_HOST, f'/news/status/{700 + i}')}</link>"
        f"<description>Sunny afternoon forecast</description></item>"
        for i in range(7)
    )
    rss = f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>{irrelevant_items}</channel></rss>'

    def handler(req: httpx.Request) -> httpx.Response:
        if "duckduckgo" in req.url.host:
            return httpx.Response(202, text="anomaly-modal challenge")
        return httpx.Response(200, text=rss)

    res = search_social("x", "奶蛙", provider="auto", limit=5, settings=Settings(), http_client=_mock_client(handler), resolver=PUBLIC_DNS)
    assert res.ok is True
    assert res.status == "no_results"
    assert res.partial_success is True
    assert res.error is None
    assert res.hits == []
    assert [a.provider for a in res.provider_attempts] == ["ddg", "bing"]
    assert res.provider_attempts[0].ok is False and res.provider_attempts[0].error_code == "rate_limited"
    assert res.provider_attempts[1].ok is True and res.provider_attempts[1].filtered_irrelevant >= 7
    assert any("do not prove no content exists" in w for w in res.warnings)

    blocked = search_social(
        "douyin", "奶蛙", provider="auto", settings=Settings(),
        http_client=_mock_client(lambda req: httpx.Response(429, text="blocked")),
        resolver=PUBLIC_DNS,
    )
    assert blocked.ok is False and blocked.status == "provider_blocked"
    assert blocked.error is not None and blocked.error.code == "rate_limited"
    assert [a.provider for a in blocked.provider_attempts] == ["ddg", "bing"]
    assert all(not a.ok for a in blocked.provider_attempts)


def test_search_unified_relevance_filters_ddg_drift_and_falls_back_to_bing():
    ddg_weather = (
        "<html><body>"
        f'<a class="result__a" href="{_u(X_HOST, "/weather/status/1001")}">今日天气预报 阴转多云</a>'
        '<a class="result__snippet">明天降雨概率 20%</a>'
        "</body></html>"
    )
    bing_frog = (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f'<item><title>奶蛙饲养与环境布置指南</title><link>{_u(X_HOST, "/pet/status/1002")}</link>'
        '<description>新手养奶蛙必看</description></item>'
        "</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "duckduckgo" in req.url.host:
            return httpx.Response(200, text=ddg_weather)
        return httpx.Response(200, text=bing_frog)

    res = search_social("x", "奶蛙", provider="auto", limit=5, settings=Settings(), http_client=_mock_client(handler), resolver=PUBLIC_DNS)
    assert res.ok is True and res.status == "ok"
    assert res.provider_used == "bing"
    assert [h.video_id for h in res.hits] == ["1002"]
    assert res.hits[0].relevance == "high" and res.hits[0].relevance_reason == "exact_query_match"
    assert res.provider_attempts[0].provider == "ddg" and res.provider_attempts[0].filtered_irrelevant >= 1
    assert res.provider_attempts[1].provider == "bing" and res.provider_attempts[1].accepted_hits == 1


def test_search_expand_sug_triggers_when_original_query_has_zero_hits():
    seen_queries: list[str] = []

    def provider(prov: str, q: str, n: int) -> list[RawHit]:
        seen_queries.append(q)
        if "饲养" in q:
            return [RawHit(url=_u(DY_HOST, "/video/777001"), title="奶蛙 饲养 避坑指南", source=prov)]
        return []

    res = search_social(
        "douyin", "奶蛙", provider="bing", expand_sug=True, limit=5,
        provider_fn=provider, sug_fn=lambda q: (["奶蛙 饲养"], None), settings=Settings(),
    )
    assert res.ok is True and res.status == "ok"
    assert res.original_query == "奶蛙"
    assert res.applied_queries == ["奶蛙", "奶蛙 饲养"]
    assert any("饲养" in q for q in seen_queries)
    assert [h.video_id for h in res.hits] == ["777001"]
    assert res.hits[0].applied_query == "奶蛙 饲养"


def test_search_video_only_filters_and_prioritizes_verified_videos(monkeypatch, capsys):
    from social_reader import server
    from social_reader.schemas import MediaItem

    raw_dy = [
        RawHit(url=_u(DY_HOST, "/note/901"), title="奶蛙 图文笔记", source="bing"),
        RawHit(url=_u(DY_SHORT, "/frogshort/"), title="奶蛙 未知短链", source="bing"),
        RawHit(url=_u(DY_HOST, "/video/902"), title="奶蛙 实拍视频", source="bing"),
    ]
    res_unverified = search_social(
        "douyin", "奶蛙", provider="bing", media_type="video",
        provider_fn=lambda p, q, n: raw_dy, settings=Settings(),
    )
    assert res_unverified.ok is True and res_unverified.media_type_filter == "video"
    assert [h.canonical_url for h in res_unverified.hits] == [_u(DY_HOST, "/video/902"), _u(DY_SHORT, "/frogshort/")]
    assert res_unverified.hits[0].media_type == "video" and res_unverified.hits[0].media_verified is False
    assert res_unverified.hits[1].media_type == "unverified" and res_unverified.hits[1].media_verified is False
    assert any("unverified" in w for w in res_unverified.warnings)

    raw_x = [
        RawHit(url=_u(X_HOST, "/u/status/501"), title="奶蛙 帖子1", source="bing"),
        RawHit(url=_u(X_HOST, "/u/status/502"), title="奶蛙 帖子2", source="bing"),
        RawHit(url=_u(X_HOST, "/u/status/503"), title="奶蛙 帖子3", source="bing"),
    ]

    def resolve_x_hit(url: str) -> ResolveResult:
        if url.endswith("/501"):
            return ResolveResult(platform="x", id="501", canonical_url=url, text_content="text only")
        if url.endswith("/502"):
            return ResolveResult(platform="x", id="502", canonical_url=url, media_urls=[MediaItem(type="video", url="https://v.example/a.mp4")])
        raise TimeoutError("slow")

    res_verified = search_social(
        "x", "奶蛙", provider="bing", media_type="video", resolve=True,
        provider_fn=lambda p, q, n: raw_x, resolve_fn=resolve_x_hit, settings=Settings(),
    )
    assert res_verified.ok is True and res_verified.partial_success is True
    assert [h.video_id for h in res_verified.hits] == ["502", "503"]
    assert res_verified.hits[0].media_type == "video" and res_verified.hits[0].media_verified is True
    assert res_verified.hits[1].media_type == "unverified" and res_verified.hits[1].media_verified is False

    seen_mt: list[str] = []
    monkeypatch.setattr(cli, "search_social", lambda p, q, **kw: (seen_mt.append(kw.get("media_type", "any")), SearchResult(platform=p, query=q))[1])
    assert cli.main(["search", "x", "奶蛙", "--video-only"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(server, "run_search", lambda p, q, **kw: (seen_mt.append(kw.get("media_type", "any")), SearchResult(platform=p, query=q))[1])
    server.search_social_links("x", "奶蛙", media_type="video")
    assert seen_mt == ["video", "video"]


def test_search_resolve_timeout_keeps_hits_as_partial_success():
    import time

    def slow_resolve(url: str) -> ResolveResult:
        time.sleep(0.35)
        return ResolveResult(platform="x", id="1", canonical_url=url)

    started = time.perf_counter()
    res = search_social(
        "x", "奶蛙", limit=3, resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [
            RawHit(url=_u(X_HOST, f"/u/status/{300 + i}"), title=f"奶蛙 {i}", source=p) for i in range(3)
        ],
        resolve_fn=slow_resolve,
        settings=Settings(total_timeout_sec=0.12, resolve_timeout_sec=0.5),
    )
    elapsed = time.perf_counter() - started
    assert elapsed < 0.32
    assert res.ok is True
    assert res.status == "partial_success"
    assert res.partial_success is True
    assert res.error is None
    assert len(res.hits) == 3
    assert all(h.resolve_status == "timeout" and h.resolve_error_code == "timeout" for h in res.hits)
    assert res.resolve_summary == {"requested": 3, "succeeded": 0, "failed": 0, "timed_out": 3, "skipped": 0, "limit_returned": 3}


def test_search_resolve_exception_recorded_per_hit_not_swallowed():
    def flaky_resolve(url: str) -> ResolveResult:
        if url.endswith("/401"):
            return ResolveResult(platform="x", id="401", canonical_url=url, text_content="奶蛙 ok")
        raise ValueError("bad payload cookie=topsecret")

    res = search_social(
        "x", "奶蛙", limit=2, resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [
            RawHit(url=_u(X_HOST, "/u/status/401"), title="奶蛙 1", source=p),
            RawHit(url=_u(X_HOST, "/u/status/402"), title="奶蛙 2", source=p),
        ],
        resolve_fn=flaky_resolve,
        settings=Settings(),
    )
    assert res.ok is True and res.partial_success is True and res.status == "partial_success"
    assert res.hits[0].resolve_status == "ok" and res.hits[0].resolved is not None
    assert res.hits[1].resolved is None and res.hits[1].resolve_status == "failed"
    assert res.hits[1].resolve_error_code == "upstream_error"
    assert "ValueError" in (res.hits[1].resolve_error_message or "")
    assert "topsecret" not in res.model_dump_json()
    assert res.resolve_summary == {"requested": 2, "succeeded": 1, "failed": 1, "timed_out": 0, "skipped": 0, "limit_returned": 2}
    assert any("Resolved 1 of 2" in w and "1 failed" in w for w in res.warnings)


def test_doctor_reports_search_providers_sanitized(monkeypatch, capsys):
    monkeypatch.setenv("SOCIAL_READER_SEARXNG_URL", "https://search.example")
    monkeypatch.setenv("SOCIAL_READER_SEARCH_API_KEY", "sk-secret-value")
    monkeypatch.setenv("SOCIAL_READER_SEARCH_API_PROVIDER", "tavily")
    assert cli.main(["doctor"]) == 0
    raw = capsys.readouterr().out
    assert "sk-secret-value" not in raw
    data = json.loads(raw)
    assert "searxng" in data["search"]["configured_providers"]
    assert "api:tavily" in data["search"]["configured_providers"]
    assert data["search"]["provider_order"]["x"][:2] == ["searxng", "api"]
    assert data["search"]["providers"]["api"]["configured"] is True
    assert data["search"]["providers"]["ddg"]["public_fallback"] is True
    assert data["search"]["last_status_scope"] == "current_process"
    assert "empty suggestions" in data["search"]["douyin_sug_note"].lower()


def test_p0_concurrent_resolve_preserves_fast_completed_hit_when_first_is_slow():
    import time
    from social_reader.schemas import MediaItem

    def staggered_resolve(url: str) -> ResolveResult:
        if url.endswith("/801"):
            time.sleep(0.40)
            return ResolveResult(platform="x", id="801", canonical_url=url, text_content="奶蛙 slow")
        time.sleep(0.01)
        return ResolveResult(
            platform="x", id="802", canonical_url=url, text_content="奶蛙 fast video",
            media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/fast.mp4"))],
        )

    res = search_social(
        "x", "奶蛙", limit=2, media_type="video", resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [
            RawHit(url=_u(X_HOST, "/u/status/801"), title="奶蛙 1", source=p),
            RawHit(url=_u(X_HOST, "/u/status/802"), title="奶蛙 2", source=p),
        ],
        resolve_fn=staggered_resolve,
        settings=Settings(total_timeout_sec=0.16, resolve_timeout_sec=0.5),
    )
    assert res.ok is True and res.status == "partial_success"
    assert res.resolve_summary is not None
    assert res.resolve_summary["succeeded"] == 1
    assert res.resolve_summary["timed_out"] == 1
    by_id = {h.video_id: h for h in res.hits}
    assert by_id["802"].resolve_status == "ok" and by_id["802"].media_verified is True and by_id["802"].media_type == "video"
    assert by_id["801"].resolve_status == "timeout"


def test_p0_video_only_overcollects_and_backfills_past_text_only_hit():
    from social_reader.schemas import MediaItem

    def resolve_x_video(url: str) -> ResolveResult:
        if url.endswith("/601"):
            return ResolveResult(platform="x", id="601", canonical_url=url, text_content="奶蛙 纯文字帖")
        return ResolveResult(
            platform="x", id="602", canonical_url=url, text_content="奶蛙 实拍视频",
            media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/v.mp4"))],
        )

    res = search_social(
        "x", "奶蛙", limit=1, media_type="video", resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [
            RawHit(url=_u(X_HOST, "/u/status/601"), title="奶蛙 1", source=p),
            RawHit(url=_u(X_HOST, "/u/status/602"), title="奶蛙 2", source=p),
        ],
        resolve_fn=resolve_x_video,
        settings=Settings(),
    )
    assert res.ok is True and res.status == "ok"
    assert [h.video_id for h in res.hits] == ["602"]
    assert res.hits[0].media_type == "video" and res.hits[0].media_verified is True


def test_p1_weak_genre_tokens_and_exact_handle_matching():
    from social_reader.search.pipeline import _assess_relevance

    weak_hit = SearchHit(
        url=_u(X_HOST, "/u/status/700"), canonical_url=_u(X_HOST, "/u/status/700"),
        video_id="700", title="A funny video", source="bing",
    )
    rel, reason = _assess_relevance(weak_hit, "奶蛙 video")
    assert rel == "low" and reason == "weak_genre_token_only"

    fake_handle_hit = SearchHit(
        url=_u(X_HOST, "/NASAFake/status/701"), canonical_url=_u(X_HOST, "/NASAFake/status/701"),
        video_id="701", title="Update from @NASAFake today", source="bing",
    )
    rel_fake, _ = _assess_relevance(fake_handle_hit, "@NASA")
    assert rel_fake == "low"

    real_handle_hit = SearchHit(
        url=_u(X_HOST, "/NASA/status/702"), canonical_url=_u(X_HOST, "/NASA/status/702"),
        video_id="702", title="Launch update", source="bing",
    )
    rel_real, reason_real = _assess_relevance(real_handle_hit, "@NASA")
    assert rel_real == "high" and reason_real == "handle_match"


def test_p1_unrelated_sug_expansions_rejected():
    from social_reader.search.pipeline import _select_expansions

    assert _select_expansions("奶蛙", ["天气预报", "热门电影"]) == []
    assert _select_expansions("奶蛙", ["天气预报", "奶蛙 饲养"]) == ["奶蛙 饲养"]

    seen_q: list[str] = []

    def prov(name: str, q: str, n: int) -> list[RawHit]:
        seen_q.append(q)
        if "天气预报" in q:
            return [RawHit(url=_u(DY_HOST, "/video/999001"), title="今日天气预报", source=name)]
        return []

    res = search_social(
        "douyin", "奶蛙", provider="bing", expand_sug=True, limit=5,
        provider_fn=prov, sug_fn=lambda q: (["天气预报", "热门电影"], None), settings=Settings(),
    )
    assert res.hits == []
    assert not any("天气预报" in q for q in seen_q)


def test_p1_post_resolve_relevance_reevaluation_drops_irrelevant_and_backfills():
    from social_reader.schemas import MediaItem

    def resolve_fn(url: str) -> ResolveResult:
        if url.endswith("/911"):
            return ResolveResult(
                platform="x", id="911", canonical_url=url, text_content="今天天气预报阴转多云",
                media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/weather.mp4"))],
            )
        return ResolveResult(
            platform="x", id="912", canonical_url=url, text_content="奶蛙喂食日常",
            media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/frog.mp4"))],
        )

    res = search_social(
        "x", "奶蛙", limit=1, media_type="video", resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [
            RawHit(url=_u(X_HOST, "/u/status/911"), title=None, snippet=None, source=p),
            RawHit(url=_u(X_HOST, "/u/status/912"), title=None, snippet=None, source=p),
        ],
        resolve_fn=resolve_fn,
        settings=Settings(),
    )
    assert res.ok is True and [h.video_id for h in res.hits] == ["912"]
    assert res.hits[0].relevance == "high"
    assert any("did not match the query" in w for w in res.warnings)


def test_p1_bing_rss_unwrap_and_normalization_diagnostics():
    import base64

    target = _u(DY_HOST, "/video/7102615567722466568")
    b64 = base64.urlsafe_b64encode(target.encode("utf-8")).decode("ascii").rstrip("=")
    bing_ck = _u("www.bing.com", f"/ck/a?u=a1{b64}")
    rss = (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f"<item><title>奶蛙 视频</title><link>{bing_ck}</link><description>奶蛙</description></item>"
        "</channel></rss>"
    )
    res = search_social(
        "douyin", "奶蛙", provider="bing", limit=5, settings=Settings(),
        http_client=_mock_client(lambda req: httpx.Response(200, text=rss)),
        resolver=PUBLIC_DNS,
    )
    assert res.ok is True and [h.video_id for h in res.hits] == ["7102615567722466568"]

    bad_rss = (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f'<item><title>Other</title><link>{_u(EX_HOST, "/news")}</link><description>x</description></item>'
        f'<item><title>Profile</title><link>{_u(DY_HOST, "/user/abc")}</link><description>x</description></item>'
        "</channel></rss>"
    )
    res_bad = search_social(
        "douyin", "奶蛙", provider="bing", limit=5, settings=Settings(),
        http_client=_mock_client(lambda req: httpx.Response(200, text=bad_rss)),
        resolver=PUBLIC_DNS,
    )
    att = res_bad.provider_attempts[0]
    assert att.raw_hits == 2 * att.queries_run and att.normalized_hits == 0
    assert att.filtered_wrong_platform == att.queries_run and att.filtered_unsupported_path == att.queries_run
    assert any("URL normalization" in w for w in res_bad.warnings)


def test_p1_read_ocr_auto_enables_keyframes_and_prefer_muxed(monkeypatch, capsys):
    from social_reader.schemas import KeyframeResult, TranscriptResult

    seen: dict[str, object] = {}
    monkeypatch.setattr(
        cli, "resolve_link",
        lambda url, **kw: ResolveResult(platform="douyin", id="123", canonical_url=_u(DY_HOST, "/video/123")),
    )

    def fake_tr(url, **kw):
        seen["prefer_muxed"] = kw.get("prefer_muxed")
        return TranscriptResult(platform="douyin", id="123", source="local_asr", full_text="hello")

    def fake_kf(url, **kw):
        seen["kf_ocr"] = kw.get("ocr")
        return KeyframeResult(platform="douyin", id="123", source_type="url", ocr_text="caption")

    monkeypatch.setattr(cli, "get_transcript", fake_tr)
    monkeypatch.setattr(cli, "extract_keyframes", fake_kf)
    code = cli.main(["read", _u(DY_HOST, "/video/123"), "--asr", "--ocr"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert seen["prefer_muxed"] is True and seen["kf_ocr"] is True
    assert payload["stages"]["keyframes"] == "ok" and payload["stages"]["ocr"] == "ok"


def test_p2_douyin_playwm_caps_keyframe_window_to_metadata_duration(tmp_path):
    from social_reader.keyframes import _write_frames
    from social_reader.schemas import KeyframeResult

    video = tmp_path / "demo.mp4"
    video.write_bytes(b"fake")
    sampled: list[float] = []

    def fake_extract(ffmpeg, vid, out, width, ts, count, timeout):
        sampled.append(ts)
        # Write a minimal valid SOF0 JPEG header so _jpeg_size succeeds
        out.write_bytes(b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x20\x00\x40\x01\x01\x11\x00\xff\xd9")

    res = KeyframeResult(platform="douyin", metadata_duration_sec=13.73)
    _write_frames(
        video, res, ffmpeg="ffmpeg", ffprobe="ffprobe", count=6, max_width=640,
        destination=tmp_path / "out", run_id="t1", timeout=30.0,
        start_sec=None, end_sec=None, contact_sheet=False,
        probe_duration=lambda *a: 16.74, frame_extractor=fake_extract,
        ocr=False, ocr_region="subtitle", ocr_languages=None, tesseract_path=None,
        sheet_composer=None,
    )
    assert len(sampled) == 6
    assert max(sampled) <= 13.73


def test_v034_p0_unverified_fallback_does_not_block_verified_video_from_next_provider():
    from social_reader.schemas import ErrorInfo, MediaItem

    def prov(name: str, q: str, n: int) -> list[RawHit]:
        if name == "ddg":
            return [RawHit(url=_u(X_HOST, "/u/status/1101"), title="奶蛙 DDG", source="ddg")]
        return [RawHit(url=_u(X_HOST, "/u/status/1102"), title="奶蛙 Bing", source="bing")]

    def resolve_fn(url: str) -> ResolveResult:
        if url.endswith("/1101"):
            return ResolveResult(
                ok=False, platform="x", id="1101", canonical_url=url,
                error=ErrorInfo(code="auth_required", message="Login required"),
            )
        return ResolveResult(
            ok=True, platform="x", id="1102", canonical_url=url, text_content="奶蛙 实拍视频",
            media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/frog.mp4"))],
        )

    res = search_social(
        "x", "奶蛙", limit=1, media_type="video", resolve=True, provider="auto",
        provider_fn=prov, resolve_fn=resolve_fn, settings=Settings(),
    )
    assert res.ok is True and [h.video_id for h in res.hits] == ["1102"]
    assert res.hits[0].media_verified is True and res.hits[0].media_type == "video"
    assert res.provider_used == "bing" and res.providers_used == ["bing"]
    assert res.discovery_provider == "ddg"
    first, second = res.provider_attempts
    assert first.resolve_errors == {"auth_required": 1} and not first.verified_hits
    assert second.queries_run == second.queries_succeeded == second.resolved_hits == second.verified_hits == 1
    assert res.resolve_summary is not None and res.resolve_summary["limit_returned"] == 1


def test_v034_p1_stale_search_snippet_cannot_override_irrelevant_resolved_content():
    from social_reader.schemas import MediaItem

    def resolve_fn(url: str) -> ResolveResult:
        return ResolveResult(
            ok=True, platform="x", id="1201", canonical_url=url,
            text_content="完全无关的天气预报 明日多云",
            media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/weather.mp4"))],
        )

    res = search_social(
        "x", "奶蛙", limit=1, media_type="video", resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [RawHit(url=_u(X_HOST, "/u/status/1201"), title="奶蛙（旧摘要）", source=p)],
        resolve_fn=resolve_fn, settings=Settings(),
    )
    assert res.hits == [] and res.status == "no_results"
    assert any("did not match the query" in w for w in res.warnings)


def test_v034_p1_search_ms_separated_from_resolve_hits_ms():
    import time

    def slow_resolve(url: str) -> ResolveResult:
        time.sleep(0.12)
        return ResolveResult(ok=True, platform="x", id="1301", canonical_url=url, text_content="奶蛙 video")

    res = search_social(
        "x", "奶蛙", limit=1, resolve=True, provider="bing",
        provider_fn=lambda p, q, n: [RawHit(url=_u(X_HOST, "/u/status/1301"), title="奶蛙", source=p)],
        resolve_fn=slow_resolve, settings=Settings(),
    )
    assert res.ok is True
    assert res.timings_ms["resolve_hits_ms"] >= 100
    assert res.timings_ms["search_ms"] < 60


def test_v034_p1_budget_expiry_stops_next_query_and_preserves_discovered_hits():
    import time

    calls = []

    def slow_provider(prov: str, q: str, n: int) -> list[RawHit]:
        calls.append(q)
        time.sleep(0.10)
        return [RawHit(url=_u(X_HOST, "/u/status/1401"), title="奶蛙", source=prov)]

    res = search_social(
        "x", "奶蛙", limit=2, resolve=True, provider="bing",
        provider_fn=slow_provider,
        resolve_fn=lambda url: ResolveResult(ok=True, platform="x", id="1401", canonical_url=url, text_content="奶蛙"),
        settings=Settings(total_timeout_sec=0.08),
    )
    assert len(calls) == 1
    assert res.ok is True and len(res.hits) == 1
    assert res.hits[0].video_id == "1401"
    assert res.hits[0].resolve_status in {"skipped", "timeout"}


def test_v034_p1_transcript_download_error_not_mislabeled_as_huggingface():
    from social_reader.schemas import TranscriptResult
    from social_reader.transcript import _asr_error

    tr = TranscriptResult(platform="x", timings_ms={"download_ms": 3350})
    err = _asr_error(httpx.ConnectError("connection reset"), tr, Settings())
    assert "Hugging Face" not in err.message
    assert "download" in err.message.lower()
    assert err.stage == "download"


def test_v034_p1_cli_call_preserves_context_and_short_circuits_x_non_av(monkeypatch, capsys):
    from social_reader.schemas import MediaItem

    called: list[str] = []
    monkeypatch.setattr(
        cli, "resolve_link",
        lambda url, **kw: ResolveResult(
            platform="x", id="2103243305685225779", canonical_url=_u(X_HOST, "/NASA/status/2103243305685225779"),
            text_content="Photo post", media_status="confirmed_non_av", media_urls=[MediaItem(type="image", url=_u(EX_HOST, "/a.jpg"))],
        ),
    )
    monkeypatch.setattr(cli, "get_transcript", lambda *a, **kw: (called.append("tr"), None)[1])
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: (called.append("kf"), None)[1])
    assert cli.main(["read", _u(X_HOST, "/NASA/status/2103243305685225779"), "--asr", "--keyframes"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert called == [] and payload["ok"] is True and payload["content_read"] is True

    monkeypatch.setattr(
        cli, "resolve_link",
        lambda url, **kw: ResolveResult(
            platform="x", id="1913741455870304333", canonical_url=_u(X_HOST, "/SC_ESPN/status/1913741455870304333"),
            media_urls=[MediaItem(type="video", url=_u(EX_HOST, "/v.mp4"))],
        ),
    )
    monkeypatch.setattr(cli, "extract_keyframes", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cli.main(["read", _u(X_HOST, "/SC_ESPN/status/1913741455870304333"), "--no-transcript", "--keyframes"]) == 0
    p2 = json.loads(capsys.readouterr().out)
    kf = p2["keyframes"]
    assert kf["platform"] == "x" and kf["id"] == "1913741455870304333"
    assert "RuntimeError" in kf["error"]["message"]


@pytest.mark.parametrize("handle", [None, "randomuser"])
def test_verified_video_with_no_body_uses_index_clue(handle):
    from social_reader.schemas import Author, MediaItem

    post = ResolveResult(platform="x", author=Author(handle=handle) if handle else None,
                         media_urls=[MediaItem(type="video", url="https://example.com/v")])
    assert post.display_title_source == "placeholder" and post.display_title.endswith("x video")
    result = search_social(
        "x", "frogs", resolve=True, provider="bing", media_type="video", settings=Settings(),
        provider_fn=lambda p, q, n: [RawHit("https://x.com/u/status/123", title="frogs", source=p)],
        resolve_fn=lambda url: post,
    )
    hit, = result.hits
    assert hit.media_verified and hit.media_type == "video"
    assert hit.relevance == "medium" and hit.relevance_reason == "index_metadata_fallback"
    assert ResolveResult(platform="x", title="frog").display_title_source == "title"
    assert ResolveResult(platform="x", text_content="frog").display_title_source == "text_content"


@pytest.mark.parametrize("platform", ["douyin", "x"])
@pytest.mark.parametrize("resolve", [False, True])
def test_zero_index_coverage(platform, resolve):
    from social_reader.url_guard import UrlGuardError

    queries = []
    def provider(name, query, limit):
        if name == "ddg":
            raise UrlGuardError("rate_limited", "challenge")
        queries.append(query)
        return [RawHit("https://example.com/unrelated", source=name)]

    result = search_social(platform, "frogs", provider_fn=provider, resolve=resolve, settings=Settings())
    assert result.ok and result.error is None and not result.hits and result.status == "no_upstream_coverage"
    assert any("SOCIAL_READER_SEARCH_API_KEY" in w for w in result.warnings)
    assert f"site:{platform}.com frogs" in queries and len(queries) <= 4


def test_doctor_probes_public_and_configured_search_and_hides_credentials(monkeypatch, capsys):
    from social_reader.search import providers
    from social_reader.url_guard import UrlGuardError

    settings = Settings(search_api_key="secret-key", douyin_api_token="secret-token",
                        douyin_api_base_url="https://example.com", searxng_url="https://example.net",
                        x_search_api_url="https://example.org")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    calls = []
    def fake(method, url, **kwargs):
        assert not kwargs["settings"].allow_fake_ip
        calls.append(url)
        if method == "POST":
            raise UrlGuardError("auth_required", "secret-key", "secret-token")
        return 200, b"{}"
    monkeypatch.setattr(providers, "_read_bounded", fake)
    monkeypatch.setattr(cli, "_binary", lambda *a: None)
    assert cli.main(["doctor"]) == 0 and not calls
    assert "probes" not in json.loads(capsys.readouterr().out)["search"]
    assert cli.main(["doctor", "--test-search"]) == 0 and len(calls) == 6
    output = capsys.readouterr().out
    assert "secret-" not in output and "example." not in output
    probes = json.loads(output)["search"]["probes"]
    assert set(probes) == {"ddg", "bing", "sidecar:x", "sidecar:douyin", "api:tavily", "searxng"}
    assert probes["ddg"]["normalized_hits"] == 0 and probes["bing"]["error_code"] == "upstream_error"
    assert probes["api:tavily"]["error_code"] == "auth_required"
    assert all(p["tested"] and p["configured"] and p["latency_ms"] >= 0 for p in probes.values())
    assert probes["searxng"]["ok"] and not probes["api:tavily"]["ok"]


def test_doctor_probe_private_ip_block():
    probe = cli._probe_search("searxng", Settings(searxng_url="https://127.0.0.1"))
    assert not probe["ok"] and probe["error_code"] == "ssrf_blocked"
