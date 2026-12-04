"""read_url 工具：地址过滤、正文截断、引用续号与降级（不发真请求）

重点守三处：
- 地址过滤（只留 http(s)、截到上限）——这是把模型输入交给外部抓取前的必要闸门；
- 上游一次只抓一个地址，所以适配层要并发发多次请求，且单页失败不能拖垮整批；
- 失败同样只返回文本，不抛异常（理由同 web_search）。
"""

import asyncio

import httpx
import pytest

from app.settings.search import (
    MAX_EXTRACT_URLS,
    ExtractedPage,
    SearchError,
    SearchSettings,
    deepseek_fetch,
)
from app.tools import read_url as read_url_module
from app.tools.read_url import (
    PAGE_CHAR_LIMIT,
    ReadUrlTool,
    _clean,
    _title_from_url,
    format_pages,
)
from tests._stubs import FakeClient, FakeResponse, install_fake_httpx

KEYED = SearchSettings(deepseek_api_key="sk-test")


def _one_page_response():
    """只关心请求体的用例也得给条像样响应，否则抽取层会当成全失败而抛错"""
    return FakeResponse(payload={"title": "标题", "content": "# 正文"})


# ---------------------------------------------------------------- 抓取层


def test_missing_key_fails_before_any_request(monkeypatch):
    install_fake_httpx(monkeypatch, SearchSettings())
    with pytest.raises(SearchError, match="未配置搜索密钥"):
        asyncio.run(deepseek_fetch(["https://a"]))
    assert FakeClient.sent == {}


def test_only_http_urls_survive_and_count_is_capped(monkeypatch):
    """模型能拼出 javascript: / file: / 内网地址，这里先过一道，且不许一次来一堆"""
    install_fake_httpx(monkeypatch, KEYED, response=_one_page_response())
    urls = [
        "https://a.example/x",
        "  https://b.example/y  ",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://c.example/z",
        "https://d.example/w",
        "https://e.example/v",
        "https://f.example/u",
    ]
    asyncio.run(deepseek_fetch(urls))

    assert [item["url"] for item in FakeClient.sent_all] == [
        "https://api.deepseek.com/v1/tools/fetch"
    ] * MAX_EXTRACT_URLS
    assert [item["body"]["url"] for item in FakeClient.sent_all] == [
        "https://a.example/x",
        "https://b.example/y",
        "http://c.example/z",
        "https://d.example/w",
        "https://e.example/v",
    ]
    assert FakeClient.sent["headers"]["Authorization"] == "Bearer sk-test"


def test_no_usable_url_is_rejected(monkeypatch):
    install_fake_httpx(monkeypatch, KEYED)
    with pytest.raises(SearchError, match="没有可读取的 http"):
        asyncio.run(deepseek_fetch(["", "   ", "ftp://x"]))
    assert FakeClient.sent == {}


def test_pages_and_failures_are_separated(monkeypatch):
    """两页都成功时逐页收成 ExtractedPage，标题取上游给的 title"""
    install_fake_httpx(monkeypatch, KEYED, response=FakeResponse(payload={"title": "T", "content": "# 标题\n\n正文"}))
    pages, failed = asyncio.run(deepseek_fetch(["https://a", "https://b"]))
    assert [p.url for p in pages] == ["https://a", "https://b"]
    assert [p.title for p in pages] == ["T", "T"]
    assert pages[0].raw_content == "# 标题\n\n正文"
    assert failed == []


def test_empty_content_counts_as_failure(monkeypatch):
    """上游 200 但正文为空（登录页、纯前端渲染）也只算这一页没读到"""
    install_fake_httpx(monkeypatch, KEYED, response=FakeResponse(payload={"title": "T", "content": "   "}))
    with pytest.raises(SearchError, match="都没能读出正文"):
        asyncio.run(deepseek_fetch(["https://a"]))


def test_total_failure_without_detail_raises(monkeypatch):
    """一页都没成功时抛错，且把原因带上（别让工具返回空文本）"""
    install_fake_httpx(monkeypatch, KEYED, response=FakeResponse(status_code=404, text="nope"))
    with pytest.raises(SearchError, match="都没能读出正文（HTTP 404）"):
        asyncio.run(deepseek_fetch(["https://a"]))


def test_auth_failure_is_not_swallowed_as_page_failure(monkeypatch):
    """401 是整批都不成立，必须冒泡成 SearchError，而不是「这一页读不出来」"""
    install_fake_httpx(monkeypatch, KEYED, response=FakeResponse(status_code=401, payload={"error": {"message": "bad key"}}))
    with pytest.raises(SearchError, match="密钥无效"):
        asyncio.run(deepseek_fetch(["https://a", "https://b"]))


def test_fetch_timeout_has_its_own_message(monkeypatch):
    install_fake_httpx(monkeypatch, KEYED, error=httpx.TimeoutException("t"))
    with pytest.raises(SearchError, match="都没能读出正文（连接超时）"):
        asyncio.run(deepseek_fetch(["https://a"]))


# ---------------------------------------------------------------- 工具层


def test_title_falls_back_from_slug_to_domain():
    assert _title_from_url("https://en.wikipedia.org/wiki/Artificial_intelligence") == "Artificial intelligence"
    assert _title_from_url("https://example.com/news/openai-gpt-5.html") == "openai gpt 5"
    assert _title_from_url("https://www.a.cn/") == "a.cn"
    assert _title_from_url("https://a.cn/?q=1") == "a.cn"
    # 路径末段太短（一个字母、纯数字）不像标题，宁可用域名
    assert _title_from_url("https://a.cn/x") == "a.cn"
    assert _title_from_url("https://a.cn/123") == "a.cn"


def test_format_pages_truncates_and_numbers():
    pages = [
        ExtractedPage(url="https://a.example/deep-copy", raw_content="段落" + "字" * 4000),
        ExtractedPage(url="https://b.example", raw_content="短正文", published_date="2026-01-02T00:00:00Z"),
    ]
    text, citations = format_pages(pages, ["https://c"], start=3)

    assert "[3] deep copy" in text
    assert "[4] b.example · 发布于 2026-01-02" in text
    assert "……（正文已截断）" in text
    assert "以下地址没能读到正文：https://c" in text
    body = text.split("https://a.example/deep-copy\n    ")[1].split("\n")[0]
    assert body.startswith("段落") and len(body.replace("……（正文已截断）", "")) == PAGE_CHAR_LIMIT
    assert [c.index for c in citations] == [3, 4]
    assert all(c.kind == "page" for c in citations)
    assert citations[1].title == "b.example"


def test_upstream_title_wins_over_url_slug():
    """上游给了页面标题就用它，别再拿路径 slug 拼一个"""
    text, citations = format_pages(
        [ExtractedPage(url="https://a.example/x-1", title="真正的标题", raw_content="正文")], []
    )
    assert "[1] 真正的标题" in text
    assert citations[0].title == "真正的标题"


def test_clean_collapses_blank_lines_and_flattens_snippet():
    """markdown 导出动辄三五个连续换行，白白占掉截断额度"""
    assert _clean("首段\n\n\n\n\n尾段\n  \n") == "首段\n\n尾段"
    text, citations = format_pages(
        [ExtractedPage(url="https://a.example/post", raw_content="首段\n\n\n\n第二段有\t点长" * 40)], []
    )
    assert "\n\n\n" not in text
    assert "\n" not in citations[0].snippet and "  " not in citations[0].snippet
    assert len(citations[0].snippet) <= 160


def test_tool_degrades_instead_of_raising(monkeypatch):
    async def boom(urls, **kwargs):
        raise SearchError("读取网页超时（15s）")

    monkeypatch.setattr(read_url_module, "deepseek_fetch", boom)
    text, artifact = asyncio.run(ReadUrlTool()._arun(["https://a"]))
    assert "读取网页失败：读取网页超时" in text and "web_search" in text
    assert artifact == {"citations": [], "tools": "read_url"}

    async def empty(urls, **kwargs):
        return [], ["https://a"]

    monkeypatch.setattr(read_url_module, "deepseek_fetch", empty)
    text, artifact = asyncio.run(ReadUrlTool()._arun(["https://a"]))
    assert "都没有正文" in text and artifact["citations"] == []


def test_tool_reads_pages_and_shares_numbering_namespace(monkeypatch):
    """编号从本轮已用掉的最大值后续上，与 web_search 同一套号"""

    async def hit(urls, **kwargs):
        return [ExtractedPage(url=url, raw_content="正文 " * 10) for url in urls], []

    monkeypatch.setattr(read_url_module, "deepseek_fetch", hit)
    tool = ReadUrlTool()

    text, artifact = asyncio.run(tool._arun(["https://x.example/page-one"]))
    assert "[1] page one" in text and artifact["citations"][0]["url"] == "https://x.example/page-one"

    from langchain_core.messages import ToolMessage

    echoed = ToolMessage(content=text, tool_call_id="c1", name="read_url", artifact=artifact)
    # 前面已有 web_search 用过 1~2 号：本轮该从 3 开始
    prior = {"citations": [{"index": 2, "url": "https://old"}]}
    older = ToolMessage(content="", tool_call_id="c0", name="web_search", artifact=prior)
    second, next_artifact = asyncio.run(
        tool._arun(["https://y.example/alpha"], state={"messages": [older, echoed]})
    )
    assert "[3] alpha" in second
    assert next_artifact["citations"][0]["index"] == 3


def test_registered_and_injected_state_hidden_from_model():
    from app.graph import list_tool_specs

    assert "read_url" in [s.name for s in list_tool_specs()]
    tool = ReadUrlTool()
    # 上游抓取端点没有「只取相关片段」的能力，query 不该出现在模型可见入参里
    assert set(tool.args) == {"urls"}, "InjectedState 字段漏进了模型可见入参"
    assert tool.response_format == "content_and_artifact"
    assert "read_url" in {s.name for s in list_tool_specs(["search"])}


def test_sync_call_fails_loudly():
    with pytest.raises(NotImplementedError):
        ReadUrlTool()._run(["https://a"])