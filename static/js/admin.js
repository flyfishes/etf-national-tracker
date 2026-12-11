/**
 * ETF 国家队量化看板 — 任务管理页逻辑
 */
(function () {
    'use strict';

    const TASK_NAMES = { daily: '每日数据采集', holder: '半年报/年报采集', valuation: '估值数据采集', nt_list: '国家队ETF名单更新', flow_daily: 'ETF资金流每日采集', flow_init: 'ETF资金流初始化回填' };
    const RUN_POLL_MS = 3000;         // 运行中明细刷新间隔
    let pollTimer = null;
    let runDetailTimer = null;        // 明细弹窗的轮询定时器
    let currentRunId = null;          // 当前打开的运行记录
    let currentRunOutput = '';        // 当前明细的完整日志, 供复制使用

    document.addEventListener('DOMContentLoaded', () => {
        bindActions();
        loadOverview(true);
        loadRuns();
        // 定期刷新任务配置与数据库状态
        setInterval(() => loadOverview(false), 30000);
    });

    // ─── 基础工具 ───
    function cardEl(key) {
        return document.querySelector(`.task-card[data-task="${key}"]`);
    }

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[c]));
    }

    async function api(url, options) {
        const res = await fetch(url, Object.assign({ cache: 'no-store' }, options || {}));
        let data = {};
        try { data = await res.json(); } catch (e) { /* 非 JSON 响应 */ }
        if (!res.ok) {
            const err = new Error(data.error || `请求失败 (${res.status})`);
            err.status = res.status;
            throw err;
        }
        return data;
    }

    function setMsg(key, text, isError) {
        const el = document.querySelector(`[data-msg="${key}"]`);
        if (!el) return;
        el.textContent = text || '';
        el.classList.toggle('error', !!isError);
    }

    // ─── 加载概览 ───
    async function loadOverview(force) {
        try {
            const data = await api('/api/admin/overview');
            renderDbStatus(data.db_status || {});
            (data.tasks || []).forEach(task => {
                const card = cardEl(task.task_key);
                if (!card) return;
                // 用户正在编辑的卡片不覆盖
                if (!force && card.dataset.dirty === '1') return;
                applyTask(task);
            });
            renderRunning(data.running || []);
            if ((data.running || []).length) {
                schedulePoll(true);
            }
            document.getElementById('overviewHint').textContent =
                `自动刷新 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
        } catch (e) {
            console.error('overview load error:', e);
            document.getElementById('overviewHint').textContent = '状态获取失败';
        }
    }

    function renderDbStatus(status) {
        document.getElementById('priceDate').textContent = status.price_date || '-';
        document.getElementById('shareDate').textContent = status.share_date || '-';
        document.getElementById('reportDate').textContent = status.report_date || '-';
    }

    function applyTask(task) {
        const card = cardEl(task.task_key);
        if (!card) return;
        const enabledEl = card.querySelector('[data-field="enabled"]');
        if (enabledEl) {
            enabledEl.checked = !!task.enabled;
            card.querySelector('[data-role="enabled-text"]').textContent = task.enabled ? '已开启' : '已关闭';
        }
        const runTimeEl = card.querySelector('[data-field="run_time"]');
        if (runTimeEl) runTimeEl.value = task.run_time || '';

        const nameEl = card.querySelector('[data-role="task-name"]');
        if (nameEl && task.task_name) nameEl.textContent = task.task_name;

        const ws = card.querySelector('[data-field="window_start"]');
        const we = card.querySelector('[data-field="window_end"]');
        if (ws) ws.value = task.window_start == null ? '' : task.window_start;
        if (we) we.value = task.window_end == null ? '' : task.window_end;

        card.dataset.dirty = '';
    }

    function renderRunning(running) {
        const map = {};
        running.forEach(r => { map[r.task_key] = r.id; });
        document.querySelectorAll('.task-card').forEach(card => {
            const el = card.querySelector('[data-run-state]');
            if (!el) return;
            const runId = map[card.dataset.task];
            if (runId) {
                el.textContent = `运行中 #${runId}`;
                el.classList.add('running');
            } else {
                el.textContent = '';
                el.classList.remove('running');
            }
        });
    }

    // ─── 绑定交互 ───
    function bindActions() {
        document.querySelectorAll('[data-save]').forEach(btn => {
            btn.addEventListener('click', () => saveTask(btn.dataset.save, btn));
        });
        document.querySelectorAll('[data-run]').forEach(btn => {
            btn.addEventListener('click', () => runTask(btn.dataset.run, btn));
        });

        document.querySelectorAll('.task-card').forEach(card => {
            const markDirty = () => { card.dataset.dirty = '1'; };
            card.addEventListener('input', markDirty);
            card.addEventListener('change', markDirty);

            const enabledEl = card.querySelector('[data-field="enabled"]');
            if (enabledEl) {
                enabledEl.addEventListener('change', () => {
                    card.querySelector('[data-role="enabled-text"]').textContent =
                        enabledEl.checked ? '已开启' : '已关闭';
                });
            }
        });

        document.getElementById('runsBody').addEventListener('click', onRunRowClick);
        document.getElementById('runModalClose').addEventListener('click', closeRunDetail);
        document.getElementById('runModalCopy').addEventListener('click', copyRunLog);
        document.getElementById('runModal').addEventListener('click', e => {
            if (e.target.id === 'runModal') closeRunDetail();
        });
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape') closeRunDetail();
        });
    }

    // ─── 保存配置 ───
    async function saveTask(key, btn) {
        const card = cardEl(key);
        const body = {
            enabled: card.querySelector('[data-field="enabled"]').checked,
            run_time: card.querySelector('[data-field="run_time"]').value,
        };

        if (key === 'holder') {
            const wsRaw = card.querySelector('[data-field="window_start"]').value.trim();
            const weRaw = card.querySelector('[data-field="window_end"]').value.trim();
            const ws = parseInt(wsRaw, 10);
            const we = parseInt(weRaw, 10);
            if (wsRaw === '' || weRaw === '' || isNaN(ws) || isNaN(we)) {
                setMsg(key, '窗口天数必须为整数', true);
                return;
            }
            if (ws > we) {
                setMsg(key, '窗口起始不能大于结束', true);
                return;
            }
            body.window_start = ws;
            body.window_end = we;
        }

        btn.disabled = true;
        setMsg(key, '保存中...');
        try {
            const data = await api(`/api/admin/tasks/${key}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            applyTask(data);
            setMsg(key, '已保存');
        } catch (e) {
            setMsg(key, e.message, true);
        } finally {
            btn.disabled = false;
        }
    }

    // ─── 手动执行 ───
    async function runTask(key, btn) {
        const card = cardEl(key);
        const body = {};

        if (key === 'daily') {
            const dateStr = card.querySelector('[data-field="run_date"]').value.trim();
            if (dateStr) {
                if (!/^\d{8}$/.test(dateStr)) {
                    setMsg(`${key}-run`, '日期需为 8 位数字 (YYYYMMDD)', true);
                    return;
                }
                body.date = dateStr;
            }
        }

        btn.disabled = true;
        setMsg(`${key}-run`, '提交中...');
        try {
            const data = await api(`/api/admin/tasks/${key}/run`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            setMsg(`${key}-run`, `已提交运行 #${data.run_id}`);
            await Promise.all([loadOverview(false), loadRuns()]);
        } catch (e) {
            setMsg(`${key}-run`, e.status === 409 ? '该任务正在运行中' : e.message, true);
        } finally {
            btn.disabled = false;
        }
    }

    // ─── 运行日志 ───
    async function loadRuns() {
        try {
            const data = await api('/api/admin/runs?limit=20');
            const runs = data.runs || [];
            renderRuns(runs);
            renderRunning(runs.filter(r => r.status === 'running'));
            schedulePoll(runs.some(r => r.status === 'running'));
        } catch (e) {
            console.error('runs load error:', e);
            schedulePoll(false);
        }
    }

    function schedulePoll(active) {
        if (pollTimer) {
            clearTimeout(pollTimer);
            pollTimer = null;
        }
        if (active) {
            pollTimer = setTimeout(loadRuns, 5000);
        }
    }

    function statusBadge(status) {
        const map = {
            running: ['status-running', '运行中'],
            success: ['status-success', '成功'],
            failed: ['status-failed', '失败'],
        };
        const item = map[status] || ['', status];
        return `<span class="badge ${item[0]}">${esc(item[1])}</span>`;
    }

    function fmtTime(value) {
        return value ? value.replace('T', ' ').slice(0, 19) : '-';
    }

    function fmtDuration(seconds) {
        if (seconds == null) return '-';
        if (seconds < 60) return `${seconds}s`;
        const m = Math.floor(seconds / 60);
        const s = seconds % 60;
        if (m < 60) return `${m}m ${s}s`;
        return `${Math.floor(m / 60)}h ${m % 60}m`;
    }

    function renderRuns(runs) {
        const tbody = document.getElementById('runsBody');
        document.getElementById('runCount').textContent = `最近 ${runs.length} 条`;

        if (!runs.length) {
            tbody.innerHTML = '<tr><td colspan="7" class="no-data">暂无运行记录</td></tr>';
            return;
        }

        tbody.innerHTML = runs.map(r => {
            const triggerLabel = r.trigger === 'scheduled' ? '自动' : '手动';
            const exitInfo = (r.exit_code != null && r.status !== 'running')
                ? ` <span class="exit-code">exit ${esc(r.exit_code)}</span>` : '';

            return `<tr class="run-row" data-id="${r.id}" title="点击查看明细日志">
                <td>${esc(TASK_NAMES[r.task_key] || r.task_key)}</td>
                <td><span class="badge trigger-${esc(r.trigger)}">${triggerLabel}</span></td>
                <td>${esc(r.params || '-')}</td>
                <td>${statusBadge(r.status)}${exitInfo}</td>
                <td>${esc(fmtTime(r.started_at))}</td>
                <td>${esc(fmtTime(r.finished_at))}</td>
                <td>${esc(fmtDuration(r.duration))}</td>
            </tr>`;
        }).join('');
    }

    // ─── 运行明细弹窗 ───
    function onRunRowClick(e) {
        const tr = e.target.closest('tr.run-row');
        if (!tr) return;
        openRunDetail(tr.dataset.id);
    }

    function openRunDetail(id) {
        currentRunId = id;
        currentRunOutput = '';
        document.getElementById('runModal').classList.remove('hidden');
        document.getElementById('runModalTitle').textContent = `运行 #${id}`;
        document.getElementById('runModalMeta').innerHTML = '';
        document.getElementById('runModalLogState').textContent = '';
        document.getElementById('runModalLog').textContent = '加载中...';
        loadRunDetail(id, true);
    }

    function closeRunDetail() {
        if (runDetailTimer) {
            clearTimeout(runDetailTimer);
            runDetailTimer = null;
        }
        currentRunId = null;
        currentRunOutput = '';
        document.getElementById('runModal').classList.add('hidden');
    }

    async function loadRunDetail(id, initial) {
        if (runDetailTimer) {
            clearTimeout(runDetailTimer);
            runDetailTimer = null;
        }
        let data;
        try {
            data = await api(`/api/admin/runs/${id}`);
        } catch (err) {
            if (currentRunId === id) {
                document.getElementById('runModalLog').textContent = `[加载失败] ${err.message}`;
            }
            return;
        }
        if (currentRunId !== id) return;

        renderRunDetail(data, initial);
        if (data.status === 'running') {
            runDetailTimer = setTimeout(() => loadRunDetail(id, false), RUN_POLL_MS);
        } else {
            loadRuns();   // 运行结束, 同步列表状态
        }
    }

    function renderRunDetail(d, initial) {
        document.getElementById('runModalTitle').textContent =
            `${TASK_NAMES[d.task_key] || d.task_key} · 运行 #${d.id}`;

        const triggerLabel = d.trigger === 'scheduled' ? '自动调度' : '手动触发';
        const exitValue = (d.exit_code == null || d.status === 'running') ? '-' : String(d.exit_code);
        const items = [
            ['状态', statusBadge(d.status)],
            ['触发方式', esc(triggerLabel)],
            ['参数', esc(d.params || '-')],
            ['开始时间', esc(fmtTime(d.started_at))],
            ['结束时间', esc(fmtTime(d.finished_at))],
            ['耗时', esc(fmtDuration(d.duration))],
            ['退出码', esc(exitValue)],
            ['日志规模', `${d.output_lines} 行 / ${d.output_chars} 字符${d.truncated ? ' (已截断)' : ''}`],
            ['执行命令', esc(d.command || '-')],
        ];
        document.getElementById('runModalMeta').innerHTML = items.map(([k, v]) => `
            <div class="run-meta-item">
                <span class="k">${k}</span>
                <span class="v">${v}</span>
            </div>
        `).join('');

        currentRunOutput = d.output || '';
        let text = currentRunOutput;
        if (!text) {
            text = d.status === 'running' ? '任务运行中, 等待输出...' : '(本次运行没有输出)';
        }

        const stateEl = document.getElementById('runModalLogState');
        stateEl.textContent = d.status === 'running'
            ? `运行中 · 每 ${RUN_POLL_MS / 1000}s 自动刷新`
            : `共 ${d.output_lines} 行`;
        stateEl.classList.toggle('running', d.status === 'running');

        const pre = document.getElementById('runModalLog');
        const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
        pre.textContent = text;
        if (initial || atBottom) pre.scrollTop = pre.scrollHeight;
    }

    async function copyRunLog() {
        const text = currentRunOutput || '';
        const btn = document.getElementById('runModalCopy');
        if (!text) {
            btn.textContent = '暂无日志';
            setTimeout(() => { btn.textContent = '复制日志'; }, 1500);
            return;
        }
        try {
            await navigator.clipboard.writeText(text);
            btn.textContent = '已复制';
        } catch (err) {
            btn.textContent = '复制失败';
        }
        setTimeout(() => { btn.textContent = '复制日志'; }, 1500);
    }
})();
