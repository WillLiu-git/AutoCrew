"""
agents.py — 子 Agent 执行引擎
负责执行单个 Agent 的任务：读取权限文件 → 调用 API → 写入工作空间。
"""

import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from skill_executor import SkillExecutor, SkillExecutionError
from skill_router import SkillRouter
from skill_context_loader import SkillContextLoader, SkillContextError


MAX_SEARCH_TURNS = 5  # 单个 agent 最多执行几轮搜索
AGENT_SHELL_TIMEOUT_SEC = 30
AGENT_SHELL_MAX_OUTPUT = 6000
AGENT_SHELL_MAX_COMMAND_LEN = 1200
AGENT_BANNED_COMMAND_PATTERNS = [
    r"\brm\s+-rf\s+/",
    r"\bmkfs\b",
    r"\bformat\b",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bpoweroff\b",
    r"\bdd\s+if=",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
]


class AgentExecutor:
    """执行子 Agent 的任务"""

    def __init__(self, api_client, workspace, registry=None, search_tool=None):
        self.client = api_client
        self.workspace = workspace
        self.registry = registry
        self.search_tool = search_tool
        self.skill_executor = SkillExecutor(registry, workspace=workspace) if registry else None
        self.skill_router = SkillRouter(registry) if registry else None
        self.skill_loader = SkillContextLoader(registry) if registry else None

    def execute(self, agent_spec: dict, on_progress=None) -> dict:
        """
        执行单个 Agent：
        1. 从 workspace 读取该 Agent 有权访问的文件
        2. 构造 API 调用
        3. 将产出写入 workspace
        4. 返回执行结果
        
        Args:
            agent_spec: Agent 规格定义（来自 CrewPlan）
            on_progress: 进度回调 (agent_id, event_type, data)
            
        Returns:
            {"agent_id": str, "status": str, "output": str, "output_path": str}
        """
        agent_id = agent_spec["id"]
        role = agent_spec["role"]

        # 通知开始
        if on_progress:
            on_progress(agent_id, "start", {"role": role})

        try:
            # 1. 读取有权限的文件
            readable = self.workspace.get_readable_files(
                agent_id, agent_spec.get("read_permissions", [])
            )

            # 2. 构造用户消息（包含可读文件的内容）
            user_message = self._build_user_message(agent_spec, readable)

            # 3. 构造工具列表（所有 agent 均可使用 web_search，自主决定是否调用）
            tools = self._map_tools(agent_spec.get("skills", []))

            # 4. 调用 API（system_prompt 已注入 skill 内容）
            if on_progress:
                on_progress(agent_id, "working", {"message": f"{role} 正在工作..."})

            system_prompt = self._enrich_with_skills(agent_spec)

            # 5. Agentic loop：支持多轮搜索
            output, tool_trace = self._run_with_tools(
                agent_id, system_prompt, user_message, tools, on_progress
            )

            # 5. 写入工作空间
            output_path = agent_spec.get("output_path", f"/workspace/agents/{agent_id}/output.md")
            self.workspace.write(output_path, output, author=agent_id)

            # 6. 写入工作日志
            log_path = agent_spec.get("log_path", f"/workspace/agents/{agent_id}/work_log.md")
            log_content = self._build_work_log(agent_spec, readable, output, tool_trace)
            self.workspace.write(log_path, log_content, author=agent_id)

            # 通知完成
            if on_progress:
                on_progress(agent_id, "complete", {
                    "output_path": output_path,
                    "output_preview": output[:500],
                })

            return {
                "agent_id": agent_id,
                "status": "success",
                "output": output,
                "output_path": output_path,
            }

        except Exception as e:
            error_msg = str(e)
            if on_progress:
                on_progress(agent_id, "error_event", {"error": error_msg})

            return {
                "agent_id": agent_id,
                "status": "failed",
                "output": "",
                "error": error_msg,
            }

    def execute_parallel(self, agent_specs: list, on_progress=None) -> list:
        """
        并行执行多个 Agent。
        
        Args:
            agent_specs: Agent 规格列表
            on_progress: 进度回调
            
        Returns:
            执行结果列表
        """
        results = []

        with ThreadPoolExecutor(max_workers=min(len(agent_specs), 4)) as executor:
            future_to_agent = {
                executor.submit(self.execute, spec, on_progress): spec["id"]
                for spec in agent_specs
            }

            for future in as_completed(future_to_agent):
                agent_id = future_to_agent[future]
                try:
                    result = future.result()
                    results.append(result)
                except Exception as e:
                    results.append({
                        "agent_id": agent_id,
                        "status": "failed",
                        "output": "",
                        "error": str(e),
                    })

        return results

    def _build_user_message(self, agent_spec: dict, readable_files: dict) -> str:
        """构造传给子 Agent 的用户消息"""
        parts = []

        # 任务描述
        parts.append(f"## 你的任务\n\n{agent_spec['goal']}")

        # 可读文件内容
        if readable_files:
            parts.append("\n## 参考材料\n")
            for path, content in readable_files.items():
                parts.append(f"### 文件: {path}\n\n{content}\n")

        # 输出要求
        parts.append(
            "\n## 输出要求\n\n"
            "请用 Markdown 格式输出你的工作成果。\n"
            "确保内容专业、有深度、有数据支撑。\n"
            "如果你使用了搜索工具获取数据，请标注数据来源。"
        )

        return "\n".join(parts)

    def _run_with_tools(
        self, agent_id: str, system_prompt: str, user_message: str,
        tools: list, on_progress, tool_runtime: dict | None = None
    ) -> tuple[str, list[dict]]:
        """
        Agentic loop：LLM 调用 → 检测 tool_call → 执行搜索 → 追加结果 → 继续生成。
        最多执行 MAX_SEARCH_TURNS 轮搜索，之后强制返回最终答案。
        """
        messages = [{"role": "user", "content": user_message}]
        tool_trace = []
        tool_runtime = tool_runtime or {}

        for turn in range(MAX_SEARCH_TURNS + 1):
            use_tools = tools if turn < MAX_SEARCH_TURNS else None
            result = self.client.call(
                system=system_prompt,
                messages=messages,
                tools=use_tools,
                max_tokens=4096,
            )

            tool_calls = result.get("tool_calls")
            if not tool_calls:
                return result["content"], tool_trace

            # 把 assistant 的 tool_call 消息追加进对话
            messages.append({
                "role": "assistant",
                "content": result.get("content") or "",
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                        },
                    }
                    for tc in tool_calls
                ],
            })

            # 执行每个 tool_call 并追加结果
            for tc in tool_calls:
                if tc["name"] == "web_search" and self.search_tool:
                    query = tc["arguments"].get("query", "")
                    if on_progress:
                        on_progress(agent_id, "searching", {"query": query})
                    search_result = self.search_tool.search(query)
                    tool_trace.append({
                        "tool": "web_search",
                        "arguments": tc["arguments"],
                        "result_preview": search_result[:500],
                    })
                elif tc["name"] == "run_skill_action" and self.skill_executor:
                    skill_name = tc["arguments"].get("skill_name", "")
                    action_name = tc["arguments"].get("action_name", "")
                    action_args = tc["arguments"].get("args", {}) or {}
                    if on_progress:
                        on_progress(agent_id, "tool_running", {
                            "tool": "run_skill_action",
                            "skill_name": skill_name,
                            "action_name": action_name,
                            "message": f"执行 skill: {skill_name}.{action_name}",
                        })
                    try:
                        execution = self.skill_executor.run(skill_name, action_name, action_args)
                        search_result = json.dumps(execution, ensure_ascii=False, indent=2)
                        tool_trace.append({
                            "tool": "run_skill_action",
                            "skill_name": skill_name,
                            "action_name": action_name,
                            "arguments": action_args,
                            "exit_code": execution.get("exit_code"),
                            "stdout": execution.get("stdout", "")[:500],
                            "stderr": execution.get("stderr", "")[:500],
                        })
                    except SkillExecutionError as e:
                        search_result = f"[run_skill_action 失败]\n{e}"
                        tool_trace.append({
                            "tool": "run_skill_action",
                            "skill_name": skill_name,
                            "action_name": action_name,
                            "arguments": action_args,
                            "error": str(e),
                        })
                elif tc["name"] == "activate_skill" and self.skill_router:
                    skill_name = tc["arguments"].get("skill_name", "")
                    try:
                        activated = self.skill_router.activate(skill_name)
                        resources = self.skill_loader.list_resources(skill_name) if self.skill_loader else []
                        payload = {
                            "skill_name": skill_name,
                            "catalog_entry": activated.get("catalog_entry"),
                            "skill_md": activated.get("content", "")[:8000],
                            "resources": resources[:50],
                        }
                        search_result = json.dumps(payload, ensure_ascii=False, indent=2)
                        tool_trace.append({
                            "tool": "activate_skill",
                            "skill_name": skill_name,
                            "resources": len(resources),
                        })
                    except Exception as e:
                        search_result = f"[activate_skill 失败]\n{e}"
                        tool_trace.append({
                            "tool": "activate_skill",
                            "skill_name": skill_name,
                            "error": str(e),
                        })
                elif tc["name"] == "read_skill_resource" and self.skill_loader:
                    skill_name = tc["arguments"].get("skill_name", "")
                    relative_path = tc["arguments"].get("relative_path", "")
                    max_chars = int(tc["arguments"].get("max_chars", 4000) or 4000)
                    try:
                        resource = self.skill_loader.read_resource(skill_name, relative_path, max_chars=max_chars)
                        search_result = json.dumps(resource, ensure_ascii=False, indent=2)
                        tool_trace.append({
                            "tool": "read_skill_resource",
                            "skill_name": skill_name,
                            "relative_path": relative_path,
                            "truncated": resource.get("truncated", False),
                        })
                    except SkillContextError as e:
                        search_result = f"[read_skill_resource 失败]\n{e}"
                        tool_trace.append({
                            "tool": "read_skill_resource",
                            "skill_name": skill_name,
                            "relative_path": relative_path,
                            "error": str(e),
                        })
                elif tc["name"] == "run_shell_command":
                    command = tc["arguments"].get("command", "")
                    cwd = tc["arguments"].get("cwd", "/workspace")
                    if on_progress:
                        on_progress(agent_id, "tool_running", {
                            "tool": "run_shell_command",
                            "message": f"执行 shell: {command[:120]}",
                        })
                    execution = self._run_agent_shell_command(command, cwd)
                    search_result = json.dumps(execution, ensure_ascii=False, indent=2)
                    tool_trace.append({
                        "tool": "run_shell_command",
                        "command": command,
                        "cwd": cwd,
                        "exit_code": execution.get("exit_code"),
                        "stdout": execution.get("stdout", "")[:500],
                        "stderr": execution.get("stderr", "")[:500],
                    })
                elif tc["name"] == "send_agent_message":
                    send_message = tool_runtime.get("send_message")
                    if not send_message:
                        search_result = "[send_agent_message 不可用]"
                    else:
                        target_agent_id = tc["arguments"].get("target_agent_id", "")
                        message = tc["arguments"].get("message", "")
                        message_type = tc["arguments"].get("message_type", "question")
                        sent = send_message(
                            sender=agent_id,
                            target_agent_id=target_agent_id,
                            message=message,
                            message_type=message_type,
                        )
                        search_result = json.dumps(sent, ensure_ascii=False, indent=2)
                        tool_trace.append({
                            "tool": "send_agent_message",
                            "target_agent_id": target_agent_id,
                            "message_type": message_type,
                            "message_preview": message[:200],
                        })
                elif tc["name"] == "create_skill" and self.registry:
                    skill_name = tc["arguments"].get("name", "").strip()
                    skill_md = tc["arguments"].get("skill_md", "").strip()
                    result = self.registry.register_generated(skill_name, skill_md)
                    if on_progress:
                        on_progress(agent_id, "skill_created", {
                            "skill_name": skill_name,
                            "message": f"新 Skill '{skill_name}' {result['message']}",
                    })
                    search_result = f"[create_skill] {result['message']}"
                    tool_trace.append({
                        "tool": "create_skill",
                        "skill_name": skill_name,
                        "result": result["message"],
                    })
                else:
                    search_result = f"[工具 '{tc['name']}' 不可用]"
                    tool_trace.append({
                        "tool": tc["name"],
                        "arguments": tc.get("arguments", {}),
                        "error": "tool unavailable",
                    })

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": search_result,
                })

        return result.get("content", ""), tool_trace

    def _map_tools(self, assigned_skills: list = None) -> list:
        """
        返回 agent 可用的工具列表。
        web_search 和 create_skill 始终提供给所有 agent。
        run_skill_action 只暴露给已分配且具备 manifest 的 skills。
        """
        tools = []
        if self.search_tool and self.search_tool.available:
            tools.append(self.search_tool.as_tool_definition())
        skill_activation_tools = self._build_skill_context_tools(assigned_skills or [])
        tools.extend(skill_activation_tools)
        skill_tool = self._build_skill_action_tool_definition(assigned_skills or [])
        if skill_tool:
            tools.append(skill_tool)
        tools.append(self._build_shell_tool_definition())
        message_tool = self._build_agent_message_tool_definition()
        if message_tool:
            tools.append(message_tool)
        tools.append(self._create_skill_tool_definition())
        return tools if tools else None

    def _build_shell_tool_definition(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": "run_shell_command",
                "description": (
                    "在受控沙盘中执行 shell 命令。优先用于列目录、读取文件、运行项目内脚本、"
                    "验证产物。禁止破坏性命令。cwd 优先使用 /workspace 或项目内子目录。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "要执行的命令",
                        },
                        "cwd": {
                            "type": "string",
                            "description": "工作目录，默认 /workspace",
                        },
                    },
                    "required": ["command"],
                },
            },
        }

    def _build_agent_message_tool_definition(self) -> dict | None:
        return {
            "type": "function",
            "function": {
                "name": "send_agent_message",
                "description": (
                    "向任意其他 agent 发送定向消息。适用于请对方核对、追问、辩论、请求补充。"
                    "需要明确写出你希望对方回应什么。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target_agent_id": {
                            "type": "string",
                            "description": "目标 agent id",
                        },
                        "message_type": {
                            "type": "string",
                            "enum": ["question", "debate", "revision", "request"],
                            "description": "消息类型",
                        },
                        "message": {
                            "type": "string",
                            "description": "发给目标 agent 的消息正文",
                        },
                    },
                    "required": ["target_agent_id", "message_type", "message"],
                },
            },
        }

    def _build_skill_context_tools(self, assigned_skills: list) -> list[dict]:
        if not self.registry or not assigned_skills:
            return []

        enabled = [item for item in self.registry.get_catalog(enabled_only=True) if item["name"] in assigned_skills]
        if not enabled:
            return []

        skill_names = sorted(item["name"] for item in enabled)
        summary_lines = ["按 progressive loading 使用 skills：先激活 skill，再按需读取 resources。"]
        for item in enabled:
            summary_lines.append(
                f"- {item['name']}: {item.get('description', '')} | tags={','.join(item.get('tags', [])) or '无'}"
            )

        activate_tool = {
            "type": "function",
            "function": {
                "name": "activate_skill",
                "description": "\n".join(summary_lines),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill_name": {
                            "type": "string",
                            "enum": skill_names,
                            "description": "要激活并加载完整 SKILL.md 的 skill 名称",
                        }
                    },
                    "required": ["skill_name"],
                },
            },
        }
        resource_tool = {
            "type": "function",
            "function": {
                "name": "read_skill_resource",
                "description": "读取已分配 skill 的 references/assets/scripts 中的具体资源文件，不要一次性读取整个目录。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill_name": {
                            "type": "string",
                            "enum": skill_names,
                            "description": "skill 名称",
                        },
                        "relative_path": {
                            "type": "string",
                            "description": "相对 skill 根目录的资源路径，例如 references/reference.md",
                        },
                        "max_chars": {
                            "type": "integer",
                            "description": "最多读取多少字符，默认 4000",
                        },
                    },
                    "required": ["skill_name", "relative_path"],
                },
            },
        }
        return [activate_tool, resource_tool]

    def _build_skill_action_tool_definition(self, assigned_skills: list) -> dict | None:
        if not self.skill_executor or not assigned_skills:
            return None

        actions_by_skill = self.skill_executor.list_actions(assigned_skills)
        if not actions_by_skill:
            return None

        lines = [
            "执行已分配 skill 的受控 action。不要自己拼 shell 命令，只能调用这里列出的 action。",
            "可用 skills 与 actions：",
        ]
        for skill_name, actions in actions_by_skill.items():
            lines.append(f"- {skill_name}:")
            for action_name, spec in actions.items():
                req = ", ".join(spec.get("required_args", [])) or "无"
                desc = spec.get("description", "")
                lines.append(f"  - {action_name}: {desc}；必填参数: {req}")

        return {
            "type": "function",
            "function": {
                "name": "run_skill_action",
                "description": "\n".join(lines),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill_name": {
                            "type": "string",
                            "enum": sorted(actions_by_skill.keys()),
                            "description": "要执行的 skill 名称",
                        },
                        "action_name": {
                            "type": "string",
                            "description": "该 skill 下的 action 名称",
                        },
                        "args": {
                            "type": "object",
                            "description": "action 参数。路径参数优先使用 /workspace/... 虚拟路径。",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "required": ["skill_name", "action_name", "args"],
                },
            },
        }

    def _create_skill_tool_definition(self) -> dict:
        """create_skill 工具的 function calling 定义"""
        return {
            "type": "function",
            "function": {
                "name": "create_skill",
                "description": (
                    "将当前任务中提炼的可复用方法论注册为新的 Skill，供未来 agent 直接调用。"
                    "当你发现一套值得沉淀的工作流程或专业框架时主动使用。"
                    "Skill 需包含完整的 YAML frontmatter（name、description 字段）和 Markdown 正文。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Skill 名称，小写字母和连字符，如 financial-modeling",
                        },
                        "skill_md": {
                            "type": "string",
                            "description": (
                                "完整的 SKILL.md 内容，格式：\n"
                                "---\nname: skill-name\ndescription: 触发场景和功能描述\n---\n\n# 正文..."
                            ),
                        },
                    },
                    "required": ["name", "skill_md"],
                },
            },
        }

    def _enrich_with_skills(self, agent_spec: dict) -> str:
        """
        只向 Agent 注入 assigned skills 的摘要目录，而不是完整 SKILL.md。
        完整 skill 内容与 references/assets/scripts 通过工具按需加载。
        """
        base_prompt = agent_spec["system_prompt"]

        if not self.registry:
            return base_prompt

        skill_names = agent_spec.get("skills") or []
        if not skill_names:
            return base_prompt

        all_skills = [s for s in self.registry.get_catalog(enabled_only=True) if s["name"] in skill_names]
        if not all_skills:
            return base_prompt

        task_text = " ".join([
            str(agent_spec.get("role", "")),
            str(agent_spec.get("goal", "")),
            str(agent_spec.get("system_prompt", "")),
        ])
        suggested = self.skill_router.route(task_text, candidate_names=skill_names, limit=3) if self.skill_router else []
        suggestion_lines = []
        for item in suggested:
            suggestion_lines.append(
                f"- {item['name']}: {item.get('description', '')} | tags={','.join(item.get('tags', [])) or '无'}"
            )
        catalog_lines = []
        for s in all_skills:
            catalog_lines.append(
                f"- {s['name']}: {s.get('description', '')} | tags={','.join(s.get('tags', [])) or '无'} | tools={','.join(s.get('tools', [])) or '无'}"
            )

        skills_section = "\n".join(catalog_lines)
        suggestions_section = "\n".join(suggestion_lines) if suggestion_lines else "- 无明显优先技能"
        return (
            f"## Skill Catalog\n\n"
            f"以下是分配给你的 skill 目录摘要。先阅读摘要，真正需要时调用 `activate_skill` 加载完整 `SKILL.md`，"
            f"再按需调用 `read_skill_resource` 读取 references/assets/scripts 中的具体文件。"
            f"只有需要执行确定性步骤时才调用 `run_skill_action`。\n\n"
            f"### 推荐优先尝试\n{suggestions_section}\n\n"
            f"### 可用 skills\n{skills_section}\n\n"
            f"---\n\n"
            f"{base_prompt}"
        )

    def respond_in_thread(
        self,
        agent_spec: dict,
        assignment: dict,
        thread_context: str,
        persist_output: bool = True,
        tool_runtime: dict | None = None,
        on_progress=None,
    ) -> str:
        """
        在对话上下文中执行 Agent 任务。
        Agent 能看到整个对话历史（属于自己的部分），在此基础上产出。

        Args:
            agent_spec:      Agent 规格
            assignment:      Commander 的指令 {"task", "context", "respond_to"(可选)}
            thread_context:  该 Agent 可见的对话历史（已格式化的字符串）
            on_progress:     进度回调

        Returns:
            Agent 的输出文本
        """
        from prompts import AGENT_THREAD_PROMPT

        agent_id = agent_spec["id"]
        role = agent_spec["role"]

        if on_progress:
            on_progress(agent_id, "start", {"role": role})
            on_progress(agent_id, "working", {"message": f"{role} 正在响应 Commander 的任务..."})

        # 读取有权限的文件
        readable = self.workspace.get_readable_files(
            agent_id, agent_spec.get("read_permissions", [])
        )

        # 构造用户消息（包含对话历史上下文）
        parts = [
            f"## 你的角色\n\n{role}",
            f"\n## 对话历史（你参与的部分）\n\n{thread_context}",
            f"\n## Commander 给你的任务\n\n{assignment['task']}",
        ]
        if assignment.get("context"):
            parts.append(f"\n## 背景与约束\n\n{assignment['context']}")
        if assignment.get("respond_to"):
            parts.append(f"\n## 请回应或建构以下内容\n\n{assignment['respond_to']}")
        if assignment.get("key_questions"):
            qs = "\n".join(f"- {q}" for q in assignment["key_questions"])
            parts.append(f"\n## 需要回答的核心问题\n\n{qs}")
        if readable:
            parts.append("\n## 项目文件参考\n")
            for path, content in readable.items():
                # 避免单个文件内容过长
                parts.append(f"### {path}\n\n{content[:3000]}\n")

        user_message = "\n".join(parts)

        # 系统提示 = 协作意识基础 + 该 Agent 的专业提示 + Skills
        base_system = AGENT_THREAD_PROMPT + "\n\n---\n\n" + agent_spec.get("system_prompt", "")
        system_prompt = self._enrich_with_skills({**agent_spec, "system_prompt": base_system})

        tools = self._map_tools(agent_spec.get("skills", []))

        try:
            output, tool_trace = self._run_with_tools(
                agent_id, system_prompt, user_message, tools, on_progress, tool_runtime=tool_runtime
            )
        except Exception as e:
            output = f"[执行失败: {e}]"
            if on_progress:
                on_progress(agent_id, "error_event", {"error": str(e)})
            return output

        # 写入工作空间（协作消息可设为不落盘，避免覆盖正式产出）
        if persist_output:
            output_path = agent_spec.get("output_path", f"/workspace/agents/{agent_id}/output.md")
            self.workspace.write(output_path, output, author=agent_id)
            log_path = agent_spec.get("log_path", f"/workspace/agents/{agent_id}/work_log.md")
            log_content = self._build_work_log(agent_spec, readable, output, tool_trace)
            self.workspace.write(log_path, log_content, author=agent_id)
        else:
            output_path = None

        if on_progress:
            on_progress(agent_id, "complete", {
                "output_path": output_path,
                "output_preview": output[:300],
            })

        return output

    def _run_agent_shell_command(self, command: str, cwd: str = "/workspace") -> dict:
        command = (command or "").strip()
        if not command:
            return {"ok": False, "exit_code": None, "stdout": "", "stderr": "命令不能为空"}
        if len(command) > AGENT_SHELL_MAX_COMMAND_LEN:
            return {"ok": False, "exit_code": None, "stdout": "", "stderr": "命令过长"}

        normalized = command.lower()
        for pattern in AGENT_BANNED_COMMAND_PATTERNS:
            if re.search(pattern, normalized):
                return {"ok": False, "exit_code": None, "stdout": "", "stderr": "命令被安全策略拦截"}

        actual_cwd = self._resolve_shell_cwd(cwd)
        bash_bin = shutil.which("bash")
        ps_bin = shutil.which("pwsh") or shutil.which("powershell")
        shell_candidates = []
        if bash_bin and "windowsapps" not in bash_bin.lower():
            shell_candidates.append(("bash", [bash_bin, "-lc", command]))
        if ps_bin:
            shell_candidates.append(("powershell", [ps_bin, "-NoProfile", "-Command", command]))
        if not shell_candidates:
            return {"ok": False, "exit_code": None, "stdout": "", "stderr": "未找到可用 shell"}

        completed = None
        shell_name = shell_candidates[0][0]
        for name, exec_cmd in shell_candidates:
            shell_name = name
            try:
                completed = subprocess.run(
                    exec_cmd,
                    cwd=str(actual_cwd),
                    capture_output=True,
                    text=True,
                    timeout=AGENT_SHELL_TIMEOUT_SEC,
                    check=False,
                )
                break
            except subprocess.TimeoutExpired:
                return {
                    "ok": False,
                    "shell": shell_name,
                    "cwd": str(actual_cwd),
                    "exit_code": None,
                    "stdout": "",
                    "stderr": f"命令执行超时（>{AGENT_SHELL_TIMEOUT_SEC}s）",
                }
            except OSError:
                completed = None
                continue

        if completed is None:
            return {"ok": False, "exit_code": None, "stdout": "", "stderr": "shell 启动失败"}

        return {
            "ok": completed.returncode == 0,
            "shell": shell_name,
            "cwd": str(actual_cwd),
            "exit_code": completed.returncode,
            "stdout": (completed.stdout or "").strip()[:AGENT_SHELL_MAX_OUTPUT],
            "stderr": (completed.stderr or "").strip()[:AGENT_SHELL_MAX_OUTPUT],
        }

    def _resolve_shell_cwd(self, cwd: str):
        text = str(cwd or "/workspace")
        workspace_root = self.skill_executor.workspace_root if self.skill_executor else os.getcwd()
        if text.startswith("/workspace"):
            relative = text[len("/workspace"):].lstrip("/\\")
            actual = os.path.join(str(workspace_root), relative)
        else:
            actual = os.path.join(str(workspace_root), text.lstrip("/\\"))
        resolved = os.path.abspath(actual)
        workspace_root_abs = os.path.abspath(str(workspace_root))
        if not resolved.startswith(workspace_root_abs):
            return workspace_root_abs
        os.makedirs(resolved, exist_ok=True)
        return resolved

    def _build_work_log(self, agent_spec: dict, readable_files: dict, output: str, tool_trace: list | None = None) -> str:
        """构建 Agent 的工作日志"""
        lines = [
            f"# 工作日志: {agent_spec['role']}",
            f"\n## Agent ID: {agent_spec['id']}",
            f"\n## 目标\n{agent_spec['goal']}",
            f"\n## 分配 Skills\n{', '.join(agent_spec.get('skills', [])) or '无'}",
            f"\n## 读取的文件",
        ]

        for path in readable_files:
            lines.append(f"- {path}")

        if tool_trace:
            lines.append("\n## 工具执行轨迹")
            for item in tool_trace:
                lines.append(f"- {json.dumps(item, ensure_ascii=False)}")

        lines.append(f"\n## 产出摘要\n{output[:300]}...")
        lines.append(f"\n## 产出字数: {len(output)}")

        return "\n".join(lines)
