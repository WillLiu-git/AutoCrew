/* ============================================================
   AutoCrew — 前端逻辑
   状态管理 + API 调用 + DOM 操作 + SSE
   ============================================================ */

// ==================== 全局状态 ====================
const state = {
    phase: "input",        // input | questioning | plan_review | executing | draft_review | done
    projectBrief: "",
    questions: [],
    crewPlan: null,
    agentStatuses: {},     // agent_id -> "waiting"|"working"|"complete"|"error"
    execOutput: [],        // [{agent_id, role, content}]
    draft: null,           // {sections: [...]}
    currentSection: null,  // 当前选中的章节 id
    finalDocument: "",
    approvedSections: new Set(),
};

// ==================== 阶段切换 ====================
function setPhase(phase) {
    state.phase = phase;

    // 隐藏所有视图
    document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));

    // 显示对应视图
    const viewMap = {
        input: "view-input",
        questioning: "view-input",
        plan_review: "view-plan",
        executing: "view-execution",
        draft_review: "view-draft",
        done: "view-final",
    };
    const viewId = viewMap[phase];
    if (viewId) {
        document.getElementById(viewId).classList.add("active");
    }

    // 更新进度条
    updateProgressSteps(phase);
}

function updateProgressSteps(phase) {
    const order = ["input", "plan_review", "executing", "draft_review", "done"];
    const phaseNorm = phase === "questioning" ? "input" : phase;
    const currentIdx = order.indexOf(phaseNorm);

    document.querySelectorAll(".step").forEach(el => {
        const stepPhase = el.dataset.step;
        const stepIdx = order.indexOf(stepPhase);
        el.classList.remove("active", "completed");
        if (stepIdx < currentIdx) el.classList.add("completed");
        if (stepIdx === currentIdx) el.classList.add("active");
    });
}

// ==================== API 调用封装 ====================
async function api(endpoint, method = "GET", body = null) {
    const opts = {
        method,
        headers: { "Content-Type": "application/json" },
    };
    if (body) opts.body = JSON.stringify(body);

    const resp = await fetch(endpoint, opts);
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ error: "请求失败" }));
        throw new Error(err.error || `HTTP ${resp.status}`);
    }
    return resp.json();
}

// ==================== 文件上传 ====================
const uploadedFiles = [];  // {file, status: "pending"|"ok"|"error", filename, error?}

function handleFileSelect(event) {
    addFiles(Array.from(event.target.files));
    event.target.value = "";  // 允许重复选同一文件
}

function handleFileDrop(event) {
    event.preventDefault();
    document.getElementById("upload-zone").classList.remove("dragover");
    addFiles(Array.from(event.dataTransfer.files));
}

function addFiles(files) {
    for (const file of files) {
        if (uploadedFiles.some(f => f.filename === file.name)) continue;
        uploadedFiles.push({ file, status: "pending", filename: file.name });
    }
    renderFileList();
    uploadPendingFiles();
}

function renderFileList() {
    const list = document.getElementById("upload-file-list");
    if (!uploadedFiles.length) {
        list.innerHTML = "";
        return;
    }
    list.innerHTML = uploadedFiles.map((f, i) => {
        const icon = f.status === "ok" ? "✅" : f.status === "error" ? "❌" : "⏳";
        const info = f.status === "ok"
            ? `<span class="upload-chars">${f.kind === "image" ? "图片已就绪" : `${(f.chars || 0).toLocaleString()} 字符`}</span>`
            : f.status === "error"
            ? `<span class="upload-error">${f.error}</span>`
            : `<span class="upload-chars">上传中...</span>`;
        return `
            <div class="upload-file-item">
                <span>${icon} ${escapeHtml(f.filename)}</span>
                <span style="display:flex;align-items:center;gap:8px">
                    ${info}
                    <button class="btn-icon upload-remove" onclick="removeFile(${i})">✕</button>
                </span>
            </div>`;
    }).join("");
}

async function uploadPendingFiles() {
    const pending = uploadedFiles.filter(f => f.status === "pending");
    if (!pending.length) return;

    const formData = new FormData();
    for (const f of pending) {
        formData.append("files", f.file);
        f.status = "uploading";
    }
    renderFileList();

    try {
        const resp = await fetch("/api/upload", { method: "POST", body: formData });
        const data = await resp.json();
        for (const result of (data.uploaded || [])) {
            const entry = uploadedFiles.find(f => f.filename === result.filename);
            if (entry) {
                entry.status = result.status === "ok" ? "ok" : "error";
                entry.chars = result.chars;
                entry.error = result.error;
                entry.kind = result.kind;
                entry.staticPath = result.static_path;
            }
        }
    } catch (e) {
        for (const f of pending) f.status = "error", f.error = "上传失败";
    }
    renderFileList();
}

function removeFile(index) {
    uploadedFiles.splice(index, 1);
    renderFileList();
}

// ==================== 阶段 1: 项目输入 ====================
async function submitProject() {
    const input = document.getElementById("project-input").value.trim();
    if (!input) return;

    state.projectBrief = input;

    // UI loading
    document.getElementById("submit-text").classList.add("hidden");
    document.getElementById("submit-loading").classList.remove("hidden");

    try {
        const data = await api("/api/project", "POST", { description: input });

        if (data.status === "questions") {
            state.questions = data.questions;
            renderQuestions(data.questions);
            setPhase("questioning");
        } else if (data.status === "plan_ready") {
            state.crewPlan = data.crew_plan;
            renderPlan(data.crew_plan);
            setPhase("plan_review");
        }
    } catch (e) {
        alert("出错了: " + e.message);
    } finally {
        document.getElementById("submit-text").classList.remove("hidden");
        document.getElementById("submit-loading").classList.add("hidden");
    }
}

function renderQuestions(questions) {
    const area = document.getElementById("questions-area");
    const list = document.getElementById("questions-list");
    area.classList.remove("hidden");

    list.innerHTML = questions.map((q, i) => `
        <div class="question-item">
            <p>${q}</p>
            <textarea id="answer-${i}" rows="2" placeholder="你的回答..."></textarea>
        </div>
    `).join("");
}

async function submitAnswers() {
    const answers = {};
    state.questions.forEach((q, i) => {
        const el = document.getElementById(`answer-${i}`);
        if (el) answers[q] = el.value.trim();
    });

    const btn = document.querySelector("#questions-area .btn-primary");
    if (btn) { btn.disabled = true; btn.textContent = "规划中..."; }

    try {
        const data = await api("/api/project/supplement", "POST", { answers });
        state.crewPlan = data.crew_plan;
        renderPlan(data.crew_plan);
        setPhase("plan_review");
    } catch (e) {
        alert("出错了: " + e.message);
        if (btn) { btn.disabled = false; btn.textContent = "提交补充信息"; }
    }
}

// ==================== 阶段 2: 团队审核 ====================
function renderPlan(plan) {
    if (!plan || plan.error) {
        alert("规划生成失败: " + (plan?.error || "未知错误"));
        return;
    }

    // 任务分析
    const analysis = plan.task_analysis || {};
    document.getElementById("task-analysis").innerHTML = `
        <h3>任务分析</h3>
        <p>${analysis.summary || ""}</p>
        <div style="margin-top: 8px;">
            ${(analysis.key_points || []).map(p => `<span class="tool-badge">${p}</span>`).join(" ")}
        </div>
    `;

    // Agent 卡片
    renderAgentsGrid(plan.agents || []);

    // 工作流
    renderWorkflow(plan.workflow || []);
}

function renderAgentsGrid(agents) {
    const grid = document.getElementById("agents-grid");
    grid.innerHTML = agents.map(a => `
        <div class="agent-card" id="card-${a.id}">
            <div class="agent-card-header">
                <span class="agent-role">${a.role}</span>
                <div class="agent-card-actions">
                    <button class="btn-icon" onclick="toggleAgentDetail('${a.id}')" title="详情">📋</button>
                    <button class="btn-icon" onclick="showEditAgent('${a.id}')" title="编辑">✏️</button>
                    <button class="btn-icon" onclick="removeAgent('${a.id}')" title="删除">🗑️</button>
                </div>
            </div>
            <p class="agent-goal">${a.goal}</p>
            <div class="agent-tools">
                ${(a.tools || []).map(t => `<span class="tool-badge">🔍 ${t}</span>`).join("")}
                ${(!a.tools || a.tools.length === 0) ? '<span class="tool-badge">📝 写作</span>' : ''}
            </div>
            ${a.depends_on && a.depends_on.length > 0 
                ? `<p class="agent-deps">依赖: ${a.depends_on.join(", ")}</p>` 
                : ""}
            <div class="agent-detail" id="detail-${a.id}">
                <pre>${a.system_prompt || "无详细指令"}</pre>
                <p style="margin-top:8px;font-size:12px;color:var(--text-muted)">
                    读取权限: ${(a.read_permissions || []).join(", ")}
                </p>
            </div>
        </div>
    `).join("");
}

function renderWorkflow(workflow) {
    const section = document.getElementById("workflow-display");
    if (!workflow.length) {
        section.innerHTML = "";
        return;
    }

    const agentMap = {};
    (state.crewPlan?.agents || []).forEach(a => agentMap[a.id] = a.role);

    section.innerHTML = `
        <h3>工作流程</h3>
        <div class="workflow-steps">
            ${workflow.map((step, i) => `
                ${i > 0 ? '<span class="wf-arrow">→</span>' : ''}
                <div class="wf-step">
                    <div class="wf-step-num">步骤 ${step.step_id}</div>
                    <div class="wf-step-agents">
                        ${step.agent_ids.map(id => agentMap[id] || id).join("<br>")}
                    </div>
                </div>
            `).join("")}
        </div>
    `;
}

function toggleAgentDetail(agentId) {
    const detail = document.getElementById(`detail-${agentId}`);
    if (detail) detail.classList.toggle("expanded");
}

function showEditAgent(agentId) {
    const agent = (state.crewPlan?.agents || []).find(a => a.id === agentId);
    if (!agent) return;

    document.getElementById("edit-agent-id").value = agentId;
    document.getElementById("edit-agent-role").value = agent.role;
    document.getElementById("edit-agent-goal").value = agent.goal;
    document.getElementById("modal-edit-agent").classList.remove("hidden");
}

function hideEditAgent() {
    document.getElementById("modal-edit-agent").classList.add("hidden");
}

async function saveAgentEdit() {
    const agentId = document.getElementById("edit-agent-id").value;
    const role = document.getElementById("edit-agent-role").value.trim();
    const goal = document.getElementById("edit-agent-goal").value.trim();

    try {
        const data = await api("/api/plan/modify", "POST", {
            action: "modify",
            agent_id: agentId,
            changes: { role, goal },
        });
        state.crewPlan = data.crew_plan;
        renderPlan(data.crew_plan);
        hideEditAgent();
    } catch (e) {
        alert("修改失败: " + e.message);
    }
}

async function removeAgent(agentId) {
    if (!confirm("确定要移除这个团队成员吗？")) return;

    try {
        const data = await api("/api/plan/modify", "POST", {
            action: "remove",
            agent_id: agentId,
        });
        state.crewPlan = data.crew_plan;
        renderPlan(data.crew_plan);
    } catch (e) {
        alert("删除失败: " + e.message);
    }
}

function showAddAgent() {
    document.getElementById("modal-add-agent").classList.remove("hidden");
}

function hideAddAgent() {
    document.getElementById("modal-add-agent").classList.add("hidden");
}

async function addAgent() {
    const desc = document.getElementById("new-agent-desc").value.trim();
    if (!desc) return;

    try {
        const data = await api("/api/plan/modify", "POST", {
            action: "add",
            details: { description: desc },
        });
        state.crewPlan = data.crew_plan;
        renderPlan(data.crew_plan);
        hideAddAgent();
        document.getElementById("new-agent-desc").value = "";
    } catch (e) {
        alert("添加失败: " + e.message);
    }
}

// ==================== 阶段 3: 执行 ====================
async function confirmPlan() {
    const btn = document.getElementById("btn-confirm-plan");
    btn.disabled = true;
    btn.textContent = "准备中...";

    try {
        await api("/api/plan/confirm", "POST", { confirmed: true });
    } catch (e) {
        alert("确认失败: " + e.message);
        btn.disabled = false;
        btn.textContent = "确认团队，开始工作";
        return;
    }

    setPhase("executing");
    initExecutionView();
    startExecution();
}

function initExecutionView() {
    const agents = state.crewPlan?.agents || [];
    state.agentStatuses = {};

    // 初始化侧边栏
    const list = document.getElementById("agent-status-list");
    list.innerHTML = agents.map(a => {
        state.agentStatuses[a.id] = "waiting";
        return `
            <div class="agent-status-item" id="status-${a.id}">
                <span class="status-dot waiting" id="dot-${a.id}"></span>
                <span>${a.role}</span>
            </div>
        `;
    }).join("");

    // 清空输出
    document.getElementById("exec-output").innerHTML = '<p class="placeholder">执行开始中...</p>';
    document.getElementById("btn-retry-exec").classList.add("hidden");
    document.getElementById("btn-gen-draft").classList.add("hidden");
}

let _evtSource = null;

function formatExecError(data) {
    const parts = [];
    if (data.error) parts.push(`❌ ${data.error}`);
    if (data.source) parts.push(`来源: ${data.source}`);
    if (data.raw_response) parts.push(`原始响应片段:\n${data.raw_response}`);
    return parts.join("\n");
}

function startExecution() {
    if (_evtSource) { _evtSource.close(); _evtSource = null; }
    const evtSource = new EventSource("/api/execute/stream");
    _evtSource = evtSource;

    evtSource.addEventListener("start", (e) => {
        const data = JSON.parse(e.data);
        updateAgentStatus(data.agent_id, "working");
        appendExecOutput(data.agent_id, data.role, "开始工作...");
    });

    evtSource.addEventListener("working", (e) => {
        const data = JSON.parse(e.data);
        appendExecOutput(data.agent_id, null, data.message);
    });

    evtSource.addEventListener("complete", (e) => {
        const data = JSON.parse(e.data);
        updateAgentStatus(data.agent_id, "complete");
        appendExecOutput(data.agent_id, null, "✅ 完成");
        if (data.output_preview) {
            appendExecOutput(data.agent_id, null, data.output_preview);
        }
    });

    evtSource.addEventListener("error_event", (e) => {
        const data = JSON.parse(e.data);
        updateAgentStatus(data.agent_id, "error");
        appendExecOutput(data.agent_id, null, formatExecError(data));
    });

    evtSource.addEventListener("exec_error", (e) => {
        const data = JSON.parse(e.data);
        evtSource.close();
        _evtSource = null;
        appendExecOutput("system", null, `\n${formatExecError(data)}`);
        document.getElementById("btn-retry-exec").classList.remove("hidden");
        document.getElementById("btn-gen-draft").classList.remove("hidden");
    });

    evtSource.addEventListener("step_start", (e) => {
        const data = JSON.parse(e.data);
        appendExecOutput("system", null, `\n--- 步骤 ${data.step_id}: ${data.description} ---\n`);
    });

    evtSource.addEventListener("step_complete", (e) => {
        const data = JSON.parse(e.data);
        appendExecOutput("system", null, `--- 步骤 ${data.step_id} 完成 ---`);
    });

    evtSource.addEventListener("reviewing", (e) => {
        const data = JSON.parse(e.data);
        updateAgentStatus(data.agent_id, "reviewing");
        appendExecOutput("system", null, `🔍 ${data.message || "主管正在审查产出..."}`);
    });

    evtSource.addEventListener("review_done", (e) => {
        const data = JSON.parse(e.data);
        const passed = data.passed;
        const score = data.score;
        const badgeClass = passed ? "passed" : "failed";
        const badgeText = passed ? `✅ 通过 ${score}/10` : `❌ 未通过 ${score}/10`;

        // 更新侧边栏状态条：通过恢复为 complete，未通过变 rework
        updateAgentStatus(data.agent_id, passed ? "complete" : "rework");

        // 在侧边栏状态项右侧显示分数徽章
        const item = document.getElementById(`status-${data.agent_id}`);
        if (item) {
            const old = item.querySelector(".review-badge");
            if (old) old.remove();
            const badge = document.createElement("span");
            badge.className = `review-badge ${badgeClass}`;
            badge.textContent = badgeText;
            item.appendChild(badge);
        }

        if (!passed && data.issues && data.issues.length) {
            appendExecOutput(data.agent_id, null,
                `⚠️ 审查问题：${data.issues.join("；")}`
            );
        }
    });

    evtSource.addEventListener("rework", (e) => {
        const data = JSON.parse(e.data);
        updateAgentStatus(data.agent_id, "working");
        appendExecOutput(data.agent_id, null,
            `🔄 第 ${data.attempt} 次返工中...`
        );
    });

    evtSource.addEventListener("all_complete", () => {
        evtSource.close();
        appendExecOutput("system", null, "\n🎉 所有任务完成！");
        document.getElementById("btn-gen-draft").classList.remove("hidden");
    });

    evtSource.onerror = () => {
        evtSource.close();
        _evtSource = null;
        appendExecOutput("system", null, "\n⚠️ 连接中断。已完成的步骤已保存，可点击「重试执行」继续。");
        document.getElementById("btn-retry-exec").classList.remove("hidden");
        document.getElementById("btn-gen-draft").classList.remove("hidden");
    };
}

function retryExecution() {
    document.getElementById("btn-retry-exec").classList.add("hidden");
    document.getElementById("btn-gen-draft").classList.add("hidden");
    appendExecOutput("system", null, "\n🔄 正在重试，已完成的步骤将跳过...");
    startExecution();
}

function updateAgentStatus(agentId, status) {
    state.agentStatuses[agentId] = status;
    const dot = document.getElementById(`dot-${agentId}`);
    const item = document.getElementById(`status-${agentId}`);
    if (dot) {
        dot.className = `status-dot ${status}`;
    }
    if (item) {
        const activeStates = ["working", "reviewing", "rework"];
        item.className = `agent-status-item ${activeStates.includes(status) ? "working" : ""}`;
    }
}

function appendExecOutput(agentId, role, content) {
    const container = document.getElementById("exec-output");
    // 清除 placeholder
    const ph = container.querySelector(".placeholder");
    if (ph) ph.remove();

    const div = document.createElement("div");
    if (role) {
        div.className = "agent-output-block";
        div.innerHTML = `<div class="agent-output-header">[${role}]</div><div>${escapeHtml(content)}</div>`;
    } else {
        div.innerHTML = escapeHtml(content);
        div.style.marginBottom = "4px";
    }
    container.appendChild(div);
    container.scrollTop = container.scrollHeight;
}

async function sendFeedback() {
    const input = document.getElementById("exec-feedback-input");
    const feedback = input.value.trim();
    if (!feedback) return;

    // 支持 OpenClaw 风格的命令输入：/bash <command>
    if (feedback.startsWith("/bash ")) {
        const command = feedback.slice(6).trim();
        if (!command) return;

        appendExecOutput("user", null, `$ ${command}`);
        try {
            const result = await api("/api/execute/bash", "POST", { command });
            appendExecOutput("shell", null, formatShellResult(result));
        } catch (e) {
            appendExecOutput("shell", null, `❌ 命令执行失败: ${e.message}`);
        } finally {
            input.value = "";
        }
        return;
    }

    try {
        await api("/api/execute/feedback", "POST", { feedback, agent_id: "general" });
        appendExecOutput("user", null, `💬 你的反馈: ${feedback}`);
        input.value = "";
    } catch (e) {
        alert("发送失败: " + e.message);
    }
}

function formatShellResult(result) {
    const lines = [];
    lines.push(`> shell: ${result.shell || "unknown"}`);
    lines.push(`> exit_code: ${result.exit_code}`);

    const stdout = (result.stdout || "").trim();
    const stderr = (result.stderr || "").trim();

    if (stdout) {
        lines.push("\n[stdout]");
        lines.push(stdout);
    }
    if (stderr) {
        lines.push("\n[stderr]");
        lines.push(stderr);
    }
    if (!stdout && !stderr) {
        lines.push("\n(无输出)");
    }
    return lines.join("\n");
}

// ==================== 阶段 4: 草稿审阅 ====================
async function generateDraft() {
    document.getElementById("btn-gen-draft").textContent = "生成中...";
    document.getElementById("btn-gen-draft").disabled = true;

    try {
        const data = await api("/api/draft");
        state.draft = data.draft;
        renderDraft(data.draft);
        setPhase("draft_review");
    } catch (e) {
        alert("生成草稿失败: " + e.message);
    } finally {
        document.getElementById("btn-gen-draft").textContent = "生成草稿";
        document.getElementById("btn-gen-draft").disabled = false;
    }
}

function renderDraft(draft) {
    if (!draft || !draft.sections) return;

    // 渲染目录
    const toc = document.getElementById("draft-toc");
    toc.innerHTML = draft.sections.map(s => `
        <div class="toc-item ${state.approvedSections.has(s.id) ? 'approved' : ''}" 
             onclick="selectSection('${s.id}')" id="toc-${s.id}">
            ${state.approvedSections.has(s.id) ? '✅ ' : ''}${s.title}
        </div>
    `).join("");

    // 默认选中第一章
    if (draft.sections.length > 0 && !state.currentSection) {
        selectSection(draft.sections[0].id);
    }
}

function selectSection(sectionId) {
    state.currentSection = sectionId;
    const section = state.draft.sections.find(s => s.id === sectionId);
    if (!section) return;

    // 更新目录高亮
    document.querySelectorAll(".toc-item").forEach(el => el.classList.remove("active"));
    const tocEl = document.getElementById(`toc-${sectionId}`);
    if (tocEl) tocEl.classList.add("active");

    // 渲染内容
    document.getElementById("draft-content").innerHTML = marked.parse(section.content || "");

    // 渲染操作面板
    const agentMap = {};
    (state.crewPlan?.agents || []).forEach(a => agentMap[a.id] = a.role);

    const sourceAgents = (section.source_agents || []).map(id => agentMap[id] || id).join(", ");

    document.getElementById("draft-action-panel").innerHTML = `
        <div class="source-info">来源: ${sourceAgents || "整合生成"}</div>
        <div class="action-buttons">
            <button class="btn-outline" onclick="approveSection('${sectionId}')">✅ 通过</button>
            <button class="btn-outline" onclick="showFeedbackInput('${sectionId}')">💬 给反馈</button>
            <button class="btn-outline btn-danger" onclick="rewriteSection('${sectionId}')">🔄 重写</button>
        </div>
        <div id="feedback-area-${sectionId}" class="feedback-input-area hidden">
            <textarea id="feedback-text-${sectionId}" rows="3" placeholder="你的反馈..."></textarea>
            <textarea id="feedback-material-${sectionId}" rows="2" placeholder="补充材料（可选）"></textarea>
            <button class="btn-primary btn-sm" onclick="submitSectionFeedback('${sectionId}')">提交反馈</button>
        </div>
    `;
}

function approveSection(sectionId) {
    state.approvedSections.add(sectionId);
    const tocEl = document.getElementById(`toc-${sectionId}`);
    if (tocEl) {
        tocEl.classList.add("approved");
        tocEl.innerHTML = "✅ " + tocEl.textContent.replace("✅ ", "");
    }

    // 跳转到下一个未通过的章节
    const sections = state.draft.sections;
    const nextSection = sections.find(s => !state.approvedSections.has(s.id));
    if (nextSection) {
        selectSection(nextSection.id);
    }
}

function showFeedbackInput(sectionId) {
    const area = document.getElementById(`feedback-area-${sectionId}`);
    if (area) area.classList.toggle("hidden");
}

async function submitSectionFeedback(sectionId) {
    const comment = document.getElementById(`feedback-text-${sectionId}`).value.trim();
    const materials = document.getElementById(`feedback-material-${sectionId}`).value.trim();

    if (!comment) return;

    const btn = document.querySelector(`#feedback-area-${sectionId} .btn-primary`);
    if (btn) { btn.disabled = true; btn.textContent = "修改中..."; }

    try {
        const data = await api("/api/draft/feedback", "POST", {
            section_id: sectionId,
            action: "feedback",
            comment,
            materials,
        });

        const idx = state.draft.sections.findIndex(s => s.id === sectionId);
        if (idx !== -1 && data.revised_section) {
            state.draft.sections[idx] = data.revised_section;
        }
        selectSection(sectionId);
    } catch (e) {
        alert("提交反馈失败: " + e.message);
        if (btn) { btn.disabled = false; btn.textContent = "提交反馈"; }
    }
}

async function rewriteSection(sectionId) {
    if (!confirm("确定要重写这个章节吗？")) return;

    const btn = document.querySelector(`.action-buttons .btn-danger`);
    if (btn) { btn.disabled = true; btn.textContent = "重写中..."; }

    try {
        const data = await api("/api/draft/feedback", "POST", {
            section_id: sectionId,
            action: "rewrite",
        });

        const idx = state.draft.sections.findIndex(s => s.id === sectionId);
        if (idx !== -1 && data.revised_section) {
            state.draft.sections[idx] = data.revised_section;
        }
        selectSection(sectionId);
    } catch (e) {
        alert("重写失败: " + e.message);
        if (btn) { btn.disabled = false; btn.textContent = "重写"; }
    }
}

// ==================== 阶段 5: 终稿 ====================
async function requestFinalize() {
    const btn = document.getElementById("btn-finalize");
    btn.disabled = true;
    btn.textContent = "生成中...";

    try {
        const data = await api("/api/finalize", "POST", { confirm: true });
        state.finalDocument = data.final_document;
        renderFinal(data.final_document);
        setPhase("done");
    } catch (e) {
        alert("生成终稿失败: " + e.message);
        btn.disabled = false;
        btn.textContent = "满意，生成终稿";
    }
}

function renderFinal(markdown) {
    document.getElementById("final-content").innerHTML = marked.parse(markdown);
}

function copyFinal() {
    navigator.clipboard.writeText(state.finalDocument).then(() => {
        alert("已复制到剪贴板");
    });
}

function downloadFinal() {
    const blob = new Blob([state.finalDocument], { type: "text/markdown" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "business_plan.md";
    a.click();
    URL.revokeObjectURL(url);
}

// ==================== 工作空间 ====================
function toggleWorkspace() {
    document.getElementById("workspace-sidebar").classList.toggle("open");
    loadWorkspaceFiles();
}

async function loadWorkspaceFiles() {
    try {
        const data = await api("/api/workspace/files");
        renderFileTree(data.files || []);
    } catch (e) {
        document.getElementById("ws-file-tree").innerHTML = "<p>加载失败</p>";
    }
}

function renderFileTree(files) {
    const tree = document.getElementById("ws-file-tree");
    if (!files.length) {
        tree.innerHTML = '<p style="color:var(--text-muted);font-size:13px">暂无文件</p>';
        return;
    }

    tree.innerHTML = files.map(f => `
        <div class="ws-file-item" onclick="viewWorkspaceFile('${f.path}')">
            <span class="ws-file-icon">${f.type === 'markdown' ? '📄' : '📝'}</span>
            <span>${f.path.split('/').pop()}</span>
            <span style="margin-left:auto;font-size:11px;color:var(--text-muted)">${f.author}</span>
        </div>
    `).join("");
}

async function viewWorkspaceFile(path) {
    try {
        const data = await api(`/api/workspace/file?path=${encodeURIComponent(path)}`);
        document.getElementById("ws-file-tree").classList.add("hidden");
        document.getElementById("ws-file-content").classList.remove("hidden");
        document.getElementById("ws-file-text").textContent = data.content;
    } catch (e) {
        alert("读取失败: " + e.message);
    }
}

function closeFileView() {
    document.getElementById("ws-file-tree").classList.remove("hidden");
    document.getElementById("ws-file-content").classList.add("hidden");
}

// ==================== 工具函数 ====================
function escapeHtml(str) {
    const div = document.createElement("div");
    div.textContent = str;
    return div.innerHTML;
}

// ==================== 初始化 ====================
document.addEventListener("DOMContentLoaded", () => {
    setPhase("input");
});
