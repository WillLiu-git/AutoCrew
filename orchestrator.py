"""
orchestrator.py — 主 Agent 编排器
系统的大脑：分析任务、规划团队、编排执行、整合产出、学习提炼。
"""

import json
import re
import concurrent.futures
import os

from prompts import (
    ORCHESTRATOR_PLAN_PROMPT,
    SYNTHESIS_PROMPT,
    REVISION_PROMPT,
    FINALIZE_PROMPT,
    VISUAL_ENRICHMENT_PROMPT,
    PLAN_ADJUSTMENT_PROMPT,
    EXECUTION_FEEDBACK_PROMPT,
    SUPERVISOR_REVIEW_PROMPT,
    RESEARCH_QUERY_PROMPT,
    COMMANDER_KICKOFF_PROMPT,
    COMMANDER_DECIDE_PROMPT,
)
from agents import AgentExecutor
from conversation import ConversationThread, Message

COMMANDER_AGENT_ID = "commander"
MAX_DYNAMIC_TURNS = 15  # Commander 最多决策轮次（安全上限）
COMMANDER_DECISION_MAX_TOKENS = 8192
QUALITY_PASS_SCORE = 7
MIN_COMMANDER_TURNS = 3


class LLMJSONParseError(ValueError):
    """LLM 返回的 JSON 无法解析时，保留来源和原始片段便于上层透传。"""

    def __init__(self, message: str, raw_response: str, source: str = "unknown"):
        super().__init__(message)
        self.raw_response = raw_response
        self.source = source


class Orchestrator:
    """主 Agent：分析任务、规划团队、编排执行、整合产出、学习提炼"""

    def __init__(self, api_client, workspace, registry=None, synthesizer=None, search_tool=None):
        self.client = api_client
        self.workspace = workspace
        self.registry = registry
        self.synthesizer = synthesizer
        self.search_tool = search_tool  # 主 Agent 自己也可以联网
        self.agent_executor = AgentExecutor(
            api_client, workspace, registry=registry, search_tool=search_tool
        )
        self.crew_plan = None
        self.results = {}                   # agent_id -> AgentResult
        self.draft = None                   # {"sections": [...]}
        self._conversation_thread = None    # 动态执行的对话总线
        # 兼容旧有断点续跑逻辑
        self._completed_steps = set()
        self._supervised_agents = set()
        self._communication_round_done = False
        self._directed_collab_rounds = 0
        self._processed_direct_message_ids = set()

    def analyze_and_plan(self, user_input: str) -> dict:
        """
        阶段 1+2：分析用户输入，生成 CrewPlan。

        Returns:
            CrewPlan dict，包含 task_analysis, agents, workflow 等
            如果主 Agent 有追问，task_analysis.questions_for_user 非空
        """
        # 将用户输入写入工作空间
        self.workspace.write(
            "/workspace/briefing/project_brief.md",
            user_input,
            author="user"
        )

        # 拼入已上传的参考材料
        user_message = user_input
        materials = self._read_materials()
        if materials:
            user_message += f"\n\n## 用户上传的参考材料\n\n{materials}"

        # 规划前：主 Agent 联网调研行业背景
        research_context = self._research_for_planning(user_input)
        if research_context:
            user_message += f"\n\n## 行业背景调研（规划前自动搜索）\n\n{research_context}"

        # 调用主 Agent
        plan_system_prompt = ORCHESTRATOR_PLAN_PROMPT + self._build_skills_context()
        response = self.client.call(
            system=plan_system_prompt,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=8192,
        )

        # 解析 CrewPlan，并自动注入 Commander Agent
        self.crew_plan = self._parse_json_strict(response["content"])
        self._normalize_agent_skills()
        self._inject_commander()

        return self.crew_plan

    def supplement_and_replan(self, original_input: str, supplements: dict) -> dict:
        """
        用户回答追问后，重新规划。

        Args:
            original_input: 原始项目描述
            supplements: 用户的补充信息 {"q1": "answer1", ...}
        """
        # 更新工作空间
        supplement_text = "\n".join(
            f"Q: {q}\nA: {a}" for q, a in supplements.items()
        )
        full_brief = f"{original_input}\n\n## 补充信息\n\n{supplement_text}"
        self.workspace.write(
            "/workspace/briefing/project_brief.md",
            full_brief,
            author="user"
        )

        # 拼入已上传的参考材料
        user_message = full_brief
        materials = self._read_materials()
        if materials:
            user_message += f"\n\n## 用户上传的参考材料\n\n{materials}"

        # 重新调用主 Agent
        plan_system_prompt = ORCHESTRATOR_PLAN_PROMPT + self._build_skills_context()
        response = self.client.call(
            system=plan_system_prompt,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=8192,
        )

        self.crew_plan = self._parse_json_strict(response["content"])
        self._normalize_agent_skills()
        self._inject_commander()
        return self.crew_plan

    def update_plan(self, modifications: dict) -> dict:
        """
        用户修改团队规划后，主 Agent 重新调整。
        
        Args:
            modifications: {"action": "add|remove|modify", "details": ...}
        """
        prompt = PLAN_ADJUSTMENT_PROMPT.replace(
            "{current_plan}", json.dumps(self.crew_plan, ensure_ascii=False, indent=2)
        ).replace(
            "{modifications}", json.dumps(modifications, ensure_ascii=False, indent=2)
        )

        response = self.client.call(
            system=prompt,
            messages=[{"role": "user", "content": "请根据修改调整规划。"}],
            max_tokens=4096,
        )

        self.crew_plan = self._parse_json(response["content"])
        self._normalize_agent_skills()
        return self.crew_plan

    def execute(self, on_progress=None):
        """
        阶段 3：动态对话驱动执行。

        Commander Agent 全程在场，实时观察团队进展并动态决策：
        - 谁来做什么（assign）
        - 哪些 Agent 需要展开讨论（discuss）
        - 哪个产出需要修改（request_revision）
        - 什么时候真正完成（complete）

        Args:
            on_progress: 回调函数 (agent_id, event_type, data)
        """
        if not self.crew_plan:
            raise RuntimeError("No crew plan. Call analyze_and_plan first.")

        thread = ConversationThread()
        self._conversation_thread = thread
        self._communication_round_done = False
        self._directed_collab_rounds = 0
        self._processed_direct_message_ids = set()

        # 排除 Commander 自身，构建专家 Agent 映射
        agents_map = {
            a["id"]: a for a in self.crew_plan["agents"]
            if a["id"] != COMMANDER_AGENT_ID
        }

        task_context = self._build_task_context()
        team_roster = self._build_team_roster(agents_map)

        # ── 主循环：Commander 动态决策 ──────────────────────────────
        for turn in range(MAX_DYNAMIC_TURNS):
            is_first_turn = (turn == 0)

            if on_progress:
                on_progress(COMMANDER_AGENT_ID, "thinking", {
                    "message": f"Commander 正在{'启动任务' if is_first_turn else '评估进展，决定下一步'}…",
                    "turn": turn + 1,
                })

            decision = self._commander_decide_or_kickoff(
                thread, task_context, team_roster, turn, on_progress
            )

            action = decision.get("action", "complete")
            assessment = decision.get("assessment", "")
            progress = decision.get("progress", 0.0 if is_first_turn else 0.5)

            if on_progress:
                on_progress(COMMANDER_AGENT_ID, "decided", {
                    "action": action,
                    "assessment": assessment,
                    "progress": progress,
                    "reason": decision.get("reason", ""),
                    "turn": turn + 1,
                })

            # ── 决策分支 ──────────────────────────────────────────
            if action == "complete":
                if turn + 1 < MIN_COMMANDER_TURNS:
                    if on_progress:
                        on_progress(COMMANDER_AGENT_ID, "quality_gate_block", {
                            "message": (
                                f"执行轮次不足：当前第 {turn + 1} 轮，至少需要 "
                                f"{MIN_COMMANDER_TURNS} 轮才能完成。"
                            )
                        })
                    continue

                gate = self._completion_quality_gate(thread, agents_map, on_progress)
                if not gate["ok"]:
                    auto_fixes = gate.get("auto_assignments", [])
                    if on_progress:
                        on_progress(COMMANDER_AGENT_ID, "quality_gate_block", {
                            "message": gate["reason"],
                            "missing_agents": gate.get("missing_agents", []),
                            "weak_agents": [w["agent_id"] for w in gate.get("weak_agents", [])],
                        })
                    if auto_fixes:
                        self._execute_assignments(auto_fixes, agents_map, thread, on_progress)
                    continue

                if on_progress:
                    on_progress(COMMANDER_AGENT_ID, "complete", {
                        "message": decision.get("completion_summary", "任务已完成"),
                        "quality_notes": decision.get("quality_notes", []),
                    })
                break

            elif action == "assign":
                assignments = decision.get("assignments", [])
                self._execute_assignments(assignments, agents_map, thread, on_progress)
                self._drain_agent_mailboxes(agents_map, thread, on_progress)
                assigned_ids = [a.get("agent_id") for a in assignments if a.get("agent_id") in agents_map]
                self._run_cross_agent_sync(assigned_ids, agents_map, thread, on_progress)
                self._run_directed_collaboration_round(assigned_ids, agents_map, thread, on_progress)
                self._drain_agent_mailboxes(agents_map, thread, on_progress)

            elif action == "discuss":
                topic = decision.get("discussion_topic", "")
                participant_ids = decision.get("participant_ids", [])
                discussion_prompt = decision.get("discussion_prompt", topic)

                if on_progress:
                    on_progress(COMMANDER_AGENT_ID, "discussion_start", {
                        "topic": topic,
                        "participants": participant_ids,
                        "message": f"发起讨论：{topic}",
                    })

                # 以相同指令并行发给所有参与者
                discussion_assignment = {
                    "task": discussion_prompt,
                    "context": f"讨论话题：{topic}",
                }
                self._execute_assignments(
                    [{"agent_id": pid, **discussion_assignment} for pid in participant_ids],
                    agents_map, thread, on_progress
                )
                self._drain_agent_mailboxes(agents_map, thread, on_progress)
                self._run_cross_agent_sync(participant_ids, agents_map, thread, on_progress)
                self._run_directed_collaboration_round(participant_ids, agents_map, thread, on_progress)
                self._drain_agent_mailboxes(agents_map, thread, on_progress)

            elif action == "request_revision":
                target_id = decision.get("revision_target", "")
                if target_id and target_id in agents_map:
                    # 让被修改 Agent 看到参考 Agent 的内容
                    ref_ids = decision.get("reference_agents", [])
                    ref_context = self._build_reference_context(ref_ids, thread)
                    revision_assignment = {
                        "agent_id": target_id,
                        "task": decision.get("revision_instructions", "请修改你的产出"),
                        "context": (
                            f"修改原因：{decision.get('revision_reason', '')}\n\n"
                            + (f"参考以下团队成员的意见：\n{ref_context}" if ref_context else "")
                        ),
                    }
                    self._execute_assignments(
                        [revision_assignment], agents_map, thread, on_progress
                    )
                    self._run_directed_collaboration_round([target_id], agents_map, thread, on_progress)
                    self._drain_agent_mailboxes(agents_map, thread, on_progress)

        # ── 执行后：从对话总线收集最终产出 ───────────────────────────
        for agent_id, content in thread.get_all_results().items():
            self.results[agent_id] = {
                "agent_id": agent_id,
                "status": "success",
                "output": content,
                "output_path": f"/workspace/agents/{agent_id}/output.md",
            }

        # ── 执行后：学习与 Skill 提炼 ─────────────────────────────
        self._learn_from_results(on_progress)

        if on_progress:
            on_progress("system", "all_complete", {})

    def generate_draft(self) -> dict:
        """
        阶段 4：整合所有 Agent 产出，生成分章节的草稿。

        优先使用对话总线中的最新产出（包含讨论和修改迭代的结果）。

        Returns:
            {"sections": [{"id": str, "title": str, "content": str, "source_agents": [str]}]}
        """
        # 优先从对话总线取最终产出（含修改迭代），兜底用 self.results
        thread_results = {}
        if self._conversation_thread:
            thread_results = self._conversation_thread.get_all_results()

        all_outputs = []
        seen_agents = set()

        # 先取对话总线的最新产出
        for agent_id, content in thread_results.items():
            agent_spec = self._find_agent_spec(agent_id)
            all_outputs.append({
                "agent_id": agent_id,
                "role": agent_spec["role"] if agent_spec else agent_id,
                "output": content,
            })
            seen_agents.add(agent_id)

        # 补充 self.results 中对话总线没有的（兼容旧流程）
        for agent_id, result in self.results.items():
            if agent_id not in seen_agents and result["status"] == "success":
                agent_spec = self._find_agent_spec(agent_id)
                all_outputs.append({
                    "agent_id": agent_id,
                    "role": agent_spec["role"] if agent_spec else agent_id,
                    "output": result["output"],
                })

        # 构造整合材料
        materials = "\n\n".join(
            f"=== {o['role']} ({o['agent_id']}) 的产出 ===\n\n{o['output']}"
            for o in all_outputs
        )

        synthesis_strategy = self.crew_plan.get(
            "synthesis_strategy", "按逻辑顺序整合所有材料"
        )
        project_brief = self.workspace.read("/workspace/briefing/project_brief.md") or ""
        briefing_materials = self._read_materials()

        # 收集执行期间的用户反馈（如有）
        feedback_parts = []
        for f in self.workspace.list_files("/workspace/briefing"):
            if "user_feedback" in f["path"]:
                content = self.workspace.read(f["path"])
                if content and content.strip():
                    feedback_parts.append(content.strip())

        user_message = (
            f"## 用户原始项目描述\n{project_brief}\n\n"
            + (f"## 用户上传的原始材料（含图片引用）\n\n{briefing_materials}\n\n" if briefing_materials else "")
            + (
            f"## 整合策略\n{synthesis_strategy}\n\n"
            f"## 各专家的产出材料\n\n{materials}"
            )
        )
        if feedback_parts:
            user_message += (
                "\n\n## 用户在执行期间的反馈（整合时请重点关注）\n\n"
                + "\n\n".join(feedback_parts)
            )

        # 调用整合 Agent
        response = self.client.call(
            system=SYNTHESIS_PROMPT,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=12288,
        )

        self.draft = self._parse_json(response["content"])
        self._enrich_draft_with_visuals()

        # 写入工作空间
        if self.draft and "sections" in self.draft:
            draft_md = self._sections_to_markdown(self.draft["sections"])
            self.workspace.write("/workspace/drafts/draft_v1.md", draft_md, author="synthesizer")

        return self.draft

    def revise_section(self, section_id: str, feedback: str,
                       materials: str = None) -> dict:
        """
        阶段 4-5：根据用户反馈修改特定章节。
        
        Returns:
            修改后的 section dict
        """
        if not self.draft:
            raise RuntimeError("No draft. Call generate_draft first.")

        # 找到目标章节
        target_section = None
        for s in self.draft["sections"]:
            if s["id"] == section_id:
                target_section = s
                break

        if not target_section:
            raise ValueError(f"Section '{section_id}' not found in draft")

        # 构造修改请求
        user_message = f"## 当前章节：{target_section['title']}\n\n{target_section['content']}"
        user_message += f"\n\n## 用户反馈\n\n{feedback}"

        if materials:
            user_message += f"\n\n## 用户补充的材料\n\n{materials}"

        # 提供其他章节作为上下文（保持一致性）
        other_sections = "\n\n".join(
            f"### {s['title']}\n{s['content'][:500]}..."
            for s in self.draft["sections"]
            if s["id"] != section_id
        )
        user_message += f"\n\n## 其他章节（参考，保持一致性）\n\n{other_sections}"

        response = self.client.call(
            system=REVISION_PROMPT,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=4096,
        )

        # 更新草稿
        target_section["content"] = response["content"]

        # 更新工作空间
        draft_md = self._sections_to_markdown(self.draft["sections"])
        self.workspace.write("/workspace/drafts/draft_v1.md", draft_md, author="reviser")

        return target_section

    def finalize(self) -> str:
        """
        阶段 5：全文一致性检查 + 输出终稿。
        
        Returns:
            完整的 Markdown 文档
        """
        if not self.draft:
            raise RuntimeError("No draft. Call generate_draft first.")

        full_draft = self._sections_to_markdown(self.draft["sections"])
        briefing_materials = self._read_materials()
        project_brief = self.workspace.read("/workspace/briefing/project_brief.md") or ""

        user_message = full_draft
        if project_brief:
            user_message += f"\n\n---\n\n## 用户原始项目描述\n\n{project_brief}"
        if briefing_materials:
            user_message += f"\n\n---\n\n## 用户上传材料与图片引用\n\n{briefing_materials}"

        response = self.client.call(
            system=FINALIZE_PROMPT,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=12288,
        )

        final = response["content"]

        # 写入工作空间
        self.workspace.write("/workspace/final/business_plan.md", final, author="finalizer")

        return final

    # ==================== Commander 动态执行方法 ====================

    def _inject_commander(self):
        """
        将 Commander Agent 注入到 crew_plan 中（排在第一位）。
        Commander 始终存在，不由 LLM 规划，由系统自动注入。
        """
        if not self.crew_plan:
            return
        agents = self.crew_plan.get("agents", [])
        if any(a["id"] == COMMANDER_AGENT_ID for a in agents):
            return  # 已存在，跳过

        task_analysis = self.crew_plan.get("task_analysis", {})
        quality_criteria = task_analysis.get("quality_criteria", [])

        commander_spec = {
            "id": COMMANDER_AGENT_ID,
            "role": "总指挥 Commander",
            "goal": f"统领团队动态完成任务：{task_analysis.get('summary', '')}",
            "system_prompt": "",   # Commander 使用专属 prompt，不走普通 agent 路径
            "skills": [],
            "tools": [],
            "output_path": f"/workspace/agents/{COMMANDER_AGENT_ID}/decisions.md",
            "log_path": f"/workspace/agents/{COMMANDER_AGENT_ID}/work_log.md",
            "read_permissions": ["/workspace/**/*"],
            "depends_on": [],
            "_is_commander": True,
            "_quality_criteria": quality_criteria,
        }
        self.crew_plan["agents"] = [commander_spec] + agents

    def _build_task_context(self) -> dict:
        """从 crew_plan 和工作空间构建任务上下文"""
        brief = self.workspace.read("/workspace/briefing/project_brief.md") or ""
        task_analysis = self.crew_plan.get("task_analysis", {}) if self.crew_plan else {}
        quality_criteria = task_analysis.get("quality_criteria", [])
        return {
            "brief": brief,
            "summary": task_analysis.get("summary", ""),
            "quality_criteria": "\n".join(f"- {c}" for c in quality_criteria),
        }

    def _build_team_roster(self, agents_map: dict) -> str:
        """构建专家团队成员列表（排除 Commander 自身）"""
        lines = []
        for agent_id, spec in agents_map.items():
            if spec.get("_is_commander"):
                continue
            lines.append(f"- **{spec['role']}** (id: `{agent_id}`)\n  目标：{spec['goal']}")
        return "\n".join(lines)

    def _commander_decide_or_kickoff(
        self, thread: ConversationThread, task_context: dict,
        team_roster: str, turn: int, on_progress
    ) -> dict:
        """
        Commander 作出决策。
        第 0 轮用 KICKOFF prompt（首次启动），之后用 DECIDE prompt（动态评估）。
        """
        is_first = (turn == 0)
        system_prompt = COMMANDER_KICKOFF_PROMPT if is_first else COMMANDER_DECIDE_PROMPT

        if is_first:
            user_message = (
                f"## 项目简报\n\n{task_context['brief']}\n\n"
                f"## 任务摘要\n\n{task_context['summary']}\n\n"
                f"## 质量标准\n\n{task_context['quality_criteria']}\n\n"
                f"## 团队成员\n\n{team_roster}"
            )
        else:
            conversation_history = thread.format_for_commander()
            user_message = (
                f"## 对话历史\n\n{conversation_history}\n\n"
                f"## 当前轮次\n第 {turn + 1} 轮（最多 {MAX_DYNAMIC_TURNS} 轮）\n\n"
                f"## 原始任务目标\n\n{task_context['brief']}\n\n"
                f"## 质量标准\n\n{task_context['quality_criteria']}\n\n"
                f"## 可用团队成员\n\n{team_roster}"
            )

        response = self.client.call(
            system=system_prompt,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=COMMANDER_DECISION_MAX_TOKENS,
        )

        try:
            decision = self._parse_json_strict(
                response["content"],
                source=f"commander_turn_{turn + 1}",
            )
        except LLMJSONParseError as e:
            if on_progress:
                on_progress(COMMANDER_AGENT_ID, "error_event", {
                    "error": str(e),
                    "source": e.source,
                    "raw_response": e.raw_response,
                })
            raise

        # 将 Commander 的决策写入对话线程（广播给所有人）
        assessment = decision.get("assessment", "")
        reason = decision.get("reason", "")
        action = decision.get("action", "")
        summary = f"**评估：** {assessment}\n\n**决策：** {action}\n\n**理由：** {reason}"
        thread.add(Message(
            sender=COMMANDER_AGENT_ID,
            to="all",
            content=summary,
            msg_type="kickoff" if is_first else "assignment",
        ))

        # 写入工作空间供溯源
        self.workspace.write(
            f"/workspace/agents/{COMMANDER_AGENT_ID}/decisions.md",
            f"# Commander 决策记录\n\n## 第 {turn + 1} 轮\n\n{summary}",
            author=COMMANDER_AGENT_ID,
        )

        return decision

    def _execute_assignments(
        self, assignments: list, agents_map: dict,
        thread: ConversationThread, on_progress
    ):
        """
        执行 Commander 的分配指令。
        单个 Agent 时串行，多个时并行。
        每个 Agent 产出后写入对话总线。
        """
        valid = [a for a in assignments if a.get("agent_id") in agents_map]
        if not valid:
            return

        def run_one(assignment):
            agent_id = assignment["agent_id"]
            agent_spec = agents_map[agent_id]
            thread_context = thread.format_for_agent(agent_id)
            persist_output = not bool(assignment.get("ephemeral"))
            tool_runtime = {
                "send_message": lambda sender, target_agent_id, message, message_type:
                    self._enqueue_agent_message(thread, agents_map, sender, target_agent_id, message, message_type)
            }
            output = self.agent_executor.respond_in_thread(
                agent_spec,
                assignment,
                thread_context,
                persist_output=persist_output,
                tool_runtime=tool_runtime,
                on_progress=on_progress,
            )
            msg_type = assignment.get("msg_type", "result")
            to = assignment.get("to", "all")
            return Message(
                sender=agent_id,
                to=to,
                content=output,
                msg_type=msg_type,
            )

        if len(valid) == 1:
            msg = run_one(valid[0])
            thread.add(msg)
        else:
            msgs = []
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(len(valid), 4)
            ) as executor:
                futures = {executor.submit(run_one, a): a["agent_id"] for a in valid}
                for future in concurrent.futures.as_completed(futures):
                    try:
                        msgs.append(future.result())
                    except Exception as e:
                        agent_id = futures[future]
                        msgs.append(Message(
                            sender=agent_id, to="commander",
                            content=f"[执行异常: {e}]", msg_type="error",
                        ))
            for msg in msgs:
                thread.add(msg)

    def _enqueue_agent_message(
        self,
        thread: ConversationThread,
        agents_map: dict,
        sender: str,
        target_agent_id: str,
        message: str,
        message_type: str,
    ) -> dict:
        if target_agent_id not in agents_map:
            return {"status": "error", "message": f"target_agent_id '{target_agent_id}' 不存在"}
        msg = Message(
            sender=sender,
            to=target_agent_id,
            content=message,
            msg_type=message_type,
        )
        thread.add(msg)
        return {
            "status": "queued",
            "message_id": msg.msg_id,
            "target_agent_id": target_agent_id,
            "message_type": message_type,
        }

    def _drain_agent_mailboxes(self, agents_map: dict, thread: ConversationThread, on_progress=None):
        """
        自动处理 agent 之间尚未投递的定向消息，让目标 agent 主动回信。
        """
        rounds = 0
        while rounds < 3:
            pending = thread.get_pending_direct_messages(
                self._processed_direct_message_ids,
                set(agents_map.keys()),
            )
            if not pending:
                return

            assignments = []
            for msg in pending:
                self._processed_direct_message_ids.add(msg.msg_id)
                sender_role = agents_map.get(msg.sender, {}).get("role", msg.sender)
                assignments.append({
                    "agent_id": msg.to,
                    "task": (
                        f"请直接回应 {sender_role}（{msg.sender}）发来的 {msg.msg_type} 消息。"
                        "你的回复应具体、可执行，并说明你是否接受、修正或反驳对方观点。"
                    ),
                    "context": f"来自 {msg.sender} 的消息：\n\n{msg.content}",
                    "respond_to": msg.content,
                    "to": msg.sender,
                    "msg_type": "response",
                    "ephemeral": True,
                })

            if on_progress:
                on_progress(COMMANDER_AGENT_ID, "discussion_start", {
                    "topic": "Agent 自主消息投递",
                    "participants": [a["agent_id"] for a in assignments],
                    "message": f"自动派送 {len(assignments)} 条 agent 间定向消息。",
                })
            self._execute_assignments(assignments, agents_map, thread, on_progress)
            rounds += 1

    def _build_reference_context(self, agent_ids: list, thread: ConversationThread) -> str:
        """从对话总线中提取指定 Agent 的最新产出，作为参考上下文"""
        results = thread.get_all_results()
        parts = []
        for aid in agent_ids:
            if aid in results:
                content_preview = results[aid][:1500]
                parts.append(f"### {aid} 的产出\n\n{content_preview}")
        return "\n\n".join(parts)

    def _run_cross_agent_sync(self, participant_ids: list, agents_map: dict, thread: ConversationThread, on_progress=None):
        """
        强制一次跨 Agent 互评沟通，确保团队成员不是各自孤立产出。
        仅在本轮执行中触发一次，避免成本失控。
        """
        if self._communication_round_done:
            return

        participants = []
        seen = set()
        for aid in participant_ids:
            if aid in agents_map and aid not in seen:
                seen.add(aid)
                participants.append(aid)

        if len(participants) < 2:
            return

        results = thread.get_all_results()
        ready = [aid for aid in participants if aid in results and results[aid].strip()]
        if len(ready) < 2:
            return

        sync_assignments = []
        for idx, aid in enumerate(ready):
            target = ready[(idx + 1) % len(ready)]
            target_role = agents_map[target]["role"]
            target_output = (results.get(target) or "")[:1500]
            sync_assignments.append({
                "agent_id": aid,
                "task": (
                    f"请评审 {target_role}（{target}）的最新产出，给出："
                    "1) 你认可的点；2) 一个关键风险；3) 一条可执行改进建议。"
                    "如果发现信息缺口，请明确提出一个追问。"
                ),
                "context": (
                    f"你需要与 {target} 协作，不要重复自己的原输出。\n\n"
                    f"## {target} 的产出片段\n\n{target_output}"
                ),
                "respond_to": f"{target} 的产出",
                "to": target,
                "msg_type": "debate",
                "ephemeral": True,
            })

        if on_progress:
            on_progress(COMMANDER_AGENT_ID, "discussion_start", {
                "topic": "跨 Agent 互评协作",
                "participants": ready,
                "message": "触发跨 Agent 互评，确保团队成员互相校正结论。",
            })

        self._execute_assignments(sync_assignments, agents_map, thread, on_progress)
        self._communication_round_done = True

    def _run_directed_collaboration_round(self, participant_ids: list, agents_map: dict, thread: ConversationThread, on_progress=None):
        """
        触发定向问答协作轮：A 点评并提问 B，B 再回应 A。
        这会产生真实的 Agent 间定向通信，而不是单纯广播汇报。
        """
        if self._directed_collab_rounds >= 2:
            return

        participants = []
        seen = set()
        for aid in participant_ids:
            if aid in agents_map and aid not in seen:
                seen.add(aid)
                participants.append(aid)

        results = thread.get_all_results()
        ready = [aid for aid in participants if (results.get(aid) or "").strip()]
        if len(ready) < 2:
            return

        ask_assignments = []
        for idx, sender in enumerate(ready):
            receiver = ready[(idx + 1) % len(ready)]
            receiver_output = (results.get(receiver) or "")[:1600]
            ask_assignments.append({
                "agent_id": sender,
                "task": (
                    f"请你审阅 {receiver} 的最新产出，并以“协作提问”形式回复："
                    "先给1条认可，再指出1个关键风险，最后提出1个必须对方回答的问题。"
                ),
                "context": f"对方产出片段：\n\n{receiver_output}",
                "to": receiver,
                "msg_type": "question",
                "ephemeral": True,
            })

        if on_progress:
            on_progress(COMMANDER_AGENT_ID, "discussion_start", {
                "topic": "定向协作问答",
                "participants": ready,
                "message": "触发 Agent 之间的点对点问答协作。",
            })
        self._execute_assignments(ask_assignments, agents_map, thread, on_progress)

        response_assignments = []
        for idx, receiver in enumerate(ready):
            asker = ready[(idx - 1) % len(ready)]
            response_assignments.append({
                "agent_id": receiver,
                "task": (
                    f"请回应 {asker} 给你的协作问题，回答要具体，并说明你将如何调整自己的结论或产出。"
                ),
                "context": "请基于对话历史中收到的问题作答，不要泛泛而谈。",
                "to": asker,
                "msg_type": "response",
                "ephemeral": True,
            })
        self._execute_assignments(response_assignments, agents_map, thread, on_progress)
        self._directed_collab_rounds += 1

    def _completion_quality_gate(self, thread: ConversationThread, agents_map: dict, on_progress=None) -> dict:
        """
        Commander 宣布完成前的硬性闸门：
        - 所有 Agent 至少有一次产出
        - 每个 Agent 最新产出评分达标
        未达标时返回自动补救任务（缺失补产出、低分返工）。
        """
        results = thread.get_all_results()
        missing_agents = [aid for aid in agents_map.keys() if aid not in results or not (results.get(aid) or "").strip()]
        weak_agents = []
        directed_interactions = thread.count_directed_interactions()

        for aid, spec in agents_map.items():
            content = (results.get(aid) or "").strip()
            if not content:
                continue
            review = self._review_output_once(spec, content)
            if not review.get("passed") or int(review.get("score", 0) or 0) < QUALITY_PASS_SCORE:
                weak_agents.append({
                    "agent_id": aid,
                    "score": int(review.get("score", 0) or 0),
                    "issues": review.get("issues", []),
                    "improvement_instructions": review.get("improvement_instructions", ""),
                })

        if not missing_agents and not weak_agents and directed_interactions >= 2:
            return {"ok": True, "reason": "所有 Agent 均有产出且质量达标。"}

        auto_assignments = []
        for aid in missing_agents:
            spec = agents_map[aid]
            auto_assignments.append({
                "agent_id": aid,
                "task": f"补齐你的核心产出，必须直接覆盖目标：{spec.get('goal', '')}",
                "context": "你此前尚无可用产出。请给出结构化、可直接进入最终文档的结果。",
            })

        for weak in weak_agents:
            aid = weak["agent_id"]
            issues = weak.get("issues") or []
            issue_text = "\n".join(f"- {x}" for x in issues) if issues else "- 质量未达标"
            instruction = weak.get("improvement_instructions") or "请针对问题逐条修改并增强证据支撑。"
            auto_assignments.append({
                "agent_id": aid,
                "task": "请返工你的上一版产出，并明确标注你修复了哪些问题。",
                "context": (
                    f"质量闸门未通过（score={weak.get('score', 0)}，要求>={QUALITY_PASS_SCORE}）。\n"
                    f"问题列表：\n{issue_text}\n\n"
                    f"返工要求：{instruction}"
                ),
            })

            if on_progress:
                on_progress(aid, "rework", {
                    "score": weak.get("score", 0),
                    "issues": issues,
                    "message": f"质量闸门触发返工：{aid}",
                })

        if directed_interactions < 2:
            ready_agents = [aid for aid in agents_map.keys() if (results.get(aid) or "").strip()]
            if len(ready_agents) >= 2:
                for idx, sender in enumerate(ready_agents):
                    receiver = ready_agents[(idx + 1) % len(ready_agents)]
                    receiver_output = (results.get(receiver) or "")[:1200]
                    auto_assignments.append({
                        "agent_id": sender,
                        "task": (
                            f"请对 {receiver} 的结论提出一条关键问题并给一条改进建议，"
                            "要求可执行、可验证。"
                        ),
                        "context": f"对方产出片段：\n\n{receiver_output}",
                        "to": receiver,
                        "msg_type": "question",
                        "ephemeral": True,
                    })

        reason_parts = []
        if missing_agents:
            reason_parts.append(f"缺少产出的 Agent: {', '.join(missing_agents)}")
        if weak_agents:
            reason_parts.append(
                "质量未达标的 Agent: "
                + ", ".join(f"{w['agent_id']}({w['score']})" for w in weak_agents)
            )
        if directed_interactions < 2:
            reason_parts.append("Agent 间定向协作不足（至少需要 2 条 question/response 互动）")

        return {
            "ok": False,
            "reason": "；".join(reason_parts) if reason_parts else "质量闸门未通过。",
            "missing_agents": missing_agents,
            "weak_agents": weak_agents,
            "directed_interactions": directed_interactions,
            "auto_assignments": auto_assignments,
        }

    def _review_output_once(self, agent_spec: dict, output: str) -> dict:
        """
        对单个 Agent 产出做一次快速审查，供完成闸门使用。
        审查失败时返回保守的低分结果，避免误放行。
        """
        quality_criteria = []
        if self.crew_plan:
            quality_criteria = self.crew_plan.get("task_analysis", {}).get("quality_criteria", [])
        criteria_text = "\n".join(f"- {c}" for c in quality_criteria) if quality_criteria else "无特定标准"

        user_message = (
            f"## 专家角色\n{agent_spec.get('role', '')}\n\n"
            f"## 分配的目标\n{agent_spec.get('goal', '')}\n\n"
            f"## 项目质量标准\n{criteria_text}\n\n"
            f"## 专家的产出\n\n{output}"
        )
        try:
            response = self.client.call(
                system=SUPERVISOR_REVIEW_PROMPT,
                messages=[{"role": "user", "content": user_message}],
                max_tokens=1024,
            )
            review = self._parse_json(response.get("content", ""))
            if isinstance(review, dict) and "score" in review:
                return review
        except Exception:
            pass

        return {
            "passed": False,
            "score": 0,
            "issues": ["自动审查失败，按未达标处理"],
            "improvement_instructions": "请重新组织产出并补充关键证据。",
        }

    # ==================== Skills 相关方法 ====================

    def _build_skills_context(self) -> str:
        """构建注入 orchestrator 提示词的 skills 列表"""
        if not self.registry:
            return ""
        skills = self.registry.get_all_for_prompt()
        if not skills:
            return ""

        tier_label = {"builtin": "内置★", "accumulated": "积累", "generated": "试用"}
        lines = [
            "\n\n## 可用 Skills 库（必须主动分配）",
            "",
            "**重要：** 规划每个 agent 时，必须逐一对照下表判断是否适用。能用的 skill 都应分配，不要因为不确定就跳过。",
            "",
            "| 名称 | 层级 | 适用场景说明 |",
            "|------|------|------------|",
        ]
        for s in skills:
            label = tier_label.get(s["tier"], s["tier"])
            desc = s["description"][:120].replace("|", "｜")
            lines.append(f"| `{s['name']}` | {label} | {desc} |")

        lines.append("")
        lines.append("**分配规则：** 在每个 agent 的 `skills` 字段中填入匹配的 skill 名称列表。一个 agent 可以有多个 skills。只有确实没有任何匹配时才填 `[]`。")
        return "\n".join(lines)

    def _normalize_agent_skills(self) -> None:
        """
        规范化并兜底填充每个 agent 的 skills：
        1) 去除不存在的 skill 名称
        2) 若为空，基于 role/goal/system_prompt 做轻量自动匹配
        """
        if not self.crew_plan or not self.registry:
            return

        all_skills = {s["name"] for s in self.registry.get_all_for_prompt()}
        agents = self.crew_plan.get("agents", [])
        if not isinstance(agents, list):
            return

        for agent in agents:
            raw = agent.get("skills", [])
            if not isinstance(raw, list):
                raw = []

            normalized = []
            for name in raw:
                if isinstance(name, str) and name in all_skills and name not in normalized:
                    normalized.append(name)

            if not normalized:
                normalized = self._auto_assign_skills(agent)

            agent["skills"] = normalized

    def _auto_assign_skills(self, agent_spec: dict, max_skills: int = 3) -> list[str]:
        """
        基于文本重叠对 skills 做启发式匹配，作为 LLM 规划失败时的兜底。
        """
        if not self.registry:
            return []

        context_text = " ".join(
            [
                str(agent_spec.get("role", "")),
                str(agent_spec.get("goal", "")),
                str(agent_spec.get("system_prompt", "")),
            ]
        ).lower()
        if not context_text.strip():
            return []

        ctx_tokens = set(re.findall(r"[a-z][a-z0-9_-]{2,}", context_text))
        executable = set(self.registry.get_skill_actions().keys())
        scored = []

        for skill in self.registry.get_all_for_prompt():
            name = skill["name"]
            name_l = name.lower()
            desc_l = (skill.get("description") or "").lower()
            score = 0

            if name_l in context_text:
                score += 6

            for part in re.split(r"[-_]", name_l):
                if len(part) >= 3 and part in ctx_tokens:
                    score += 2

            desc_tokens = set(re.findall(r"[a-z][a-z0-9_-]{2,}", desc_l))
            overlap = len(ctx_tokens & desc_tokens)
            score += min(overlap, 4)

            if name in executable:
                score += 1

            if score > 0:
                scored.append((score, name))

        scored.sort(key=lambda x: (-x[0], x[1]))
        return [name for _, name in scored[:max_skills]]

    def _research_for_planning(self, user_input: str) -> str:
        """
        规划前，主 Agent 自主联网调研行业背景（最多3次搜索）。
        先让 LLM 生成搜索词，再执行搜索，结果注入规划 prompt。
        """
        if not self.search_tool or not self.search_tool.available:
            return ""

        # 让 LLM 生成搜索词
        try:
            response = self.client.call(
                system=RESEARCH_QUERY_PROMPT,
                messages=[{"role": "user", "content": user_input[:1500]}],
                max_tokens=200,
            )
            queries = json.loads(response["content"])
            if not isinstance(queries, list):
                return ""
        except Exception:
            return ""

        # 执行搜索，收集结果
        parts = []
        for q in queries[:3]:
            result = self.search_tool.search(str(q), max_results=3)
            parts.append(f"**搜索：{q}**\n\n{result}")

        return "\n\n---\n\n".join(parts) if parts else ""

    def _supervise_agent(self, agent_spec: dict, on_progress=None):
        """
        主 Agent 审查单个 Agent 的产出，必要时触发返工（最多 MAX_AGENT_RETRIES 次）。
        """
        agent_id = agent_spec["id"]

        # 已通过审查的 agent 不重复审查（支持断点续跑）
        if agent_id in self._supervised_agents:
            return

        result = self.results.get(agent_id)

        if not result or result.get("status") != "success":
            return

        quality_criteria = []
        if self.crew_plan:
            quality_criteria = self.crew_plan.get("task_analysis", {}).get("quality_criteria", [])

        criteria_text = "\n".join(f"- {c}" for c in quality_criteria) if quality_criteria else "无特定标准"

        for attempt in range(MAX_AGENT_RETRIES):
            if on_progress:
                on_progress("system", "reviewing", {
                    "agent_id": agent_id,
                    "message": f"正在审查 [{agent_spec['role']}] 的产出质量...",
                })

            user_message = (
                f"## 专家角色\n{agent_spec['role']}\n\n"
                f"## 分配的目标\n{agent_spec['goal']}\n\n"
                f"## 项目质量标准\n{criteria_text}\n\n"
                f"## 专家的产出\n\n{result.get('output', '')}"
            )

            response = self.client.call(
                system=SUPERVISOR_REVIEW_PROMPT,
                messages=[{"role": "user", "content": user_message}],
                max_tokens=1024,
            )
            review = self._parse_json(response["content"])

            score = review.get("score", 5)
            passed = review.get("passed", True)

            if on_progress:
                on_progress(agent_id, "review_done", {
                    "passed": passed,
                    "score": score,
                    "issues": review.get("issues", []),
                    "message": f"审查完成，得分 {score}/10，{'通过' if passed else '需返工'}",
                })

            if passed:
                self._supervised_agents.add(agent_id)
                break

            # 返工：将审查意见注入 goal，重新执行
            issues_text = "\n".join(f"- {i}" for i in review.get("issues", []))
            improved_spec = dict(agent_spec)
            improved_spec["goal"] = (
                agent_spec["goal"]
                + f"\n\n## 返工要求（第 {attempt + 1} 次审查未通过）\n\n"
                + f"**存在的问题：**\n{issues_text}\n\n"
                + f"**改进指令：**\n{review.get('improvement_instructions', '请提升内容质量')}"
            )

            if on_progress:
                on_progress(agent_id, "rework", {
                    "attempt": attempt + 1,
                    "issues": review.get("issues", []),
                    "message": f"[{agent_spec['role']}] 开始第 {attempt + 1} 次返工...",
                })

            result = self.agent_executor.execute(improved_spec, on_progress)
            self.results[agent_id] = result

            if result.get("status") != "success":
                break  # 执行失败则不再继续

    def _reflect_on_feedback(self, on_progress=None):
        """
        所有 Agent 执行完毕后，读取用户在执行期间留下的反馈。
        调用主 Agent 分析反馈：如果现有产出不满足要求，重新执行相关 Agent。
        """
        # 读取所有 user_feedback_*.md 文件
        feedback_parts = []
        for f in self.workspace.list_files("/workspace/briefing"):
            if "user_feedback" in f["path"]:
                content = self.workspace.read(f["path"])
                if content and content.strip():
                    feedback_parts.append(content.strip())

        if not feedback_parts:
            return

        feedback_text = "\n\n".join(feedback_parts)

        if on_progress:
            on_progress("system", "working", {"message": "正在根据你的反馈重新思考..."})

        # 收集各 Agent 的产出摘要
        outputs_summary = "\n\n".join(
            f"=== {aid} ({(self._find_agent_spec(aid) or {}).get('role', aid)}) ===\n"
            f"{result.get('output', '')[:800]}"
            for aid, result in self.results.items()
            if result.get("status") == "success"
        )

        user_message = (
            f"## 各 Agent 当前产出摘要\n\n{outputs_summary}\n\n"
            f"## 用户反馈\n\n{feedback_text}"
        )

        response = self.client.call(
            system=EXECUTION_FEEDBACK_PROMPT,
            messages=[{"role": "user", "content": user_message}],
            max_tokens=2048,
        )

        reflection = self._parse_json(response["content"])

        reflection_msg = reflection.get("reflection", "已处理用户反馈")
        if on_progress:
            on_progress("system", "working", {"message": f"反思结果：{reflection_msg}"})

        if not reflection.get("needs_rerun"):
            return

        agents_to_rerun = reflection.get("agents_to_rerun", [])
        if not agents_to_rerun:
            return

        rerun_reason = reflection.get("rerun_reason", "")
        agents_map = {a["id"]: a for a in self.crew_plan["agents"]}

        for agent_id in agents_to_rerun:
            if agent_id not in agents_map:
                continue

            # 注入用户反馈到该 Agent 的 goal 中
            agent_spec = dict(agents_map[agent_id])
            agent_spec["goal"] = (
                agent_spec["goal"]
                + f"\n\n## 重要补充：用户反馈\n\n{feedback_text}"
                + (f"\n\n调整要求：{rerun_reason}" if rerun_reason else "")
            )

            if on_progress:
                on_progress(agent_id, "start", {"role": agent_spec["role"]})
                on_progress(agent_id, "working", {
                    "message": f"根据用户反馈重新工作..."
                })

            result = self.agent_executor.execute(agent_spec, on_progress)
            self.results[agent_id] = result

    def _learn_from_results(self, on_progress=None):
        """
        执行完成后的学习步骤：
          1. 对每个成功的 Agent 产出打分
          2. 将分数记录到已使用的 Skills
          3. 尝试从高质量产出中提炼新 Skill
        """
        if not self.synthesizer or not self.registry:
            return

        task_context = ""
        if self.crew_plan:
            task_context = self.crew_plan.get("task_analysis", {}).get("summary", "")

        for agent_id, result in self.results.items():
            if result.get("status") != "success":
                continue

            agent_spec = self._find_agent_spec(agent_id)
            if not agent_spec:
                continue

            output = result.get("output", "")
            if not output:
                continue

            # 1. 评分
            if on_progress:
                on_progress("system", "learning", {
                    "message": f"评估 {agent_spec['role']} 的产出质量...",
                })

            score_result = self.synthesizer.score_output(agent_spec, output)
            score = score_result.get("score", 5.0)

            # 将评分结果写入工作空间，便于溯源
            score_path = f"/workspace/agents/{agent_id}/quality_score.json"
            self.workspace.write(
                score_path,
                json.dumps(score_result, ensure_ascii=False, indent=2),
                author="evaluator",
            )

            # 2. 记录已使用 Skills 的分数
            for skill_name in agent_spec.get("skills", []):
                update = self.registry.record_usage(skill_name, score)
                if update.get("status") in ("promoted", "deprecated") and on_progress:
                    on_progress("system", "skill_update", {
                        "message": update["message"],
                    })

            # 3. 尝试提炼新 Skill（只对高质量产出）
            if score >= 7.0:
                new_skill = self.synthesizer.try_synthesize(
                    agent_spec, output, task_context, score
                )
                if new_skill and new_skill["status"] == "created" and on_progress:
                    on_progress("system", "skill_created", {
                        "skill_name": new_skill["name"],
                        "agent_id": agent_id,
                        "message": f"从 {agent_spec['role']} 的产出中提炼了新 Skill: {new_skill['name']}",
                    })

    # ==================== 内部工具方法 ====================

    def _parse_json(self, text: str, source: str = "unknown") -> dict:
        """从 LLM 输出中解析 JSON，失败时返回错误字典（兼容旧代码）"""
        try:
            return self._parse_json_strict(text, source=source)
        except ValueError as e:
            return {"error": str(e), "raw_response": text[:500]}

    def _parse_json_strict(self, text: str, source: str = "unknown") -> dict:
        """
        从 LLM 输出中解析 JSON，失败时抛出 ValueError。
        依次尝试：直接解析 → 去 markdown 包裹 → 提取首尾大括号。
        """
        # 直接解析
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # 去掉 markdown 代码块标记（```json ... ``` 或 ``` ... ```）
        cleaned = re.sub(r'^```(?:json)?\s*', '', text.strip())
        cleaned = re.sub(r'\s*```$', '', cleaned)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass

        # 提取第一个 { 到最后一个 }
        start = text.find('{')
        end = text.rfind('}')
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass

        # 全部失败：打印原始内容方便排查，然后抛异常
        print("=== LLM 原始响应（JSON 解析失败）===")
        print(text[:2000])
        print("=== 响应结束 ===")
        raise LLMJSONParseError(
            f"模型返回的内容无法解析为 JSON（长度={len(text)}）。"
            "请检查终端输出查看原始响应。"
            "可能原因：输出被截断 / 模型添加了额外说明文字。"
            ,
            raw_response=text[:2000],
            source=source,
        )

    def _read_materials(self) -> str:
        """读取用户上传的参考材料文本"""
        files = self.workspace.list_files("/workspace/briefing/materials")
        if not files:
            return ""
        parts = []
        for f in files:
            content = self.workspace.read(f["path"])
            if content:
                name = f["path"].rsplit("/", 1)[-1]
                parts.append(f"### {name}\n\n{content}")
        return "\n\n".join(parts)

    def _find_agent_spec(self, agent_id: str) -> dict:
        """根据 ID 找到 Agent 规格"""
        if not self.crew_plan:
            return None
        for agent in self.crew_plan.get("agents", []):
            if agent["id"] == agent_id:
                return agent
        return None

    def _sections_to_markdown(self, sections: list) -> str:
        """将 sections 列表转为完整的 Markdown 文档"""
        parts = []
        for s in sections:
            parts.append(f"## {s['title']}\n\n{s['content']}")
        return "\n\n---\n\n".join(parts)

    def _enrich_draft_with_visuals(self) -> None:
        """
        为草稿生成少量高价值图表，并插回对应章节。
        """
        if not self.draft or "sections" not in self.draft:
            return

        skill_executor = getattr(self.agent_executor, "skill_executor", None)
        if not skill_executor or not self.registry or "svg-chart" not in self.registry.skills:
            return

        try:
            payload = {
                "sections": self.draft.get("sections", []),
                "materials": self._read_materials(),
            }
            response = self.client.call(
                system=VISUAL_ENRICHMENT_PROMPT,
                messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                max_tokens=3000,
            )
            spec = self._parse_json(response["content"])
            charts = spec.get("charts", []) if isinstance(spec, dict) else []
        except Exception:
            charts = []

        for idx, chart in enumerate(charts[:3], start=1):
            section_id = chart.get("section_id")
            section = next((s for s in self.draft.get("sections", []) if s.get("id") == section_id), None)
            if not section:
                continue

            chart_type = str(chart.get("chart_type", "")).strip().lower()
            labels = chart.get("labels", [])
            values = chart.get("values", [])
            if chart_type not in {"bar", "line", "pie"}:
                continue
            if not isinstance(labels, list) or not isinstance(values, list) or not labels or len(labels) != len(values):
                continue

            safe_section = re.sub(r"[^a-z0-9_-]+", "_", str(section_id).lower()) or f"section_{idx}"
            rel_static = f"generated/charts/{safe_section}_{idx}.svg"
            abs_static = os.path.abspath(os.path.join("static", rel_static))
            try:
                skill_executor.run(
                    "svg-chart",
                    "render_chart",
                    {
                        "chart_type": chart_type,
                        "title": str(chart.get("title", section.get("title", "Chart"))).strip(),
                        "labels_json": json.dumps(labels, ensure_ascii=False),
                        "values_json": json.dumps(values, ensure_ascii=False),
                        "output_path": abs_static,
                    },
                )
            except Exception:
                continue

            caption = str(chart.get("caption", "")).strip() or "图表补充说明"
            figure_md = f"\n\n![{caption}](/static/{rel_static})\n\n*{caption}*\n"
            if figure_md not in section["content"]:
                section["content"] += figure_md
