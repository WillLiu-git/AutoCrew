# AutoCrew

> 还在为搭建 Multi-Agent 系统头疼？**AutoCrew** —— 你的专属 AI 军团指挥官，开箱即用，越用越聪明。

AutoCrew 是一个任务驱动的 Multi-Agent 编排系统。你只需描述目标，它自动组建团队、分配任务、联网调研、相互审查、自我进化——交出一份真正可用的成果。

---

## 它能做什么

- **自动组队** — 主 Agent 分析任务，按需组建 2-6 人专家团队，每人职责精准
- **联网调研** — Agent 在执行中实时搜索市场数据、行业报告、竞品信息，消灭幻觉
- **质量审查** — 主 Agent 扮演"领导"角色，审查每位成员的产出，不合格直接打回返工
- **Skills 自进化** — 系统从每次任务中学习，提炼方法论沉淀为 Skill，越用越专业
- **市场接入** — 一键从 agentskills.in 搜索并导入 5000+ 社区 Skills

---

## 工作流程

```
你描述任务目标
        │
        ▼
┌─────────────────────────────────┐
│         主 Agent（指挥官）        │
│  ① 联网调研行业背景               │
│  ② 分析任务，组建专家团队          │
│  ③ 分配工具、权限、Skills          │
└───────────────┬─────────────────┘
                │
        ┌───────┴────────┐
        ▼                ▼
  ┌──────────┐    ┌─────────────┐
  │ 市场调研  │    │  竞品分析    │  ← 并行执行，各自联网搜索
  │  Agent   │    │   Agent     │
  └──────────┘    └─────────────┘
        │                │
        └───────┬─────────┘
                ▼
┌─────────────────────────────────┐
│        主 Agent 质量审查          │
│  得分 ≥ 7  →  通过               │
│  得分 < 7  →  打回返工（最多2次）  │
└───────────────┬─────────────────┘
                ▼
        整合产出 → 草稿 → 用户审阅 → 终稿
                │
                ▼
┌─────────────────────────────────┐
│          Skills 自进化            │
│  优质产出 → 提炼方法论 → 新 Skill  │
│  高频 Skill → 晋升为核心资产        │
│  低分 Skill → 自动淘汰             │
└─────────────────────────────────┘
```

---

## Skills 三级体系

Skills 是 AutoCrew 的核心竞争力——系统持续积累专业能力，第一次用和第一百次用，体验完全不同。

```
skills/
├── builtin/       内置精品（只读，保证底线质量）
├── accumulated/   经验证的核心资产（使用 ≥3 次且均分 ≥7.0 自动晋升）
├── generated/     试用期（任务中自动生成，等待验证）
└── deprecated/    已淘汰（均分 <5.5 且使用 ≥5 次自动下线）
```

---

## 快速开始

**1. 安装依赖**

```bash
pip install -r requirements.txt
```

**2. 配置环境**

```bash
cp .env.example .env
```

编辑 `.env`，填入你的配置：

```env
# 支持任何 OpenAI 兼容 API
API_BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-4o
API_KEY=sk-your-key-here

# 联网搜索（二选一，不填也能用）
TAVILY_API_KEY=tvly-your-key       # 国际，推荐
BOCHA_API_KEY=your-bocha-key       # 国内博查
```

**3. 启动**

```bash
python app.py
```

访问 `http://localhost:5000`，描述你的任务，剩下的交给 AutoCrew。

---

## 联网搜索

| 提供商 | 模式 | 适用场景 |
|--------|------|---------|
| Tavily | `basic` | 通用搜索，速度快，省费用 |
| Tavily | `advanced` | 深度内容抓取，更精准 |
| 博查 | `websearch` | 中文网页搜索 |
| 博查 | `aisearch` | AI 增强摘要，直接返回答案 |

两个都配置时 Tavily 优先。不配置时系统正常运行，仅依赖模型自身知识。

---

## 从市场导入 Skills

AutoCrew 已接入 [agentskills.in](https://www.agentskills.in) 市场（5000+ 社区 Skills，免费无需 Key）：

```bash
# 搜索 Skills
GET /api/marketplace/search?q=market-research&limit=10

# 导入一个 Skill（自动安全扫描，进入 generated 层接受质量验证）
POST /api/marketplace/import
{"name": "email-drafter", "repoFullName": "...", "path": "..."}
```

所有导入的 Skills 经过自动安全扫描，拦截 prompt injection、数据外泄等危险模式。

---

## API 速查

| 端点 | 说明 |
|------|------|
| `POST /api/project` | 提交任务描述，触发规划 |
| `GET /api/execute/stream` | SSE 流式推送执行进度 |
| `GET /api/draft` | 获取草稿 |
| `POST /api/finalize` | 生成终稿 |
| `GET /api/skills` | 查看本地 Skills 库 |
| `GET /api/marketplace/search` | 搜索市场 Skills |
| `POST /api/marketplace/import` | 导入市场 Skills |

---

## 技术栈

- **后端**：Python / Flask
- **LLM**：支持所有 OpenAI 兼容 API（OpenAI、DeepSeek、硅基流动、Ollama 等）
- **联网搜索**：Tavily / 博查 Bocha
- **Skills 市场**：agentskills.in

---

## License

MIT
