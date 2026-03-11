"""
conversation.py — 多 Agent 协作消息总线

Agent 之间、Agent 与 Commander 之间的消息流转机制。
Commander 见所有消息；各 Agent 见到与自己相关的消息及广播消息。
"""

import time
from dataclasses import dataclass, field
from typing import List


@dataclass
class Message:
    sender: str      # agent_id | "commander" | "user" | "system"
    to: str          # agent_id | "all" | "commander"
    content: str
    msg_type: str    # "kickoff" | "assignment" | "result" | "question" | "response" | "debate" | "revision" | "error"
    msg_id: str = ""
    timestamp: float = field(default_factory=time.time)

    def __post_init__(self):
        if not self.msg_id:
            self.msg_id = f"msg_{int(self.timestamp * 1000)}"

    def format_display(self) -> str:
        to_label = f"→ {self.to}" if self.to != "all" else "→ 全体"
        return f"[{self.sender} {to_label}] ({self.msg_type})\n{self.content}"


class ConversationThread:
    """
    多 Agent 协作的共享消息总线。

    消息可见规则：
    - Commander：见所有消息
    - Agent X：见广播给 "all" 的、发给自己的、自己发出的消息
    """

    def __init__(self):
        self.messages: List[Message] = []

    def add(self, message: Message):
        self.messages.append(message)

    def format_for_commander(self, max_recent: int = 60) -> str:
        """格式化给 Commander 看的完整对话历史"""
        relevant = self.messages[-max_recent:]
        if not relevant:
            return "（对话尚未开始）"
        parts = []
        for m in relevant:
            to_label = f"→ {m.to}" if m.to != "all" else "→ 全体"
            parts.append(f"**[{m.sender} {to_label}]** ({m.msg_type})\n\n{m.content}")
        return "\n\n---\n\n".join(parts)

    def format_for_agent(self, agent_id: str, max_recent: int = 30) -> str:
        """
        格式化给某个 Agent 看的对话历史。
        包含：广播给 "all" 的、发给自己的、自己发出的消息。
        """
        visible = [
            m for m in self.messages
            if m.to == "all" or m.to == agent_id or m.sender == agent_id
        ]
        visible = visible[-max_recent:]
        if not visible:
            return "（暂无相关对话记录）"
        parts = []
        for m in visible:
            to_label = f"→ {m.to}" if m.to != "all" else "→ 全体"
            role_label = m.sender
            parts.append(f"**[{role_label} {to_label}]** ({m.msg_type})\n\n{m.content}")
        return "\n\n---\n\n".join(parts)

    def get_all_results(self) -> dict:
        """
        收集所有 agent 的产出（msg_type="result"），
        取每个 agent 最后一次的 result，返回 {agent_id: content}。
        """
        results = {}
        for m in self.messages:
            if m.msg_type == "result" and m.sender not in ("commander", "system", "user"):
                results[m.sender] = m.content
        return results

    def get_pending_direct_messages(self, processed_ids: set[str], agent_ids: set[str]) -> list[Message]:
        """返回尚未处理的 agent 间定向消息。"""
        pending = []
        for m in self.messages:
            if m.msg_id in processed_ids:
                continue
            if m.sender in ("commander", "system", "user"):
                continue
            if m.to in ("all", "commander"):
                continue
            if m.to not in agent_ids:
                continue
            if m.msg_type not in {"question", "debate", "revision", "request"}:
                continue
            pending.append(m)
        return pending

    def count_directed_interactions(self) -> int:
        """
        统计 Agent 间定向互动消息数量（非广播），用于流程完成闸门。
        """
        interaction_types = {"question", "response", "debate", "revision"}
        return len([
            m for m in self.messages
            if m.sender not in ("commander", "system", "user")
            and m.to not in ("all", "commander")
            and m.msg_type in interaction_types
        ])

    def count_agent_turns(self) -> int:
        """统计 Agent（非 commander/system）发出的消息数"""
        return len([m for m in self.messages if m.sender not in ("commander", "system", "user")])

    def get_participants(self) -> list:
        """获取参与过对话的 agent id 列表"""
        seen = set()
        result = []
        for m in self.messages:
            if m.sender not in ("commander", "system", "user") and m.sender not in seen:
                seen.add(m.sender)
                result.append(m.sender)
        return result
