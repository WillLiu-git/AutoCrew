"""
skills_registry.py — Skills 三级注册表

三个层级：
  builtin     — 预置精品技能，只读，保证底线质量
  accumulated — 经验证的积累技能，系统的核心资产
  generated   — 试用期技能，等待评分和使用次数验证

磁盘结构：
  skills/
  ├── builtin/skill-name/SKILL.md
  ├── accumulated/skill-name/SKILL.md
  ├── generated/skill-name/SKILL.md
  ├── deprecated/skill-name/SKILL.md
  └── skills_index.json
"""

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

try:
    import yaml
    _HAS_YAML = True
except ImportError:
    _HAS_YAML = False


class SkillsRegistry:
    """Skills 三级管理：注册、查询、评分、晋升、淘汰"""

    TIERS = ["builtin", "accumulated", "generated"]

    # generated → accumulated 晋升门槛
    PROMOTE_MIN_USES = 3
    PROMOTE_MIN_SCORE = 7.0

    # accumulated → deprecated 淘汰门槛
    DEMOTE_MIN_USES = 5
    DEMOTE_MAX_SCORE = 5.5

    def __init__(self, base_path: str = "skills"):
        self.base_path = Path(base_path)
        self.index_path = self.base_path / "skills_index.json"
        self.skills: dict = {}

        for tier in [*self.TIERS, "deprecated"]:
            (self.base_path / tier).mkdir(parents=True, exist_ok=True)

        self._load()

    # ── 查询接口 ──────────────────────────────────────────────────────

    def get_all_for_prompt(self) -> list[dict]:
        """
        返回所有可用 skills 的摘要，供 orchestrator 提示词使用。
        按层级优先级排序：builtin > accumulated > generated。
        """
        tier_order = {"builtin": 0, "accumulated": 1, "generated": 2}
        result = []
        for name, info in sorted(
            self.skills.items(),
            key=lambda x: (tier_order.get(x[1].get("tier"), 9), x[0]),
        ):
            desc = info.get("description", "")
            result.append({
                "name": name,
                "tier": info.get("tier"),
                "description": desc[:200] if len(desc) > 200 else desc,
                "tags": info.get("tags", []),
                "tools": info.get("tools", []),
                "enabled": info.get("enabled", True),
                "version": info.get("version"),
                "usage_count": info.get("usage_count", 0),
                "avg_score": info.get("avg_score"),
            })
        return result

    def get_catalog(self, tier: str = None, enabled_only: bool = True, tag: str | None = None) -> list[dict]:
        """返回 skill catalog，支持按 tier/tag/enabled 过滤。"""
        rows = []
        for item in self.get_all_for_prompt():
            if tier and item.get("tier") != tier:
                continue
            if enabled_only and item.get("enabled") is False:
                continue
            if tag and tag not in (item.get("tags") or []):
                continue
            rows.append(item)
        return rows

    def get_skill_content(self, name: str) -> str | None:
        """读取 skill 完整的 SKILL.md 内容"""
        info = self.skills.get(name)
        if not info:
            return None
        path = Path(info["path"])
        return path.read_text(encoding="utf-8") if path.exists() else None

    def get_skill_dir(self, name: str) -> Path | None:
        """返回 skill 目录；若本地副本缺资源，回退到 skills-main 原目录。"""
        info = self.skills.get(name)
        if not info:
            return None

        local_dir = Path(info["path"]).parent
        if local_dir.exists():
            return local_dir

        fallback_dir = Path("skills-main") / "skills" / name
        if fallback_dir.exists():
            return fallback_dir

        return None

    def get_skill_manifest(self, name: str) -> dict | None:
        """读取 skill.json manifest。"""
        skill_dir = self.get_skill_dir(name)
        if not skill_dir:
            return None

        manifest_path = skill_dir / "skill.json"
        if not manifest_path.exists():
            local_manifest = self.base_path / self.skills[name]["tier"] / name / "skill.json"
            if local_manifest.exists():
                manifest_path = local_manifest
            else:
                fallback_manifest = Path("skills-main") / "skills" / name / "skill.json"
                if fallback_manifest.exists():
                    manifest_path = fallback_manifest
                else:
                    return None

        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def get_skill_actions(self, names: list[str] | None = None) -> dict[str, dict]:
        """返回给定 skills 的 action 清单。"""
        selected = names or list(self.skills.keys())
        result = {}
        for name in selected:
            manifest = self.get_skill_manifest(name)
            if not manifest:
                continue
            actions = manifest.get("actions")
            if isinstance(actions, dict) and actions:
                result[name] = actions
        return result

    def list_skills(self, tier: str = None) -> list[dict]:
        """列出 skills，可按层级过滤"""
        rows = []
        for name, info in self.skills.items():
            if tier and info.get("tier") != tier:
                continue
            rows.append({
                "name": name,
                "tier": info.get("tier"),
                "description": (info.get("description") or "")[:120],
                "tags": info.get("tags", []),
                "tools": info.get("tools", []),
                "enabled": info.get("enabled", True),
                "version": info.get("version"),
                "usage_count": info.get("usage_count", 0),
                "avg_score": info.get("avg_score"),
                "created_at": info.get("created_at"),
                "last_used": info.get("last_used"),
            })
        return sorted(rows, key=lambda x: x["name"])

    def set_enabled(self, name: str, enabled: bool) -> dict:
        if name not in self.skills:
            return {"status": "error", "message": f"Skill '{name}' not found"}
        self.skills[name]["enabled"] = bool(enabled)
        self._save_index()
        return {"status": "ok", "message": f"Skill '{name}' enabled={bool(enabled)}"}

    # ── 写入接口 ──────────────────────────────────────────────────────

    def import_from_directory(self, source_dir: str, tier: str = "builtin") -> int:
        """
        从任意本地目录批量导入 skills（每个子目录一个 skill，需有 SKILL.md）。
        已存在的 skill 跳过（不覆盖）。返回本次新导入数量。
        """
        source = Path(source_dir)
        if not source.exists():
            return 0

        imported = 0
        for skill_dir in sorted(source.iterdir()):
            if not skill_dir.is_dir():
                continue
            skill_path = skill_dir / "SKILL.md"
            if not skill_path.exists():
                continue
            name = skill_dir.name
            if name in self.skills:
                continue

            dst_dir = self.base_path / tier / name
            dst_dir.mkdir(parents=True, exist_ok=True)
            for item in skill_dir.iterdir():
                target = dst_dir / item.name
                if item.is_dir():
                    if target.exists():
                        shutil.rmtree(target)
                    shutil.copytree(item, target)
                else:
                    shutil.copy2(item, target)

            content = skill_path.read_text(encoding="utf-8")
            metadata = self._parse_metadata(content, name=name)
            self.skills[name] = {
                "tier": tier,
                "path": str(dst_dir / "SKILL.md"),
                "name": metadata["name"],
                "description": metadata["description"],
                "tags": metadata["tags"],
                "tools": self._derive_tools(name, metadata["tools"], dst_dir, metadata["description"]),
                "enabled": metadata["enabled"],
                "version": metadata["version"],
                "usage_count": 0,
                "scores": [],
                "avg_score": None,
                "created_at": datetime.now().isoformat(),
                "last_used": None,
            }
            imported += 1

        if imported:
            self._save_index()
        return imported

    def register_generated(self, name: str, skill_md: str) -> dict:
        """
        注册一个新生成的 skill（进入 generated 层级）。
        Returns: {"status": "ok"|"exists"|"error", "message": str}
        """
        if name in self.skills:
            return {
                "status": "exists",
                "message": f"Skill '{name}' already exists in tier '{self.skills[name].get('tier')}'",
            }

        skill_dir = self.base_path / "generated" / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_path = skill_dir / "SKILL.md"
        skill_path.write_text(skill_md, encoding="utf-8")
        metadata = self._parse_metadata(skill_md, name=name)

        self.skills[name] = {
            "tier": "generated",
            "path": str(skill_path),
            "name": metadata["name"],
            "description": metadata["description"],
            "tags": metadata["tags"],
            "tools": self._derive_tools(name, metadata["tools"], skill_dir, metadata["description"]),
            "enabled": metadata["enabled"],
            "version": metadata["version"],
            "usage_count": 0,
            "scores": [],
            "avg_score": None,
            "created_at": datetime.now().isoformat(),
            "last_used": None,
        }
        self._save_index()
        return {"status": "ok", "message": f"Skill '{name}' registered in generated tier"}

    def record_usage(self, name: str, score: float) -> dict:
        """
        记录一次使用并打分。内置 skills 只统计，不做晋升/淘汰。
        Returns: {"status": "ok"|"promoted"|"deprecated", "message": str}
        """
        if name not in self.skills:
            return {"status": "error", "message": f"Skill '{name}' not found"}

        info = self.skills[name]
        score = round(max(1.0, min(10.0, float(score))), 1)

        scores = info.setdefault("scores", [])
        scores.append(score)
        info["usage_count"] = len(scores)
        info["avg_score"] = round(sum(scores) / len(scores), 2)
        info["last_used"] = datetime.now().isoformat()
        self._save_index()

        tier = info.get("tier")
        if tier == "generated":
            result = self._check_promote(name)
            if result:
                return result
        elif tier == "accumulated":
            result = self._check_demote(name)
            if result:
                return result

        return {
            "status": "ok",
            "message": f"Recorded: skill='{name}', score={score}, avg={info['avg_score']}",
        }

    # ── 内部方法 ──────────────────────────────────────────────────────

    def _load(self):
        changed = False
        if self.index_path.exists():
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                self.skills = data.get("skills", {})
            except Exception:
                self.skills = {}
        for name, info in list(self.skills.items()):
            skill_path = Path(info.get("path", ""))
            if not skill_path.exists():
                continue
            if any(key not in info for key in ("tags", "tools", "enabled", "version")):
                metadata = self._parse_metadata(skill_path.read_text(encoding="utf-8"), name=name)
                info.setdefault("name", metadata["name"])
                info.setdefault("description", metadata["description"])
                info["tags"] = metadata["tags"]
                info["tools"] = self._derive_tools(name, metadata["tools"], skill_path.parent, metadata["description"])
                info["enabled"] = metadata["enabled"]
                info["version"] = metadata["version"]
                changed = True
        self._sync_from_disk()
        if changed:
            self._save_index()

    def _sync_from_disk(self):
        """扫描磁盘，把未在索引中的 SKILL.md 补录进来"""
        changed = False
        for tier in self.TIERS:
            tier_dir = self.base_path / tier
            if not tier_dir.exists():
                continue
            for skill_dir in sorted(tier_dir.iterdir()):
                if not skill_dir.is_dir():
                    continue
                skill_path = skill_dir / "SKILL.md"
                if not skill_path.exists():
                    continue
                name = skill_dir.name
                if name not in self.skills:
                    content = skill_path.read_text(encoding="utf-8")
                    metadata = self._parse_metadata(content, name=name)
                    self.skills[name] = {
                        "tier": tier,
                        "path": str(skill_path),
                        "name": metadata["name"],
                        "description": metadata["description"],
                        "tags": metadata["tags"],
                        "tools": self._derive_tools(name, metadata["tools"], skill_dir, metadata["description"]),
                        "enabled": metadata["enabled"],
                        "version": metadata["version"],
                        "usage_count": 0,
                        "scores": [],
                        "avg_score": None,
                        "created_at": datetime.now().isoformat(),
                        "last_used": None,
                    }
                    changed = True
        if changed:
            self._save_index()

    def _save_index(self):
        self.index_path.write_text(
            json.dumps({"skills": self.skills}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _parse_metadata(self, skill_md: str, name: str = "") -> dict:
        """从 YAML frontmatter 解析最小 catalog 元数据。"""
        frontmatter = self._parse_frontmatter(skill_md)
        description = str(frontmatter.get("description", "")).strip()
        skill_name = str(frontmatter.get("name") or name).strip() or name
        tags = self._normalize_string_list(frontmatter.get("tags"))
        tools = self._normalize_string_list(frontmatter.get("tools"))
        version = str(frontmatter.get("version", "")).strip() or None
        enabled = frontmatter.get("enabled", True)
        if not isinstance(enabled, bool):
            enabled = str(enabled).strip().lower() not in {"false", "0", "no", "off"}

        # Fallback inference keeps old skills usable even without rich frontmatter.
        inferred = self._infer_catalog_fields(skill_name, description)
        if not tags:
            tags = inferred["tags"]
        if not tools:
            tools = inferred["tools"]

        return {
            "name": skill_name,
            "description": description,
            "tags": tags,
            "tools": tools,
            "enabled": enabled,
            "version": version,
        }

    def _parse_description(self, skill_md: str) -> str:
        """兼容旧代码：返回 description。"""
        return self._parse_metadata(skill_md).get("description", "")

    def _parse_frontmatter(self, skill_md: str) -> dict:
        """解析 YAML frontmatter；无 PyYAML 时降级支持常见键。"""
        if not skill_md.strip().startswith("---"):
            return {}
        parts = skill_md.split("---", 2)
        if len(parts) < 3:
            return {}
        try:
            if _HAS_YAML:
                fm = yaml.safe_load(parts[1])
                return fm if isinstance(fm, dict) else {}
        except Exception:
            pass

        raw = parts[1]
        data = {}
        for key in ("name", "description", "license", "version", "enabled"):
            m = re.search(rf"^{key}:\s*(.*?)\s*$", raw, re.MULTILINE)
            if m:
                data[key] = m.group(1).strip().strip("\"'")

        for key in ("tags", "tools"):
            m = re.search(rf"^{key}:\s*\[(.*?)\]\s*$", raw, re.MULTILINE)
            if m:
                values = [part.strip().strip("\"'") for part in m.group(1).split(",")]
                data[key] = [v for v in values if v]
        return data

    def _normalize_string_list(self, value) -> list[str]:
        if not value:
            return []
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        if isinstance(value, str):
            parts = re.split(r"[,|]", value)
            return [part.strip() for part in parts if part.strip()]
        return []

    def _infer_catalog_fields(self, name: str, description: str) -> dict:
        text = f"{name} {description}".lower()
        tags = set(re.findall(r"[a-z][a-z0-9_-]{2,}", text))
        tools = set()

        if any(token in text for token in ("python", "script", "pypdf", "openpyxl", "pandoc")):
            tools.add("python")
        if any(token in text for token in ("bash", "shell", "libreoffice", "command")):
            tools.add("bash")
        if any(token in text for token in ("file", "document", "pdf", "docx", "xlsx", "pptx")):
            tools.add("filesystem")

        return {
            "tags": sorted(tags)[:12],
            "tools": sorted(tools),
        }

    def _derive_tools(self, skill_name: str, frontmatter_tools: list[str], skill_dir: Path, description: str) -> list[str]:
        tools = set(frontmatter_tools or [])
        manifest = self.get_skill_manifest(skill_name)
        actions = manifest.get("actions", {}) if isinstance(manifest, dict) else {}

        for action in actions.values():
            interpreter = str(action.get("interpreter", "python")).lower()
            if interpreter == "python":
                tools.add("python")
            elif interpreter:
                tools.add(interpreter)
            if action.get("script"):
                tools.add("filesystem")

        for dirname in ("references", "assets", "scripts"):
            if (skill_dir / dirname).exists():
                tools.add("filesystem")
                break

        desc = description.lower()
        if any(token in desc for token in ("bash", "shell", "command")):
            tools.add("bash")
        return sorted(tools)

    def _check_promote(self, name: str) -> dict | None:
        info = self.skills[name]
        uses = info.get("usage_count", 0)
        avg = info.get("avg_score") or 0.0

        if uses >= self.PROMOTE_MIN_USES and avg >= self.PROMOTE_MIN_SCORE:
            src_dir = Path(info["path"]).parent
            dst_dir = self.base_path / "accumulated" / name
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_dir / "SKILL.md", dst_dir / "SKILL.md")
            shutil.rmtree(src_dir)

            info["tier"] = "accumulated"
            info["path"] = str(dst_dir / "SKILL.md")
            info["promoted_at"] = datetime.now().isoformat()
            self._save_index()
            return {
                "status": "promoted",
                "message": f"Skill '{name}' promoted: generated → accumulated (uses={uses}, avg={avg:.1f})",
            }
        return None

    def _check_demote(self, name: str) -> dict | None:
        info = self.skills[name]
        uses = info.get("usage_count", 0)
        avg = info.get("avg_score") or 0.0

        if uses >= self.DEMOTE_MIN_USES and avg < self.DEMOTE_MAX_SCORE:
            src_dir = Path(info["path"]).parent
            dep_dir = self.base_path / "deprecated" / name
            dep_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_dir / "SKILL.md", dep_dir / "SKILL.md")
            shutil.rmtree(src_dir)

            del self.skills[name]
            self._save_index()
            return {
                "status": "deprecated",
                "message": f"Skill '{name}' deprecated (uses={uses}, avg={avg:.1f})",
            }
        return None
