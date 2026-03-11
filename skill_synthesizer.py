"""
skill_synthesizer.py — Skill 提炼与质量评分引擎

两个核心职责：
  1. score_output()    — 对 Agent 产出打分（1-10），记录优缺点
  2. try_synthesize()  — 从高质量产出中提炼可复用 SKILL.md
"""

import json
import re

try:
    import yaml
    _HAS_YAML = True
except ImportError:
    _HAS_YAML = False

# ── Prompt 模板 ──────────────────────────────────────────────────────

_SCORE_PROMPT = """你是 AutoCrew 的质量评审官。请对下面这个 Agent 的产出打分。

**Agent 角色：** {role}
**Agent 目标：** {goal}

**产出内容：**
{output}

## 评分标准（总分 10 分）

| 维度 | 权重 | 说明 |
|------|------|------|
| 完整性 | 30% | 是否完整覆盖了目标要求的所有方面 |
| 专业深度 | 30% | 是否有数据支撑、有逻辑、避免空话套话 |
| 实用价值 | 25% | 对实际决策是否有帮助 |
| 格式规范 | 15% | Markdown 结构是否清晰，层级是否合理 |

只输出 JSON，不要其他内容：
{{"score": 7.5, "strengths": ["优点1", "优点2"], "weaknesses": ["不足1"]}}"""


_SYNTHESIZE_PROMPT = """你是 AutoCrew 的 Skill 提炼专家。分析一次 Agent 的成功执行，判断是否值得提炼为可复用 Skill。

**本次任务背景：** {task_context}
**Agent 角色：** {role}
**Agent 目标：** {goal}
**产出质量评分：** {score}/10

**已有 Skills（避免重复创建）：**
{existing_skills}

## 判断标准

值得提炼的条件（三条必须同时满足）：
1. 评分 >= 7.0（当前评分 {score}）
2. Agent 展示了可推广的方法论，而不只是执行了一次特定任务
3. 与现有 Skills 没有高度重叠（超过 80% 相似则跳过）

## 输出格式

如果值得提炼：
{{"should_create": true, "reason": "提炼理由", "skill_name": "skill-name（小写字母加连字符，3-5个词）", "skill_md": "完整的 SKILL.md 内容"}}

SKILL.md 要求：
- YAML frontmatter 包含 name 和 description（description 100 字以内，说清楚做什么、何时用）
- body 包含：核心方法论、工作步骤、质量标准
- body 不超过 300 行，去掉任务特定内容，保留通用框架

如果不值得提炼：
{{"should_create": false, "reason": "不创建的理由"}}

只输出 JSON，不要其他内容。"""


# ── 主类 ────────────────────────────────────────────────────────────

class SkillSynthesizer:
    """Agent 产出质量评分 + Skill 提炼"""

    def __init__(self, api_client, registry):
        self.client = api_client
        self.registry = registry

    def score_output(self, agent_spec: dict, output: str) -> dict:
        """
        对单个 Agent 的产出打分。
        Returns: {"score": float, "strengths": list, "weaknesses": list}
        """
        prompt = _SCORE_PROMPT.format(
            role=agent_spec.get("role", ""),
            goal=(agent_spec.get("goal") or "")[:300],
            output=output[:2500],
        )
        try:
            resp = self.client.call(
                system="你是质量评审官，只输出 JSON，不输出其他内容。",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=256,
            )
            result = self._parse_json(resp["content"])
            if isinstance(result, dict) and "score" in result:
                return {
                    "score": float(result["score"]),
                    "strengths": result.get("strengths", []),
                    "weaknesses": result.get("weaknesses", []),
                }
        except Exception:
            pass
        return {"score": 5.0, "strengths": [], "weaknesses": []}

    def try_synthesize(
        self,
        agent_spec: dict,
        output: str,
        task_context: str,
        score: float,
    ) -> dict | None:
        """
        尝试从 Agent 产出中提炼一个新 Skill。

        Returns:
            {"name": str, "status": "created"|"exists"}  成功时
            None  不值得提炼或失败时
        """
        if score < 7.0:
            return None

        existing = self.registry.get_all_for_prompt()
        existing_str = "\n".join(
            f"- {s['name']} ({s['tier']}): {s['description'][:80]}"
            for s in existing
        ) or "（当前无 Skills）"

        prompt = _SYNTHESIZE_PROMPT.format(
            task_context=(task_context or "")[:400],
            role=agent_spec.get("role", ""),
            goal=(agent_spec.get("goal") or "")[:300],
            score=score,
            existing_skills=existing_str,
        )

        try:
            resp = self.client.call(
                system="你是 Skill 提炼专家，只输出 JSON，不输出其他内容。",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=2000,
            )
            data = self._parse_json(resp["content"])
        except Exception:
            return None

        if not data or not data.get("should_create"):
            return None

        name = (data.get("skill_name") or "").strip()
        skill_md = (data.get("skill_md") or "").strip()

        if not name or not skill_md:
            return None

        valid, _err = self._validate(skill_md)
        if not valid:
            return None

        result = self.registry.register_generated(name, skill_md)
        if result["status"] in ("ok", "exists"):
            return {"name": name, "status": result["status"]}

        return None

    # ── 格式校验 ─────────────────────────────────────────────────────

    def _validate(self, skill_md: str) -> tuple[bool, str]:
        """基础格式校验，对齐 Anthropic skills 规范"""
        if not skill_md.strip().startswith("---"):
            return False, "Missing YAML frontmatter"

        parts = skill_md.split("---", 2)
        if len(parts) < 3:
            return False, "Invalid frontmatter structure"

        try:
            if _HAS_YAML:
                fm = yaml.safe_load(parts[1])
            else:
                fm = self._parse_frontmatter_simple(parts[1])

            if not fm or not isinstance(fm, dict):
                return False, "Empty or invalid frontmatter"
            if not fm.get("name"):
                return False, "Missing 'name' field"
            if not fm.get("description"):
                return False, "Missing 'description' field"
        except Exception as e:
            return False, f"YAML parse error: {e}"

        body = parts[2].strip()
        if len(body) < 50:
            return False, "Body too short"

        if len(skill_md.splitlines()) > 500:
            return False, "Exceeds 500 lines"

        return True, ""

    def _parse_frontmatter_simple(self, text: str) -> dict:
        result = {}
        for line in text.splitlines():
            if ":" in line:
                key, _, val = line.partition(":")
                result[key.strip()] = val.strip().strip("\"'")
        return result

    def _parse_json(self, text: str) -> dict:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
        cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
        return {}
