"""大模型调用层（《05》§4.1 T-122）。H13：对外只暴露 chat()，不许绕过它发请求。"""

from src.llm.client import ChatResult, chat

__all__ = ["ChatResult", "chat"]
