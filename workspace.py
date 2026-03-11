"""
workspace.py — 内存工作空间
所有 Agent 的共享文件系统，也是人类上传材料的入口。
"""

import fnmatch
from datetime import datetime


class Workspace:
    """内存文件系统，模拟 Agent 的共享工作空间"""

    def __init__(self):
        self.files = {}       # path -> content
        self.metadata = {}    # path -> {author, timestamp, type, size}
        self.logs = []        # [{timestamp, agent_id, action, path, detail}]

    def write(self, path: str, content: str, author: str = "system") -> None:
        """写入文件，记录元数据和日志"""
        path = self._normalize_path(path)
        is_new = path not in self.files
        self.files[path] = content
        self.metadata[path] = {
            "author": author,
            "timestamp": datetime.now().isoformat(),
            "type": self._guess_type(path),
            "size": len(content),
        }
        self._log(author, "create" if is_new else "update", path)

    def read(self, path: str) -> str:
        """读取文件内容，不存在则返回 None"""
        path = self._normalize_path(path)
        return self.files.get(path)

    def read_section(self, path: str, section_hint: str) -> str:
        """
        读取文件的特定部分。
        通过 Markdown 标题定位：找到包含 section_hint 的标题，
        返回该标题到下一个同级标题之间的内容。
        如果找不到匹配的 section，返回全文。
        """
        content = self.read(path)
        if content is None:
            return None

        lines = content.split("\n")
        section_start = None
        section_level = None
        result_lines = []

        for i, line in enumerate(lines):
            # 检测 Markdown 标题
            if line.startswith("#"):
                level = len(line) - len(line.lstrip("#"))
                title = line.lstrip("#").strip()

                if section_start is not None:
                    # 遇到同级或更高级标题，结束收集
                    if level <= section_level:
                        break

                if section_hint.lower() in title.lower():
                    section_start = i
                    section_level = level
                    result_lines.append(line)
                    continue

            if section_start is not None:
                result_lines.append(line)

        if result_lines:
            return "\n".join(result_lines).strip()
        return content  # fallback: 返回全文

    def list_files(self, directory: str = "/") -> list:
        """列出某目录下的文件"""
        directory = self._normalize_path(directory)
        if not directory.endswith("/"):
            directory += "/"

        result = []
        for path, meta in self.metadata.items():
            if path.startswith(directory):
                result.append({
                    "path": path,
                    "author": meta["author"],
                    "timestamp": meta["timestamp"],
                    "type": meta["type"],
                    "size": meta["size"],
                })
        return sorted(result, key=lambda x: x["path"])

    def get_log(self, agent_id: str = None) -> list:
        """获取操作日志，可按 Agent 筛选"""
        if agent_id is None:
            return self.logs
        return [log for log in self.logs if log["agent_id"] == agent_id]

    def get_readable_files(self, agent_id: str, permissions: list) -> dict:
        """
        根据主 Agent 定义的权限，返回该 Agent 可读的文件内容。
        permissions 是路径模式列表，支持通配符 *
        例: ["/workspace/briefing/*", "/workspace/agents/agent_1/output.md"]
        """
        readable = {}
        for path, content in self.files.items():
            for pattern in permissions:
                pattern = self._normalize_path(pattern)
                if fnmatch.fnmatch(path, pattern):
                    readable[path] = content
                    break
        return readable

    def delete(self, path: str, author: str = "system") -> bool:
        """删除文件"""
        path = self._normalize_path(path)
        if path in self.files:
            del self.files[path]
            del self.metadata[path]
            self._log(author, "delete", path)
            return True
        return False

    def to_dict(self) -> dict:
        """序列化整个工作空间（用于 API 响应）"""
        return {
            "files": [
                {
                    "path": path,
                    "size": meta["size"],
                    "author": meta["author"],
                    "timestamp": meta["timestamp"],
                    "type": meta["type"],
                }
                for path, meta in sorted(self.metadata.items())
            ],
            "log_count": len(self.logs),
        }

    def _normalize_path(self, path: str) -> str:
        """统一路径格式"""
        if not path.startswith("/"):
            path = "/" + path
        # 去掉末尾斜杠（除了根目录）
        if path != "/" and path.endswith("/"):
            path = path.rstrip("/")
        return path

    def _guess_type(self, path: str) -> str:
        """根据扩展名猜测文件类型"""
        if path.endswith(".md"):
            return "markdown"
        elif path.endswith(".json"):
            return "json"
        elif path.endswith(".txt"):
            return "text"
        elif path.endswith(".csv"):
            return "csv"
        return "text"

    def _log(self, agent_id: str, action: str, path: str, detail: str = ""):
        """记录操作日志"""
        self.logs.append({
            "timestamp": datetime.now().isoformat(),
            "agent_id": agent_id,
            "action": action,
            "path": path,
            "detail": detail,
        })
