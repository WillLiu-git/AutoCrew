"""
api_client.py — 通用 LLM API 客户端
支持所有 OpenAI 兼容 API（OpenAI、DeepSeek、硅基流动、Ollama、OpenRouter 等）
以及 Anthropic 原生 API。根据 API_BASE_URL 自动检测格式。
"""

import json
import os
import time
import requests


class LLMClient:
    """
    通用 LLM API 客户端。
    
    统一接口：无论底层是 OpenAI 格式还是 Anthropic 格式，
    上层调用方式完全一致。
    """

    def __init__(self, base_url: str = None, model: str = None,
                 api_key: str = None, max_tokens: int = None):
        self.base_url = (base_url or os.environ.get("API_BASE_URL", "")).rstrip("/")
        self.model = model or os.environ.get("MODEL_NAME", "gpt-4o")
        self.api_key = api_key or os.environ.get("API_KEY", "")
        self.max_tokens = max_tokens or int(os.environ.get("MAX_TOKENS", "4096"))
        self.max_retries = 3

        # 自动检测 API 格式
        self.api_format = self._detect_format()

        # 构造请求 URL 和 Headers
        if self.api_format == "anthropic":
            self.endpoint = f"{self.base_url}/v1/messages"
            self.headers = {
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            }
        else:
            # OpenAI 兼容格式
            # 如果 base_url 已经以 /v1 结尾，不重复加
            if self.base_url.endswith("/v1"):
                self.endpoint = f"{self.base_url}/chat/completions"
            else:
                self.endpoint = f"{self.base_url}/chat/completions"
            self.headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            }

    def call(self, system: str, messages: list, tools: list = None,
             max_tokens: int = None) -> dict:
        """
        同步调用，返回完整响应。
        
        接口统一：无论底层格式，输入输出一致。
        
        Args:
            system: 系统提示词
            messages: [{"role": "user", "content": "..."}]
            tools: 工具列表（可选，仅部分 API 支持）
            max_tokens: 最大输出 token 数
            
        Returns:
            {"content": "响应文本", "raw": 原始响应}
        """
        max_tokens = max_tokens or self.max_tokens

        if self.api_format == "anthropic":
            return self._call_anthropic(system, messages, tools, max_tokens)
        else:
            return self._call_openai(system, messages, tools, max_tokens)

    def call_stream(self, system: str, messages: list, tools: list = None,
                    max_tokens: int = None):
        """
        流式调用，yield 逐步内容。
        
        Yields:
            {"type": "text_delta", "text": "..."} 
            {"type": "done", "content": "完整文本"}
        """
        max_tokens = max_tokens or self.max_tokens

        if self.api_format == "anthropic":
            yield from self._stream_anthropic(system, messages, tools, max_tokens)
        else:
            yield from self._stream_openai(system, messages, tools, max_tokens)

    def get_info(self) -> dict:
        """返回当前配置信息（用于前端显示）"""
        return {
            "base_url": self.base_url,
            "model": self.model,
            "api_format": self.api_format,
            "has_key": bool(self.api_key),
            "max_tokens": self.max_tokens,
        }

    # ==================== OpenAI 兼容格式 ====================

    def _call_openai(self, system, messages, tools, max_tokens):
        """OpenAI 格式的同步调用，支持 function calling"""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                *messages,
            ],
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        response = self._request_with_retry(payload)

        choices = response.get("choices", [])
        if not choices:
            return {"content": "", "tool_calls": None, "raw": response}

        message = choices[0].get("message", {})
        content = message.get("content", "") or ""

        # 提取 tool_calls（function calling）
        raw_tool_calls = message.get("tool_calls")
        tool_calls = None
        if raw_tool_calls:
            tool_calls = []
            for tc in raw_tool_calls:
                try:
                    args = json.loads(tc["function"]["arguments"])
                except (json.JSONDecodeError, KeyError):
                    args = {}
                tool_calls.append({
                    "id": tc.get("id", ""),
                    "name": tc["function"]["name"],
                    "arguments": args,
                })

        return {"content": content, "tool_calls": tool_calls, "raw": response}

    def _stream_openai(self, system, messages, tools, max_tokens):
        """OpenAI 格式的流式调用"""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "stream": True,
            "messages": [
                {"role": "system", "content": system},
                *messages,
            ],
        }

        full_text = ""

        try:
            resp = requests.post(
                self.endpoint,
                headers=self.headers,
                json=payload,
                stream=True,
                timeout=180,
            )
            resp.raise_for_status()

            for line in resp.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue

                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break

                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                choices = event.get("choices", [])
                if choices:
                    delta = choices[0].get("delta", {})
                    text = delta.get("content", "")
                    if text:
                        full_text += text
                        yield {"type": "text_delta", "text": text}

            yield {"type": "done", "content": full_text}

        except requests.exceptions.RequestException as e:
            yield {"type": "error", "error": str(e)}

    # ==================== Anthropic 原生格式 ====================

    def _call_anthropic(self, system, messages, tools, max_tokens):
        """Anthropic 格式的同步调用"""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools

        response = self._request_with_retry(payload)

        # 提取文本
        text_parts = []
        for block in response.get("content", []):
            if block.get("type") == "text":
                text_parts.append(block["text"])

        return {"content": "\n".join(text_parts), "raw": response}

    def _stream_anthropic(self, system, messages, tools, max_tokens):
        """Anthropic 格式的流式调用"""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools

        full_text = ""

        try:
            resp = requests.post(
                self.endpoint,
                headers=self.headers,
                json=payload,
                stream=True,
                timeout=180,
            )
            resp.raise_for_status()

            for line in resp.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue

                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break

                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                event_type = event.get("type", "")
                if event_type == "content_block_delta":
                    delta = event.get("delta", {})
                    if delta.get("type") == "text_delta":
                        text = delta.get("text", "")
                        full_text += text
                        yield {"type": "text_delta", "text": text}
                elif event_type == "message_stop":
                    break

            yield {"type": "done", "content": full_text}

        except requests.exceptions.RequestException as e:
            yield {"type": "error", "error": str(e)}

    # ==================== 通用工具方法 ====================

    def _detect_format(self) -> str:
        """根据 base_url 自动检测 API 格式"""
        # 用户显式指定
        explicit = os.environ.get("API_FORMAT", "").lower()
        if explicit in ("openai", "anthropic"):
            return explicit

        url = self.base_url.lower()
        if "anthropic.com" in url:
            return "anthropic"

        # 其他所有情况默认 OpenAI 兼容格式
        return "openai"

    def _request_with_retry(self, payload: dict) -> dict:
        """带重试的同步请求，指数退避"""
        last_error = None

        for attempt in range(self.max_retries):
            try:
                resp = requests.post(
                    self.endpoint,
                    headers=self.headers,
                    json=payload,
                    timeout=180,
                )

                if resp.status_code == 200:
                    return resp.json()

                # 可重试的错误码
                if resp.status_code in (429, 500, 502, 503, 529):
                    last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    wait_time = (2 ** attempt) + 1
                    time.sleep(wait_time)
                    continue

                # 不可重试的错误，给出清晰提示
                error_detail = resp.text[:500]
                if resp.status_code == 401:
                    raise RuntimeError(
                        f"API 认证失败 (401)。请检查 .env 中的 API_KEY 是否正确。\n"
                        f"当前 Base URL: {self.base_url}\n"
                        f"详情: {error_detail}"
                    )
                elif resp.status_code == 404:
                    raise RuntimeError(
                        f"API 端点不存在 (404)。请检查 .env 中的 API_BASE_URL 是否正确。\n"
                        f"当前请求: {self.endpoint}\n"
                        f"详情: {error_detail}"
                    )
                else:
                    raise RuntimeError(
                        f"API 调用失败 (HTTP {resp.status_code})。\n"
                        f"详情: {error_detail}"
                    )

            except requests.exceptions.Timeout:
                last_error = "请求超时（180秒）"
                time.sleep(2 ** attempt)
                continue
            except requests.exceptions.ConnectionError as e:
                last_error = f"连接失败: {e}"
                time.sleep(2 ** attempt)
                continue
            except RuntimeError:
                raise  # 不重试业务错误

        raise RuntimeError(
            f"API 调用在 {self.max_retries} 次重试后仍然失败。\n"
            f"最后错误: {last_error}\n"
            f"请检查网络连接和 API 配置。"
        )


# 向后兼容：保留 ClaudeClient 作为别名
ClaudeClient = LLMClient
