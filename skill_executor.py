import json
import shlex
import subprocess
import sys
from pathlib import Path


class SkillExecutionError(RuntimeError):
    """受控 skill action 执行失败。"""


class SkillExecutor:
    """按 manifest 执行 skill actions，避免让模型自由拼接 shell。"""

    TEXT_EXTENSIONS = {".md", ".txt", ".json", ".csv", ".html", ".xml", ".yaml", ".yml"}

    def __init__(self, registry, workspace=None, workspace_root: str = "e:\\AutoCrew"):
        self.registry = registry
        self.workspace = workspace
        self.workspace_root = Path(workspace_root).resolve()
        self.runtime_root = self.workspace_root / ".skill_runtime"
        self.runtime_root.mkdir(parents=True, exist_ok=True)

    def list_actions(self, skill_names: list[str]) -> dict[str, dict]:
        return self.registry.get_skill_actions(skill_names)

    def run(self, skill_name: str, action_name: str, args: dict | None = None) -> dict:
        args = args or {}
        manifest = self.registry.get_skill_manifest(skill_name)
        if not manifest:
            raise SkillExecutionError(f"Skill '{skill_name}' 没有可执行 manifest")

        actions = manifest.get("actions") or {}
        action = actions.get(action_name)
        if not action:
            raise SkillExecutionError(f"Skill '{skill_name}' 不支持 action '{action_name}'")

        command = self._build_command(skill_name, action, args)
        cwd = self._resolve_cwd(skill_name, action)
        timeout = int(action.get("timeout_sec", 120)) * 1000

        try:
            completed = subprocess.run(
                command,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout / 1000,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise SkillExecutionError(
                f"Skill '{skill_name}' action '{action_name}' 超时（{action.get('timeout_sec', 120)}s）"
            ) from e
        except FileNotFoundError as e:
            raise SkillExecutionError(
                f"Skill '{skill_name}' action '{action_name}' 找不到可执行程序: {e}"
            ) from e

        result = {
            "skill_name": skill_name,
            "action_name": action_name,
            "command": self._redact_command(command),
            "cwd": str(cwd),
            "exit_code": completed.returncode,
            "stdout": (completed.stdout or "").strip()[:4000],
            "stderr": (completed.stderr or "").strip()[:4000],
        }

        output_keys = action.get("output_keys", [])
        outputs = {}
        for key in output_keys:
            value = args.get(key)
            if value:
                outputs[key] = value
        if outputs:
            result["outputs"] = outputs

        if completed.returncode != 0:
            raise SkillExecutionError(self._format_failure(result))

        self._sync_outputs(action, args)
        return result

    def _build_command(self, skill_name: str, action: dict, args: dict) -> list[str]:
        required = action.get("required_args", [])
        missing = [name for name in required if not args.get(name)]
        if missing:
            raise SkillExecutionError(f"缺少参数: {', '.join(missing)}")

        skill_dir = self.registry.get_skill_dir(skill_name)
        if not skill_dir:
            raise SkillExecutionError(f"Skill '{skill_name}' 目录不存在")

        script_path = None
        if action.get("script"):
            script_path = self._resolve_script_path(skill_name, action["script"])

        command = []
        interpreter = action.get("interpreter", "python")
        if interpreter == "python":
            command.append(sys.executable)
        elif interpreter:
            command.append(interpreter)

        if script_path:
            command.append(str(script_path))

        for token in action.get("args_template", []):
            command.append(self._expand_token(token, args))

        return command

    def _resolve_cwd(self, skill_name: str, action: dict) -> Path:
        skill_dir = self.registry.get_skill_dir(skill_name)
        if not skill_dir:
            raise SkillExecutionError(f"Skill '{skill_name}' 目录不存在")

        cwd = action.get("cwd", ".")
        resolved = (skill_dir / cwd).resolve()
        if not resolved.exists():
            raise SkillExecutionError(f"Skill 工作目录不存在: {resolved}")
        return resolved

    def _resolve_script_path(self, skill_name: str, script_rel: str) -> Path:
        skill_dir = self.registry.get_skill_dir(skill_name)
        if not skill_dir:
            raise SkillExecutionError(f"Skill '{skill_name}' 目录不存在")

        local_candidate = (skill_dir / script_rel).resolve()
        if local_candidate.exists():
            return local_candidate

        fallback_candidate = (Path("skills-main") / "skills" / skill_name / script_rel).resolve()
        if fallback_candidate.exists():
            return fallback_candidate

        raise SkillExecutionError(f"Skill 脚本不存在: {script_rel}")

    def _expand_token(self, token: str, args: dict) -> str:
        if not isinstance(token, str):
            return str(token)

        if token.startswith("{") and token.endswith("}"):
            key = token[1:-1]
            if key not in args:
                raise SkillExecutionError(f"缺少参数: {key}")
            return self._normalize_path_or_text(args[key])

        return token

    def _normalize_path_or_text(self, value) -> str:
        text = str(value)
        if text.startswith("/workspace/"):
            return str(self._materialize_workspace_path(text))
        return text

    def _materialize_workspace_path(self, virtual_path: str) -> Path:
        relative = Path(virtual_path.lstrip("/"))
        actual_path = (self.runtime_root / relative).resolve()
        actual_path.parent.mkdir(parents=True, exist_ok=True)

        if self.workspace:
            content = self.workspace.read(virtual_path)
            if content is not None and not actual_path.exists():
                actual_path.write_text(content, encoding="utf-8")

        return actual_path

    def _sync_outputs(self, action: dict, args: dict) -> None:
        if not self.workspace:
            return

        for key in action.get("output_keys", []):
            virtual_path = args.get(key)
            if not isinstance(virtual_path, str) or not virtual_path.startswith("/workspace/"):
                continue

            actual_path = self._materialize_workspace_path(virtual_path)
            if not actual_path.exists():
                continue

            if actual_path.suffix.lower() in self.TEXT_EXTENSIONS:
                content = actual_path.read_text(encoding="utf-8", errors="replace")
            else:
                content = f"[binary artifact created at {actual_path}]"

            self.workspace.write(virtual_path, content, author="skill_executor")

    def _redact_command(self, command: list[str]) -> str:
        return " ".join(shlex.quote(part) for part in command)

    def _format_failure(self, result: dict) -> str:
        parts = [
            f"Skill action 执行失败: {result['skill_name']}.{result['action_name']}",
            f"exit_code={result['exit_code']}",
        ]
        if result.get("stderr"):
            parts.append(f"stderr: {result['stderr']}")
        if result.get("stdout"):
            parts.append(f"stdout: {result['stdout']}")
        return "\n".join(parts)
