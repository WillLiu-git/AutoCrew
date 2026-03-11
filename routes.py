"""
routes.py — Flask API 路由
处理所有 HTTP 请求，连接前端和后端逻辑。
"""

import io
import imghdr
import json
import queue
import threading
import os
import re
import shutil
import subprocess
from datetime import datetime

from flask import Blueprint, request, jsonify, Response, stream_with_context
from persistence import save_session, save_workspace, clear_state
from orchestrator import LLMJSONParseError

api = Blueprint("api", __name__)

ALLOWED_EXTENSIONS = {
    "pdf", "docx", "doc", "xlsx", "xls",
    "txt", "md", "csv",
    "png", "jpg", "jpeg", "gif", "webp", "svg",
}
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "svg"}
USER_SHELL_TIMEOUT_SEC = 30
USER_SHELL_MAX_OUTPUT = 12000
USER_SHELL_MAX_COMMAND_LEN = 2000
BANNED_COMMAND_PATTERNS = [
    r"\brm\s+-rf\s+/",
    r"\bmkfs\b",
    r"\bformat\b",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bpoweroff\b",
    r"\bdd\s+if=",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
]

def _allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

def _extract_text(file) -> str:
    """从上传的文件对象中提取纯文本内容"""
    filename = file.filename or ""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    raw = file.read()

    if ext == "pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as e:
            return f"[PDF 解析失败: {e}]"

    if ext in ("docx", "doc"):
        try:
            import docx
            doc = docx.Document(io.BytesIO(raw))
            return "\n".join(p.text for p in doc.paragraphs)
        except Exception as e:
            return f"[Word 解析失败: {e}]"

    if ext in ("xlsx", "xls"):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            parts = []
            for sheet in wb.worksheets:
                parts.append(f"[Sheet: {sheet.title}]")
                for row in sheet.iter_rows(values_only=True):
                    row_str = "\t".join("" if v is None else str(v) for v in row)
                    if row_str.strip():
                        parts.append(row_str)
            return "\n".join(parts)
        except Exception as e:
            return f"[Excel 解析失败: {e}]"

    # txt / md / csv — 直接解码
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace")


def _extract_pdf_images(raw: bytes, filename: str) -> list[dict]:
    """提取 PDF 内嵌图片并保存到 static/uploads。"""
    images = []
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
    except Exception:
        return images

    safe_name = filename.replace("/", "_").replace("\\", "_").replace(" ", "_")
    abs_dir = os.path.join("static", "uploads")
    os.makedirs(abs_dir, exist_ok=True)

    for page_idx, page in enumerate(reader.pages):
        page_images = getattr(page, "images", []) or []
        for img_idx, image in enumerate(page_images):
            data = getattr(image, "data", None)
            if not data:
                continue
            detected = imghdr.what(None, data) or "png"
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            rel_name = f"{ts}_{safe_name}_p{page_idx + 1}_{img_idx + 1}.{detected}"
            rel_path = f"uploads/{rel_name}"
            abs_path = os.path.join("static", rel_path)
            try:
                with open(abs_path, "wb") as f:
                    f.write(data)
            except Exception:
                continue
            images.append({
                "page": page_idx + 1,
                "index": img_idx + 1,
                "static_path": f"/static/{rel_path}",
                "filename": rel_name,
            })
    return images


def _save_uploaded_image(file) -> dict:
    filename = file.filename or "image"
    safe_name = filename.replace("/", "_").replace("\\", "_").replace(" ", "_")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    rel_path = f"uploads/{ts}_{safe_name}"
    abs_dir = os.path.join("static", "uploads")
    os.makedirs(abs_dir, exist_ok=True)
    abs_path = os.path.join("static", rel_path)
    file.save(abs_path)

    markdown = (
        f"### 图片材料: {safe_name}\n\n"
        f"- 原始文件名: {safe_name}\n"
        f"- 可引用路径: /static/{rel_path}\n"
        f"- 在最终报告中可使用 Markdown 图片语法嵌入：\n\n"
        f"![{safe_name}](/static/{rel_path})\n"
    )
    return {
        "filename": filename,
        "static_path": f"/static/{rel_path}",
        "workspace_markdown": markdown,
    }

# 全局引用，在 app.py 中注入
_orchestrator = None
_session = None
_importer = None

# ── 执行广播状态 ──────────────────────────────────────────────────
# 用广播总线替代生成码机制：
#   - 执行过程中所有事件写入 events 日志
#   - 新 SSE 连接（刷新重连）先回放历史事件，再订阅后续事件
#   - 多标签页/多客户端天然支持
_exec = {
    "running": False,
    "events": [],           # 全量事件日志，供重连回放
    "subscribers": [],      # 当前活跃的 SSE 队列列表
    "lock": threading.Lock(),
}


def _exec_broadcast(agent_id: str, event_type: str, data: dict):
    """写入事件日志并推送给所有订阅者"""
    event = {"agent_id": agent_id, "event": event_type, "data": data}
    with _exec["lock"]:
        _exec["events"].append(event)
        dead = []
        for q in _exec["subscribers"]:
            try:
                q.put_nowait(event)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _exec["subscribers"].remove(q)


def _exec_subscribe():
    """注册一个 SSE 订阅队列，同时返回历史事件快照（供回放）"""
    q = queue.Queue(maxsize=2000)
    with _exec["lock"]:
        past = list(_exec["events"])
        _exec["subscribers"].append(q)
    return q, past


def _exec_unsubscribe(q):
    with _exec["lock"]:
        if q in _exec["subscribers"]:
            _exec["subscribers"].remove(q)


def _exec_notify_done():
    """向所有订阅者发送结束哨兵"""
    with _exec["lock"]:
        for q in _exec["subscribers"]:
            try:
                q.put_nowait(None)
            except Exception:
                pass


def _format_sse(event: dict) -> str:
    event_name = event["event"]
    payload = json.dumps(
        {"agent_id": event["agent_id"], **event["data"]},
        ensure_ascii=False,
    )
    return f"event: {event_name}\ndata: {payload}\n\n"


def _save_session():
    """持久化当前 session 到磁盘"""
    save_session(_session)


def _validate_user_shell_command(command: str) -> tuple[bool, str]:
    if not command.strip():
        return False, "命令不能为空"
    if len(command) > USER_SHELL_MAX_COMMAND_LEN:
        return False, f"命令过长（最大 {USER_SHELL_MAX_COMMAND_LEN} 字符）"

    normalized = command.lower().strip()
    for pattern in BANNED_COMMAND_PATTERNS:
        if re.search(pattern, normalized):
            return False, "命令被安全策略拦截（疑似高风险破坏性命令）"
    return True, ""


def _run_user_shell_command(command: str) -> dict:
    bash_bin = shutil.which("bash")
    ps_bin = shutil.which("pwsh") or shutil.which("powershell")
    shell_candidates = []
    if bash_bin and "windowsapps" not in bash_bin.lower():
        shell_candidates.append(("bash", [bash_bin, "-lc", command]))
    if ps_bin:
        shell_candidates.append(("powershell", [ps_bin, "-NoProfile", "-Command", command]))
    if not shell_candidates:
        raise RuntimeError("未找到可用的 bash/powershell 可执行程序")

    completed = None
    shell_name = shell_candidates[0][0]
    timeout_hit = False
    for name, exec_cmd in shell_candidates:
        shell_name = name
        try:
            completed = subprocess.run(
                exec_cmd,
                cwd=os.getcwd(),
                capture_output=True,
                text=True,
                timeout=USER_SHELL_TIMEOUT_SEC,
                check=False,
            )
            break
        except subprocess.TimeoutExpired:
            timeout_hit = True
            break
        except OSError:
            completed = None
            continue

    if timeout_hit:
        return {
            "ok": False,
            "shell": shell_name,
            "command": command,
            "exit_code": None,
            "stdout": "",
            "stderr": f"命令执行超时（>{USER_SHELL_TIMEOUT_SEC}s）",
            "timed_out": True,
        }
    if completed is None:
        raise RuntimeError("命令执行器不可用（bash/powershell 启动失败）")

    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    return {
        "ok": completed.returncode == 0,
        "shell": shell_name,
        "command": command,
        "exit_code": completed.returncode,
        "stdout": stdout[:USER_SHELL_MAX_OUTPUT],
        "stderr": stderr[:USER_SHELL_MAX_OUTPUT],
        "timed_out": False,
    }


def _append_shell_history(command: str, result: dict):
    path = "/workspace/briefing/user_shell_commands.md"
    existing = _orchestrator.workspace.read(path) or ""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    block = (
        f"## {ts}\n"
        f"- shell: `{result.get('shell', '')}`\n"
        f"- command: `{command}`\n"
        f"- exit_code: {result.get('exit_code')}\n\n"
        f"### stdout\n\n```\n{result.get('stdout', '')}\n```\n\n"
        f"### stderr\n\n```\n{result.get('stderr', '')}\n```\n"
    )
    _orchestrator.workspace.write(path, (existing + "\n\n" + block).strip(), author="user")


def init_routes(orchestrator, session, importer=None):
    """注入依赖"""
    global _orchestrator, _session, _importer
    _orchestrator = orchestrator
    _session = session
    _importer = importer


# ============================================================
# 阶段 1：项目输入
# ============================================================

@api.route("/api/upload", methods=["POST"])
def upload_materials():
    """上传参考材料（文本或图片），文本提取后入库，图片保留可引用路径。"""
    files = request.files.getlist("files")
    if not files or all(f.filename == "" for f in files):
        return jsonify({"error": "未选择文件"}), 400

    results = []
    for file in files:
        if not _allowed_file(file.filename):
            results.append({"filename": file.filename, "status": "error",
                             "error": "不支持的文件类型"})
            continue
        ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
        safe_name = file.filename.replace("/", "_").replace("\\", "_")

        if ext in IMAGE_EXTENSIONS:
            image_info = _save_uploaded_image(file)
            path = f"/workspace/briefing/materials/{safe_name}.image.md"
            _orchestrator.workspace.write(path, image_info["workspace_markdown"], author="user")
            results.append({
                "filename": file.filename,
                "status": "ok",
                "path": path,
                "chars": len(image_info["workspace_markdown"]),
                "kind": "image",
                "static_path": image_info["static_path"],
            })
            continue

        text = _extract_text(file)
        path = f"/workspace/briefing/materials/{safe_name}.txt"
        _orchestrator.workspace.write(path, text, author="user")
        if ext == "pdf":
            try:
                file.stream.seek(0)
                raw = file.read()
                extracted_images = _extract_pdf_images(raw, file.filename)
            except Exception:
                extracted_images = []
            if extracted_images:
                image_lines = [f"### 从 PDF 提取的插图: {safe_name}"]
                for item in extracted_images:
                    image_lines.append(
                        f"- 第 {item['page']} 页图片 {item['index']}: ![{item['filename']}]({item['static_path']})"
                    )
                image_md_path = f"/workspace/briefing/materials/{safe_name}.pdf_images.md"
                _orchestrator.workspace.write(
                    image_md_path,
                    "\n\n".join(image_lines),
                    author="user",
                )
        results.append({
            "filename": file.filename,
            "status": "ok",
            "path": path,
            "chars": len(text),
            "kind": "text",
        })

    return jsonify({"uploaded": results})


@api.route("/api/project", methods=["POST"])
def submit_project():
    """提交项目描述，主 Agent 分析并可能追问"""
    data = request.get_json()
    description = data.get("description", "").strip()

    if not description:
        return jsonify({"error": "项目描述不能为空"}), 400

    _session["project_brief"] = description
    _session["status"] = "planning"

    try:
        crew_plan = _orchestrator.analyze_and_plan(description)
    except Exception as e:
        return jsonify({"error": f"规划失败: {str(e)}"}), 500

    # 检查是否有追问
    questions = crew_plan.get("task_analysis", {}).get("questions_for_user", [])

    if questions:
        _session["status"] = "questioning"
        _session["crew_plan"] = crew_plan
        _save_session()
        return jsonify({
            "status": "questions",
            "questions": questions,
            "task_analysis": crew_plan.get("task_analysis", {}),
        })

    _session["status"] = "plan_review"
    _session["crew_plan"] = crew_plan
    _save_session()
    return jsonify({
        "status": "plan_ready",
        "crew_plan": crew_plan,
    })


@api.route("/api/project/supplement", methods=["POST"])
def supplement_project():
    """用户回答追问后，重新规划"""
    data = request.get_json()
    answers = data.get("answers", {})

    original = _session.get("project_brief", "")

    try:
        crew_plan = _orchestrator.supplement_and_replan(original, answers)
    except Exception as e:
        return jsonify({"error": f"重新规划失败: {str(e)}"}), 500

    _session["status"] = "plan_review"
    _session["crew_plan"] = crew_plan
    _save_session()
    return jsonify({
        "status": "plan_ready",
        "crew_plan": crew_plan,
    })


# ============================================================
# 阶段 2：团队规划
# ============================================================

@api.route("/api/plan", methods=["GET"])
def get_plan():
    """获取当前团队规划"""
    if not _session.get("crew_plan"):
        return jsonify({"error": "暂无规划"}), 404

    return jsonify({"crew_plan": _session["crew_plan"]})


@api.route("/api/plan/modify", methods=["POST"])
def modify_plan():
    """修改团队规划"""
    data = request.get_json()

    try:
        updated_plan = _orchestrator.update_plan(data)
    except Exception as e:
        return jsonify({"error": f"修改失败: {str(e)}"}), 500

    _session["crew_plan"] = updated_plan
    return jsonify({"crew_plan": updated_plan})


@api.route("/api/plan/confirm", methods=["POST"])
def confirm_plan():
    """确认团队规划，准备执行"""
    _session["status"] = "plan_confirmed"
    _save_session()
    return jsonify({"status": "plan_confirmed"})


# ============================================================
# 阶段 3：执行
# ============================================================

@api.route("/api/execute/stream")
def execute_stream():
    """
    SSE 流式推送执行进度。

    支持刷新重连：
    - 若执行正在进行，新连接先回放所有历史事件，再订阅后续事件
    - 若执行已结束，回放历史事件后立即结束流
    - 若是首次连接且计划已确认，启动新执行
    """
    already_running = _exec["running"]

    # 订阅（同时拿历史事件快照）
    event_queue, past_events = _exec_subscribe()

    if not already_running:
        # 防止重复启动：只有计划已确认或中断后才允许新执行
        if _session.get("status") not in ("plan_confirmed", "interrupted"):
            _exec_unsubscribe(event_queue)
            # 执行已完成（重启后 events 为空）：推一个虚拟完成事件让前端感知
            if _session.get("status") in ("executed", "draft_review", "done"):
                def _fake_complete():
                    yield _format_sse({"agent_id": "system", "event": "all_complete", "data": {}})
                return Response(stream_with_context(_fake_complete()),
                                mimetype="text/event-stream",
                                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            # 如果已有历史事件（执行已完成），允许只回放
            if past_events:
                pass  # 继续走回放逻辑
            else:
                return jsonify({"error": "没有待执行的计划"}), 400

        if _session.get("status") in ("plan_confirmed", "interrupted"):
            # 清空上一次的事件日志，开始新执行
            with _exec["lock"]:
                _exec["events"] = []
                past_events = []  # 新执行，无历史
            _exec["running"] = True
            _session["status"] = "executing"
            _save_session()

            def run_execution():
                try:
                    _orchestrator.execute(on_progress=_exec_broadcast)
                    _session["status"] = "executed"
                    _save_session()
                    save_workspace(_orchestrator.workspace)
                except LLMJSONParseError as e:
                    _exec_broadcast("system", "error_event", {
                        "error": str(e),
                        "source": e.source,
                        "raw_response": e.raw_response,
                    })
                    _exec_broadcast("system", "exec_error", {
                        "error": str(e),
                        "source": e.source,
                        "raw_response": e.raw_response,
                    })
                    _session["status"] = "exec_error"
                    _save_session()
                except Exception as e:
                    _exec_broadcast("system", "exec_error", {"error": str(e)})
                    _session["status"] = "exec_error"
                    _save_session()
                finally:
                    _exec["running"] = False
                    _exec_notify_done()

            threading.Thread(target=run_execution, daemon=True).start()

    def generate():
        # 1. 回放历史事件（重连时让客户端追上进度）
        for event in past_events:
            yield _format_sse(event)

        # 2. 如果执行已结束且无新事件可等，直接关闭
        if not _exec["running"] and not past_events:
            _exec_unsubscribe(event_queue)
            return

        if not _exec["running"]:
            # 执行已在回放期间结束
            _exec_unsubscribe(event_queue)
            return

        # 3. 等待并推送后续事件
        while True:
            try:
                item = event_queue.get(timeout=30)
            except queue.Empty:
                yield "event: heartbeat\ndata: {}\n\n"
                # 超时检查：若执行已结束则退出
                if not _exec["running"]:
                    break
                continue

            if item is None:  # 结束哨兵
                break

            yield _format_sse(item)

        _exec_unsubscribe(event_queue)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@api.route("/api/execute/feedback", methods=["POST"])
def execution_feedback():
    """执行过程中用户插入反馈"""
    data = request.get_json()
    feedback = data.get("feedback", "")
    agent_id = data.get("agent_id", "")

    # 写入工作空间，Agent 下次读取时可以看到
    _orchestrator.workspace.write(
        f"/workspace/briefing/user_feedback_{agent_id}.md",
        feedback,
        author="user"
    )

    return jsonify({"status": "noted"})


@api.route("/api/execute/bash", methods=["POST"])
def execute_bash_command():
    """
    在执行阶段允许用户从聊天输入框触发 shell 命令：
    前端约定：输入 /bash <command> 后调用该接口。
    """
    data = request.get_json() or {}
    command = (data.get("command") or "").strip()

    allowed, reason = _validate_user_shell_command(command)
    if not allowed:
        return jsonify({"error": reason}), 400

    try:
        result = _run_user_shell_command(command)
        _append_shell_history(command, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": f"命令执行失败: {str(e)}"}), 500


@api.route("/api/execute/upload", methods=["POST"])
def upload_material():
    """用户上传补充材料（文本形式）"""
    data = request.get_json()
    content = data.get("content", "")
    filename = data.get("filename", "supplement.md")

    path = f"/workspace/briefing/{filename}"
    _orchestrator.workspace.write(path, content, author="user")

    return jsonify({"path": path, "status": "uploaded"})


# ============================================================
# 阶段 4：草稿审阅
# ============================================================

@api.route("/api/draft", methods=["GET"])
def get_draft():
    """获取草稿（如果已有缓存直接返回，避免刷新后重复调用 API）"""
    if _session.get("status") == "executing":
        return jsonify({"error": "执行尚未完成"}), 400

    # 已有草稿（本次运行生成过，或重启后从 session 恢复），直接返回
    if _orchestrator.draft:
        return jsonify({"draft": _orchestrator.draft})

    try:
        draft = _orchestrator.generate_draft()
    except Exception as e:
        return jsonify({"error": f"生成草稿失败: {str(e)}"}), 500

    _session["status"] = "draft_review"
    _session["draft"] = draft
    _save_session()
    save_workspace(_orchestrator.workspace)
    return jsonify({"draft": draft})


@api.route("/api/draft/feedback", methods=["POST"])
def draft_feedback():
    """对草稿某章节提交反馈"""
    data = request.get_json()
    section_id = data.get("section_id", "")
    action = data.get("action", "feedback")  # approve|feedback|rewrite
    comment = data.get("comment", "")
    materials = data.get("materials", "")

    if action == "approve":
        return jsonify({"status": "approved", "section_id": section_id})

    if action == "rewrite":
        comment = "请完全重写这个章节。" + (f" 要求：{comment}" if comment else "")

    try:
        revised = _orchestrator.revise_section(section_id, comment, materials or None)
    except Exception as e:
        return jsonify({"error": f"修改失败: {str(e)}"}), 500

    return jsonify({"revised_section": revised})


# ============================================================
# 阶段 5：终稿
# ============================================================

@api.route("/api/finalize", methods=["POST"])
def finalize():
    """生成终稿"""
    try:
        final = _orchestrator.finalize()
    except Exception as e:
        return jsonify({"error": f"终稿生成失败: {str(e)}"}), 500

    _session["status"] = "done"
    _session["final"] = final
    _save_session()
    save_workspace(_orchestrator.workspace)
    return jsonify({"final_document": final})


# ============================================================
# 工作空间
# ============================================================

@api.route("/api/workspace/files", methods=["GET"])
def workspace_files():
    """列出工作空间文件"""
    directory = request.args.get("dir", "/")
    files = _orchestrator.workspace.list_files(directory)
    return jsonify({"files": files})


@api.route("/api/workspace/file", methods=["GET"])
def workspace_file():
    """读取工作空间某个文件"""
    path = request.args.get("path", "")
    content = _orchestrator.workspace.read(path)
    if content is None:
        return jsonify({"error": "文件不存在"}), 404

    meta = _orchestrator.workspace.metadata.get(
        _orchestrator.workspace._normalize_path(path), {}
    )
    return jsonify({"path": path, "content": content, "metadata": meta})


@api.route("/api/workspace/log", methods=["GET"])
def workspace_log():
    """获取工作空间操作日志"""
    agent_id = request.args.get("agent_id")
    logs = _orchestrator.workspace.get_log(agent_id)
    return jsonify({"logs": logs})


# ============================================================
# 状态
# ============================================================

@api.route("/api/skills", methods=["GET"])
def list_skills():
    """列出 Skills 库（可按层级过滤：?tier=builtin|accumulated|generated）"""
    tier = request.args.get("tier")
    tag = request.args.get("tag")
    enabled_only = request.args.get("enabled_only", "true").lower() != "false"
    registry = getattr(_orchestrator, "registry", None)
    if not registry:
        return jsonify({"skills": [], "note": "Skills registry not initialized"})
    skills = registry.get_catalog(tier=tier, enabled_only=enabled_only, tag=tag)
    counts = {t: sum(1 for s in skills if s["tier"] == t) for t in ["builtin", "accumulated", "generated"]}
    return jsonify({"skills": skills, "counts": counts})


@api.route("/api/skills/<name>/enabled", methods=["POST"])
def set_skill_enabled(name: str):
    registry = getattr(_orchestrator, "registry", None)
    if not registry:
        return jsonify({"error": "Skills registry not initialized"}), 500

    data = request.get_json() or {}
    result = registry.set_enabled(name, bool(data.get("enabled", True)))
    status = 200 if result.get("status") == "ok" else 404
    return jsonify(result), status


# ============================================================
# Marketplace（agentskills.in 集成）
# ============================================================

@api.route("/api/marketplace/search", methods=["GET"])
def marketplace_search():
    """搜索 agentskills.in 市场：?q=关键词&limit=10&offset=0"""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "请输入搜索关键词 ?q=..."}), 400
    if not _importer:
        return jsonify({"error": "Marketplace 未初始化"}), 500

    try:
        limit = min(int(request.args.get("limit", 10)), 50)
        offset = int(request.args.get("offset", 0))
        result = _importer.search(q, limit=limit, offset=offset)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": f"搜索失败: {str(e)}"}), 500


@api.route("/api/marketplace/import", methods=["POST"])
def marketplace_import():
    """
    导入一个 skill 到 generated 层。
    Body: { name, repoFullName, path, scopedName(可选) }
    """
    if not _importer:
        return jsonify({"error": "Marketplace 未初始化"}), 500

    data = request.get_json()
    if not data:
        return jsonify({"error": "请提供 skill 数据"}), 400

    result = _importer.import_skill(data)
    status_code = 200 if result["status"] in ("ok", "exists") else 400
    return jsonify(result), status_code


@api.route("/api/conversation", methods=["GET"])
def get_conversation():
    """获取本次执行的完整对话记录（Commander + 各 Agent 的交流历史）"""
    thread = getattr(_orchestrator, "_conversation_thread", None)
    if not thread:
        return jsonify({"messages": [], "note": "尚未执行或执行未产生对话记录"})

    messages = [
        {
            "id": m.msg_id,
            "sender": m.sender,
            "to": m.to,
            "type": m.msg_type,
            "content": m.content,
            "timestamp": m.timestamp,
        }
        for m in thread.messages
    ]
    return jsonify({
        "messages": messages,
        "total": len(messages),
        "participants": thread.get_participants(),
        "agent_turns": thread.count_agent_turns(),
    })


@api.route("/api/status", methods=["GET"])
def get_status():
    """获取当前会话状态（前端刷新后调用此接口恢复 UI）"""
    return jsonify({
        "status": _session.get("status", "idle"),
        "has_plan": _session.get("crew_plan") is not None,
        "has_draft": _session.get("draft") is not None,
        "has_final": _session.get("final") is not None,
        "is_executing": _exec["running"],       # 是否有执行正在进行（可重连）
        "exec_event_count": len(_exec["events"]),  # 已产生的事件数（供前端判断是否有内容可回放）
        "workspace": _orchestrator.workspace.to_dict() if _orchestrator else None,
    })


@api.route("/api/reset", methods=["POST"])
def reset_session():
    """重置会话，开始新项目（清除持久化文件）"""
    if _exec["running"]:
        return jsonify({"error": "执行正在进行中，请等待完成后再重置"}), 400

    _session.clear()
    _session.update({
        "status": "idle",
        "project_brief": None,
        "crew_plan": None,
        "draft": None,
        "final": None,
    })

    # 重置编排器状态
    _orchestrator.crew_plan = None
    _orchestrator.results = {}
    _orchestrator.draft = None
    _orchestrator._conversation_thread = None
    _orchestrator._completed_steps = set()
    _orchestrator._supervised_agents = set()
    from workspace import Workspace
    _orchestrator.workspace.__init__()
    _orchestrator.agent_executor.workspace = _orchestrator.workspace

    # 清除广播历史
    with _exec["lock"]:
        _exec["events"] = []

    clear_state()
    return jsonify({"status": "idle", "message": "已重置，可以开始新项目"})
