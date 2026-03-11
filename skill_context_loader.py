from pathlib import Path


class SkillContextError(RuntimeError):
    """Skill 资源加载失败。"""


class SkillContextLoader:
    """按需列出和读取 skill 目录内的资源文件。"""

    ALLOWED_DIR_PREFIXES = ("references", "assets", "scripts")
    READABLE_SUFFIXES = {
        ".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".py", ".sh", ".js", ".xml"
    }

    def __init__(self, registry):
        self.registry = registry

    def list_resources(self, skill_name: str) -> list[dict]:
        skill_dir = self.registry.get_skill_dir(skill_name)
        if not skill_dir:
            raise SkillContextError(f"Skill '{skill_name}' 目录不存在")

        rows = []
        for prefix in self.ALLOWED_DIR_PREFIXES:
            base = skill_dir / prefix
            if not base.exists() or not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(skill_dir).as_posix()
                rows.append({
                    "path": rel,
                    "kind": prefix,
                    "size": path.stat().st_size,
                })
        return rows

    def read_resource(self, skill_name: str, relative_path: str, max_chars: int = 4000) -> dict:
        skill_dir = self.registry.get_skill_dir(skill_name)
        if not skill_dir:
            raise SkillContextError(f"Skill '{skill_name}' 目录不存在")

        candidate = (skill_dir / relative_path).resolve()
        try:
            candidate.relative_to(skill_dir.resolve())
        except ValueError as exc:
            raise SkillContextError("不允许读取 skill 目录之外的路径") from exc

        if not candidate.exists() or not candidate.is_file():
            raise SkillContextError(f"Skill 资源不存在: {relative_path}")

        rel = candidate.relative_to(skill_dir).as_posix()
        if not rel.startswith(self.ALLOWED_DIR_PREFIXES):
            raise SkillContextError("只允许读取 references/assets/scripts 目录中的资源")

        suffix = candidate.suffix.lower()
        if suffix not in self.READABLE_SUFFIXES:
            return {
                "path": rel,
                "content": f"[binary or unsupported resource: {rel}]",
                "truncated": False,
            }

        content = candidate.read_text(encoding="utf-8", errors="replace")
        truncated = len(content) > max_chars
        return {
            "path": rel,
            "content": content[:max_chars],
            "truncated": truncated,
        }
