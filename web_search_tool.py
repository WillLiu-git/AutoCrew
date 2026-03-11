"""
web_search_tool.py — 联网搜索工具

支持 Tavily（国际）和 Bocha 博查（国内）两种 API。
优先使用 Tavily，Tavily 不可用时自动降级到 Bocha。
"""

import os
import json
import requests

TAVILY_URL = "https://api.tavily.com/search"
BOCHA_WEBSEARCH_URL = "https://api.bochaai.com/v1/web-search"
BOCHA_AISEARCH_URL = "https://api.bochaai.com/v1/ai-search"
TIMEOUT = 15


class WebSearchTool:
    """统一联网搜索接口，自动根据已配置的 Key 选择引擎"""

    def __init__(self, tavily_key: str = None, bocha_key: str = None,
                 tavily_search_depth: str = None, bocha_search_mode: str = None):
        self.tavily_key = tavily_key or os.environ.get("TAVILY_API_KEY", "")
        self.bocha_key = bocha_key or os.environ.get("BOCHA_API_KEY", "")
        # Tavily: basic / advanced
        self.tavily_search_depth = (
            tavily_search_depth
            or os.environ.get("TAVILY_SEARCH_DEPTH", "basic")
        )
        # Bocha: websearch / aisearch
        self.bocha_search_mode = (
            bocha_search_mode
            or os.environ.get("BOCHA_SEARCH_MODE", "websearch")
        )

    @property
    def available(self) -> bool:
        return bool(self.tavily_key or self.bocha_key)

    @property
    def provider(self) -> str:
        if self.tavily_key:
            return f"tavily/{self.tavily_search_depth}"
        if self.bocha_key:
            return f"bocha/{self.bocha_search_mode}"
        return "none"

    def search(self, query: str, max_results: int = 5) -> str:
        """执行搜索，返回格式化文本（供 LLM 直接消费）"""
        if self.tavily_key:
            return self._search_tavily(query, max_results)
        if self.bocha_key:
            return self._search_bocha(query, max_results)
        return "[搜索不可用：未配置 TAVILY_API_KEY 或 BOCHA_API_KEY]"

    def as_tool_definition(self) -> dict:
        """返回 OpenAI function calling 格式的工具定义"""
        return {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "搜索互联网获取最新信息。适用于：查找市场规模数据、行业报告、"
                    "竞品信息、政策法规、新闻动态、融资案例等需要实时或最新数据的场景。"
                    "每次只搜索一个明确的问题，不要把多个问题合并成一个搜索词。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词，用具体的自然语言描述要查找的信息",
                        }
                    },
                    "required": ["query"],
                },
            },
        }

    # ── 私有方法 ──────────────────────────────────────────────

    def _search_tavily(self, query: str, max_results: int) -> str:
        try:
            resp = requests.post(
                TAVILY_URL,
                json={
                    "api_key": self.tavily_key,
                    "query": query,
                    "search_depth": self.tavily_search_depth,
                    "max_results": max_results,
                    "include_answer": True,
                },
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            return f"[Tavily 搜索失败: {e}]"

        parts = []
        if data.get("answer"):
            parts.append(f"**搜索摘要：** {data['answer']}\n")
        for i, r in enumerate(data.get("results", []), 1):
            parts.append(
                f"**[{i}] {r.get('title', '无标题')}**\n"
                f"来源：{r.get('url', '')}\n"
                f"{r.get('content', '')[:600]}\n"
            )
        return "\n".join(parts) if parts else "[未找到相关结果]"

    def _search_bocha(self, query: str, max_results: int) -> str:
        if self.bocha_search_mode == "aisearch":
            return self._bocha_aisearch(query, max_results)
        return self._bocha_websearch(query, max_results)

    def _bocha_websearch(self, query: str, max_results: int) -> str:
        try:
            resp = requests.post(
                BOCHA_WEBSEARCH_URL,
                headers={
                    "Authorization": f"Bearer {self.bocha_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "query": query,
                    "freshness": "noLimit",
                    "summary": True,
                    "count": max_results,
                },
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            return f"[Bocha websearch 失败: {e}]"

        parts = []
        for i, r in enumerate(
            data.get("data", {}).get("webPages", {}).get("value", [])[:max_results], 1
        ):
            parts.append(
                f"**[{i}] {r.get('name', '无标题')}**\n"
                f"来源：{r.get('url', '')}\n"
                f"{r.get('snippet', '')[:600]}\n"
            )
        return "\n".join(parts) if parts else "[未找到相关结果]"

    def _bocha_aisearch(self, query: str, max_results: int) -> str:
        try:
            resp = requests.post(
                BOCHA_AISEARCH_URL,
                headers={
                    "Authorization": f"Bearer {self.bocha_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "query": query,
                    "freshness": "noLimit",
                    "count": max_results,
                },
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            return f"[Bocha aisearch 失败: {e}]"

        parts = []
        # aisearch 返回 AI 生成的摘要
        if data.get("data", {}).get("answer"):
            parts.append(f"**AI 摘要：** {data['data']['answer']}\n")
        for i, r in enumerate(
            data.get("data", {}).get("webPages", {}).get("value", [])[:max_results], 1
        ):
            parts.append(
                f"**[{i}] {r.get('name', '无标题')}**\n"
                f"来源：{r.get('url', '')}\n"
                f"{r.get('snippet', '')[:600]}\n"
            )
        return "\n".join(parts) if parts else "[未找到相关结果]"
