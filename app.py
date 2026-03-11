"""
app.py — AutoCrew Flask 应用入口
启动方式: python app.py
"""

import os
from dotenv import load_dotenv
from flask import Flask, send_from_directory

from api_client import ClaudeClient
from workspace import Workspace
from orchestrator import Orchestrator
from skills_registry import SkillsRegistry
from skill_synthesizer import SkillSynthesizer
from skill_importer import SkillImporter
from web_search_tool import WebSearchTool
from routes import api, init_routes
from persistence import load_session, load_workspace

# 加载 .env 文件
load_dotenv()


def _restore_results(orchestrator):
    """
    服务重启后，从 workspace 文件恢复 orchestrator.results。
    这样 generate_draft() 不需要重新执行就能整合产出。
    """
    if not orchestrator.crew_plan:
        return
    for agent in orchestrator.crew_plan.get("agents", []):
        agent_id = agent["id"]
        output_path = agent.get("output_path", f"/workspace/agents/{agent_id}/output.md")
        content = orchestrator.workspace.read(output_path)
        if content:
            orchestrator.results[agent_id] = {
                "agent_id": agent_id,
                "status": "success",
                "output": content,
                "output_path": output_path,
            }


def create_app():
    app = Flask(__name__, static_folder="static", static_url_path="/static")

    # 初始化核心组件
    base_url = os.environ.get("API_BASE_URL", "")
    model = os.environ.get("MODEL_NAME", "")
    api_key = os.environ.get("API_KEY", "")

    if not base_url:
        print("⚠️  警告: API_BASE_URL 未设置。")
        print("   请复制 .env.example 为 .env 并填入你的 API 配置。")
        print("   示例:")
        print("     API_BASE_URL=https://api.openai.com/v1")
        print("     MODEL_NAME=gpt-4o")
        print("     API_KEY=sk-xxx")

    client = ClaudeClient(base_url=base_url, model=model, api_key=api_key)
    workspace = Workspace()
    registry = SkillsRegistry(base_path="skills")

    # 导入 skills-main 下载的官方 skills（仅首次，已存在的跳过）
    n = registry.import_from_directory("skills-main/skills", tier="builtin")
    if n:
        print(f"✅ 从 skills-main 导入了 {n} 个新 Skill")

    synthesizer = SkillSynthesizer(client, registry)
    search_tool = WebSearchTool()
    orchestrator = Orchestrator(
        client, workspace, registry=registry, synthesizer=synthesizer, search_tool=search_tool
    )
    importer = SkillImporter(registry)

    # 从磁盘恢复会话状态（服务重启后继续上次进度）
    session = load_session()
    restored = load_workspace(workspace)

    # 如果恢复了历史会话，同步编排器状态
    if session.get("crew_plan"):
        orchestrator.crew_plan = session["crew_plan"]
        # 尝试从 workspace 文件恢复 results（供 generate_draft 使用）
        _restore_results(orchestrator)

    if session.get("draft"):
        orchestrator.draft = session["draft"]

    if restored and session.get("status") not in ("idle",):
        print(f"[恢复] {session['status']}")

    # 注入依赖到路由
    init_routes(orchestrator, session, importer=importer)

    # 注册蓝图
    app.register_blueprint(api)

    # 首页路由
    @app.route("/")
    def index():
        return send_from_directory("static", "index.html")

    return app


if __name__ == "__main__":
    app = create_app()
    model = os.environ.get("MODEL_NAME", "未设置")
    debug_enabled = os.environ.get("FLASK_DEBUG", "1") != "0"
    use_reloader = os.environ.get("FLASK_USE_RELOADER", "0") == "1"
    print(f"AutoCrew: http://localhost:5000 | model={model}")
    app.run(debug=debug_enabled, use_reloader=use_reloader, port=5000, threaded=True)
