"""联网搜索适配层：数据源配置与 DeepSeek 网页搜索 / 网页抓取调用

与 llm.py 同一套规矩：配置和传输集中在这里，工具层（app/tools/）只管把
结构化结果压成给模型看的文本。

两个端点（文档：https://api-docs.deepseek.com/zh-cn/api/search/）：
- POST {base}/tools/search —— 按 query 返回结果列表（标题 / 短摘要 / 长摘要 / 正文 / 评分）
- POST {base}/tools/fetch  —— 一次一个地址，返回页面标题与 Markdown 正文

密钥走 app/.env 的 DEEPSEEK_API_KEY（与对话用的是同一把 DeepSeek 开放平台 key）。
留空即视为「没接搜索」—— chat_manager.load_tools() 会把搜索与正文读取两个工具
整个跳过，不挂进模型图，而不是等模型调用时才报「未配置」，白烧一轮 token 和好几秒。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict
from pydantic_settings import BaseSettings, SettingsConfigDict

# 始终相对本文件定位 app/.env：与 llm.py / app/config.py 同一个文件，不受启动目录影响
_APP_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

# DeepSeek 开放平台地址（联网工具与对话的 OpenAI 兼容端点同源，都挂在 /v1 下）；
# .env 里的 DEEPSEEK_SEARCH_BASE_URL 留空就用这个
DEFAULT_SEARCH_BASE_URL = "https://api.deepseek.com/v1"

# 上游允许的 count 区间是 1~50（默认 10）；再多也不会更快，只会更贵
MAX_UPSTREAM_RESULTS = 50


class SearchSettings(BaseSettings):
    """联网搜索配置

    字段是平的（DEEPSEEK_API_KEY 这种环境变量名直接对应），所以不需要像 LLMSettings
    那样设 env_nested_delimiter。注意它与对话用的嵌套写法 DEEPSEEK__API_KEY 互不影响：
    搜索密钥单独一刀，改模型配置不会顺手把搜索停掉。
    extra="ignore" 会吞掉拼错的键，排查时先打印本对象的字段值而不是去翻 .env 文本。
    """

    model_config = SettingsConfigDict(
        env_file=str(_APP_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    deepseek_api_key: str = ""
    # 默认留空：.env.example 里会写一行 DEEPSEEK_SEARCH_BASE_URL= 供人覆盖，而 pydantic 会把
    # 空串当真值使，所以空串在 base_url 属性里回退内置地址（同 llm.py 的约定）
    deepseek_search_base_url: str = ""
    # 搜索处于 ReAct 循环中间，太长的超时会把整轮回答拖死；失败让模型改用已有知识
    search_timeout: float = 8.0
    # 读整页比搜索慢（上游要真的去访问目标站点），单独给一个宽一点的超时
    extract_timeout: float = 15.0
    # 模型不指定条数时的默认值，同时也是工具层允许的上限
    search_max_results: int = 5
    # 是否让上游在 content 里回整页正文：默认关掉，长摘要已经够模型读，正文会让后续每轮变贵
    need_content: bool = False

    @property
    def base_url(self) -> str:
        """生效的服务地址（已去尾部斜杠）；走自建代理时在 .env 里覆盖"""
        return (self.deepseek_search_base_url.strip() or DEFAULT_SEARCH_BASE_URL).rstrip("/")


@lru_cache
def get_search_settings() -> SearchSettings:
    """带缓存的配置单例（风格同 get_llm_settings）"""
    return SearchSettings()


class SearchResult(BaseModel):
    """一条命中结果

    content 给模型读（上游 summary，600~800 字），snippet 给前端卡片（100~200 字）；
    上游没给 snippet 时由工具层从 content 截。
    """

    model_config = ConfigDict(frozen=True)

    title: str = ""
    url: str = ""
    content: str = ""
    snippet: str = ""
    score: float = 0.0
    published_date: str = ""


class ExtractedPage(BaseModel):
    """一个页面抽出来的正文"""

    model_config = ConfigDict(frozen=True)

    url: str = ""
    title: str = ""
    raw_content: str = ""
    published_date: str = ""


# 一次最多读几个页：再多正文就撑爆上下文，模型也消化不了。
# 上游 /tools/fetch 一次只收一个地址，多个地址由本模块并发发起。
MAX_EXTRACT_URLS = 5


class SearchError(RuntimeError):
    """联网检索不可用或调用失败（搜索与读网页两个接口共用）

    专门一个异常类而不是复用 RuntimeError：工具层要区分「可预期的失败」（转成文本
    让模型绕过）和「代码 bug」（该炸就炸，别藏进给模型的提示文本里）。
    """


def search_enabled() -> bool:
    """是否配了可用密钥（工具类据此决定是否挂进图）"""
    return bool(get_search_settings().deepseek_api_key.strip())


def _error_detail(resp: httpx.Response) -> str:
    """把上游错误体压成一句话。

    正常形状是 {"error": {"message": ...}}（OpenAI 兼容），少数网关回
    {"detail": ...} 或 {"message": ...}，三种都认。
    """
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:160]
        if isinstance(err, str) and err:
            return err[:160]
        detail = body.get("detail", body.get("message"))
        if isinstance(detail, dict):
            return json.dumps(detail, ensure_ascii=False)[:160]
        if isinstance(detail, str) and detail:
            return detail[:160]
    return (resp.text or "").strip().replace("\n", " ")[:160] or "无响应体"


def _raise_for_status(resp: httpx.Response) -> None:
    """把上游的状态码翻译成可读中文；2xx 直接返回。

    401/402/429 单独列出：它们意味着「重试也不会好」，文案得让模型明白
    这不是检索词的问题，不要换个词反复重试（每一次都在烧额度）。
    """
    if resp.status_code in (401, 403):
        raise SearchError(
            f"搜索密钥无效或被拒绝（HTTP {resp.status_code}），请检查 .env 的 DEEPSEEK_API_KEY"
        )
    if resp.status_code == 402:
        raise SearchError("DeepSeek 账户余额不足（HTTP 402），充值后才能继续联网搜索")
    if resp.status_code == 429:
        raise SearchError("调用过于频繁已被限流（HTTP 429），请稍后再试")
    if resp.status_code >= 400:
        raise SearchError(f"接口返回 HTTP {resp.status_code}：{_error_detail(resp)}")


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError as exc:
        raise SearchError("接口返回的不是合法 JSON") from exc
    return data if isinstance(data, dict) else {}


def _as_result(item: dict[str, Any]) -> SearchResult:
    """上游字段类型不完全可信（评分可能是 None、日期可能是对象），逐项兜底

    长摘要优先；上游没给 summary 时退到正文，再退到短摘要 —— 保证模型至少拿到点东西。
    """
    score = item.get("rerank_score")
    content = str(item.get("summary") or "").strip()
    if not content:
        content = str(item.get("content") or "").strip()
    if not content:
        content = str(item.get("snippet") or "").strip()
    return SearchResult(
        title=str(item.get("title") or "").strip(),
        url=str(item.get("url") or "").strip(),
        content=content,
        snippet=str(item.get("snippet") or "").strip(),
        score=float(score) if isinstance(score, (int, float)) else 0.0,
        published_date=str(item.get("date") or "").strip(),
    )


async def deepseek_search(
    query: str,
    *,
    max_results: int | None = None,
) -> list[SearchResult]:
    """调 DeepSeek POST /tools/search 拿命中列表；任何失败都抛 SearchError（带可读原因）。

    need_content 默认关掉：summary 已经覆盖模型需要的细节，整页正文动辄几十 KB，
    塞进 ReAct 上下文会让后续每轮都变贵（搜索结果会留在消息里反复送上去）。
    不重试：搜索挂在对话链路中间，失败时让模型改用已有知识就够，重试只会拖更久。
    """
    settings = get_search_settings()
    key = settings.deepseek_api_key.strip()
    if not key:
        raise SearchError("未配置搜索密钥（.env 的 DEEPSEEK_API_KEY）")
    if not (query or "").strip():
        raise SearchError("检索词为空")

    limit = max_results or settings.search_max_results
    # 夹到 1~50：模型完全可能传个 100 上来，上游也按条数计费
    payload: dict[str, Any] = {
        "query": query.strip(),
        "count": max(1, min(int(limit), MAX_UPSTREAM_RESULTS)),
        "need_content": settings.need_content,
    }
    url = settings.base_url + "/tools/search"

    try:
        async with httpx.AsyncClient(timeout=settings.search_timeout) as client:
            resp = await client.post(
                url, json=payload, headers={"Authorization": f"Bearer {key}"}
            )
    except httpx.TimeoutException as exc:
        raise SearchError(f"搜索超时（{settings.search_timeout:.0f}s）") from exc
    except httpx.HTTPError as exc:
        raise SearchError(f"无法连接搜索服务：{exc.__class__.__name__}") from exc

    _raise_for_status(resp)
    results = _json_body(resp).get("results")
    if not isinstance(results, list):
        return []
    return [_as_result(item) for item in results if isinstance(item, dict)]


async def _fetch_one(
    client: httpx.AsyncClient, endpoint: str, url: str, headers: dict[str, str]
) -> tuple[ExtractedPage | None, str]:
    """抓一个页面，返回（页面, 失败原因）。

    密钥/限流这类「整批都不成立」的错误直接抛 SearchError 往上走，
    其余（404、超时、正文为空）只说明这一页读不出来，交给调用方汇总。
    """
    try:
        resp = await client.post(
            endpoint,
            json={"url": url},
            headers=headers,
        )
    except httpx.TimeoutException:
        return None, "连接超时"
    except httpx.HTTPError as exc:
        return None, exc.__class__.__name__

    if resp.status_code in (401, 403, 429):
        _raise_for_status(resp)  # 抛 SearchError：不是这一页的问题
    if resp.status_code >= 400:
        return None, f"HTTP {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return None, "返回的不是合法 JSON"
    if not isinstance(data, dict):
        return None, "返回结构异常"

    content = str(data.get("content") or "")
    if not content.strip():
        return None, "正文为空"
    return (
        ExtractedPage(
            url=url,
            title=str(data.get("title") or "").strip(),
            raw_content=content,
        ),
        "",
    )


async def deepseek_fetch(
    urls: Sequence[str],
) -> tuple[list[ExtractedPage], list[str]]:
    """调 DeepSeek POST /tools/fetch 读网页正文，返回（成功的页面, 没能读的地址）。

    交给上游抓而不是本机 httpx 直连，一半是省掉 HTML 解析（导航/脚本/评论区都得剔），
    另一半是安全：地址由模型给出，本机去请求等于把内网（127.0.0.1、169.254.169.254、
    *.local）暴露给它，是典型的 SSRF 面。上游在它自己的集群里抓，我们的服务器不当跳板。
    上游一次只收一个地址，多个地址在这里并发发出，顺序与传入顺序一致。
    """
    settings = get_search_settings()
    key = settings.deepseek_api_key.strip()
    if not key:
        raise SearchError("未配置搜索密钥（.env 的 DEEPSEEK_API_KEY）")

    # 只留 http(s)，并且截到上限：模型完全可能拼出一堆 javascript: 或 file: 地址
    wanted = [
        item.strip()
        for item in urls
        if isinstance(item, str) and item.strip().startswith(("http://", "https://"))
    ][:MAX_EXTRACT_URLS]
    if not wanted:
        raise SearchError("没有可读取的 http(s) 地址")

    headers = {"Authorization": f"Bearer {key}"}
    endpoint = settings.base_url + "/tools/fetch"
    async with httpx.AsyncClient(timeout=settings.extract_timeout) as client:
        # 单页失败不该拖垮整批，所以逐页兜住异常，再按原顺序汇总
        outcomes = await asyncio.gather(
            *(_fetch_one(client, endpoint, url, headers) for url in wanted),
            return_exceptions=True,
        )

    pages: list[ExtractedPage] = []
    failed: list[str] = []
    reasons: list[str] = []
    for url, outcome in zip(wanted, outcomes):
        if isinstance(outcome, SearchError):
            raise outcome
        if isinstance(outcome, BaseException):
            failed.append(url)
            reasons.append(outcome.__class__.__name__)
            continue
        page, reason = outcome
        if page is not None:
            pages.append(page)
        else:
            failed.append(url)
            if reason:
                reasons.append(reason)

    if not pages:
        # 一句原因都没有说明不是「内容读不出来」而是请求根本没发出去，也得说清楚
        detail = f"（{'、'.join(dict.fromkeys(reasons))}）" if reasons else ""
        raise SearchError(f"这些地址都没能读出正文{detail}")
    return pages, failed