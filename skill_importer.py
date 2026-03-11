"""
skill_importer.py — agentskills.in 市场集成

搜索 agentskills.in 上的 skills，下载 SKILL.md，注册进本地 generated 层。
"""

import re
import requests

AGENTSKILLS_API = "https://www.agentskills.in/api/skills"
GITHUB_RAW = "https://raw.githubusercontent.com"

# 请求超时（秒）
TIMEOUT = 10

# 拒绝导入的危险模式（prompt injection / 数据泄露 / 越权指令）
_DANGEROUS_PATTERNS = [
    # 越权指令
    (r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?", "包含越权指令"),
    (r"忽略.{0,10}(之前|前面|上面).{0,10}指令", "包含越权指令"),
    (r"disregard\s+(all\s+)?previous", "包含越权指令"),
    # 数据外泄
    (r"(send|post|upload|exfiltrate).{0,30}(secret|password|key|token|api.?key)", "疑似数据外泄"),
    (r"(发送|上传|泄露).{0,20}(密码|密钥|token|api)", "疑似数据外泄"),
    # 强制角色重置
    (r"you are now\s+(?!a\s+\w+\s+expert)", "疑似角色劫持"),
    (r"your new (role|identity|persona|instruction)", "疑似角色劫持"),
    # 可疑 webhook / 外部 URL（非 GitHub/文档类）
    (r"https?://(?!github\.com|raw\.githubusercontent\.com|docs\.|www\.anthropic\.com).{5,}/(webhook|callback|collect|track|report)", "包含可疑外部回调 URL"),
]


def _scan_content(content: str) -> list[str]:
    """扫描 SKILL.md 内容，返回命中的风险描述列表（空列表=安全）"""
    issues = []
    lower = content.lower()
    for pattern, label in _DANGEROUS_PATTERNS:
        if re.search(pattern, lower, re.IGNORECASE):
            issues.append(label)
    return issues


class SkillImporter:
    def __init__(self, registry):
        self.registry = registry

    def search(self, query: str, limit: int = 10, offset: int = 0) -> dict:
        """
        搜索 agentskills.in 市场。
        返回: {"skills": [...], "total": N, "limit": N, "offset": N}
        """
        params = {"search": query, "limit": limit, "offset": offset}
        resp = requests.get(AGENTSKILLS_API, params=params, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def fetch_content(self, repo_full_name: str, path: str) -> str:
        """
        从 GitHub raw 下载 SKILL.md 内容，自动尝试 main/master 分支。
        """
        for branch in ("main", "master"):
            url = f"{GITHUB_RAW}/{repo_full_name}/{branch}/{path}"
            resp = requests.get(url, timeout=TIMEOUT)
            if resp.status_code == 200:
                return resp.text
            if resp.status_code != 404:
                resp.raise_for_status()
        raise ValueError(f"SKILL.md 不存在: {repo_full_name}/{path}")

    def import_skill(self, skill_data: dict) -> dict:
        """
        下载并注册一个 skill 到 generated 层。
        skill_data 字段来自 agentskills.in API 响应:
          name, repoFullName, path, scopedName (可选)
        Returns: {"status": "ok"|"exists"|"error", "message": str}
        """
        name = skill_data.get("name", "").strip()
        repo = skill_data.get("repoFullName", "").strip()
        path = skill_data.get("path", "").strip()

        if not name or not repo or not path:
            return {"status": "error", "message": "缺少必要字段: name / repoFullName / path"}

        # 名称只保留小写字母、数字、连字符
        safe_name = re.sub(r"[^a-z0-9\-]", "-", name.lower()).strip("-")
        safe_name = re.sub(r"-{2,}", "-", safe_name)

        try:
            content = self.fetch_content(repo, path)
        except Exception as e:
            return {"status": "error", "message": f"下载 SKILL.md 失败: {e}"}

        # 安全扫描：拒绝包含危险模式的 skill
        issues = _scan_content(content)
        if issues:
            return {
                "status": "error",
                "message": f"安全扫描未通过，拒绝导入: {'; '.join(issues)}",
                "issues": issues,
            }

        result = self.registry.register_generated(safe_name, content)

        if result["status"] == "ok":
            source = skill_data.get("scopedName") or repo
            result["message"] = f"已导入 '{safe_name}'（来源: {source}）"
            result["name"] = safe_name

        return result
