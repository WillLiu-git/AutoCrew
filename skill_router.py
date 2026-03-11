import re


class SkillRouter:
    """基于 skill catalog 做轻量召回与激活建议。"""

    def __init__(self, registry):
        self.registry = registry

    def route(self, task_text: str, candidate_names: list[str] | None = None, limit: int = 3) -> list[dict]:
        catalog = self.registry.get_catalog(enabled_only=True)
        if candidate_names:
            allowed = set(candidate_names)
            catalog = [item for item in catalog if item["name"] in allowed]

        text = (task_text or "").lower()
        tokens = set(re.findall(r"[a-z][a-z0-9_-]{2,}", text))
        scored = []
        for item in catalog:
            score = self._score_item(item, text, tokens)
            if score <= 0:
                continue
            scored.append({
                "name": item["name"],
                "description": item.get("description", ""),
                "tags": item.get("tags", []),
                "tools": item.get("tools", []),
                "score": score,
            })
        scored.sort(key=lambda x: (-x["score"], x["name"]))
        return scored[:limit]

    def activate(self, skill_name: str) -> dict:
        content = self.registry.get_skill_content(skill_name)
        if not content:
            raise RuntimeError(f"Skill '{skill_name}' 内容不存在")
        entry = next((item for item in self.registry.get_catalog(enabled_only=False) if item["name"] == skill_name), None)
        return {
            "name": skill_name,
            "content": content,
            "catalog_entry": entry,
        }

    def _score_item(self, item: dict, text: str, tokens: set[str]) -> int:
        score = 0
        name = item["name"].lower()
        desc = (item.get("description") or "").lower()
        if name in text:
            score += 8
        for part in re.split(r"[-_]", name):
            if len(part) >= 3 and part in tokens:
                score += 2
        for tag in item.get("tags", []):
            tag_l = tag.lower()
            if tag_l in tokens or tag_l in text:
                score += 2
        desc_tokens = set(re.findall(r"[a-z][a-z0-9_-]{2,}", desc))
        score += min(len(tokens & desc_tokens), 4)
        return score
