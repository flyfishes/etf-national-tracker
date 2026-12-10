/**
 * ETF 国家队量化看板 — 任务管理页逻辑
 */
(function () {
    'use strict';

    const TASK_NAMES = { daily: '每日数据采集', holder: '半年报/年报采集', valuation: '估值数据采集', nt_list: '国家队ETF名单更新', flow_daily: 'ETF资金流每日采集', flow_init: 'ETF资金流初始化回填' };
    const expanded = new Set();       // 展开中的运行记录 id
    const outputCache = new Map();    // 已加载的完整输出
    let pollTimer = null;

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
            const isOpen = expanded.has(r.id);
            const cached = outputCache.has(r.id) ? outputCache.get(r.id) : '加载中...';
            const triggerLabel = r.trigger === 'scheduled' ? '自动' : '手动';
            const exitInfo = (r.exit_code != null && r.status !== 'running')
                ? ` <span class="exit-code">exit ${esc(r.exit_code)}</span>` : '';

            return `<tr class="run-row" data-id="${r.id}" title="点击查看完整输出">
                <td>${esc(TASK_NAMES[r.task_key] || r.task_key)}</td>
                <td><span class="badge trigger-${esc(r.trigger)}">${triggerLabel}</span></td>
                <td>${esc(r.params || '-')}</td>
                <td>${statusBadge(r.status)}${exitInfo}</td>
                <td>${esc(fmtTime(r.started_at))}</td>
                <td>${esc(fmtTime(r.finished_at))}</td>
                <td>${esc(fmtDuration(r.duration))}</td>
            </tr>
            <tr class="run-output-row${isOpen ? ' open' : ''}" id="run-out-${r.id}">
                <td colspan="7">
                    <div class="run-output-head">完整输出</div>
                    <pre>${isOpen ? esc(cached) : ''}</pre>
                </td>
            </tr>`;
        }).join('');
    }

    async function onRunRowClick(e) {
        const tr = e.target.closest('tr.run-row');
        if (!tr) return;
        const id = tr.dataset.id;
        const outRow = document.getElementById(`run-out-${id}`);
        if (!outRow) return;

        if (expanded.has(id)) {
            expanded.delete(id);
            outRow.classList.remove('open');
            return;
        }

        expanded.add(id);
        outRow.classList.add('open');
        if (outputCache.has(id)) {
            outRow.querySelector('pre').textContent = outputCache.get(id);
            return;
        }

        outRow.querySelector('pre').textContent = '加载中...';
        try {
            const data = await api(`/api/admin/runs/${id}`);
            outputCache.set(id, data.output || '(无输出)');
        } catch (err) {
            outputCache.set(id, `[加载失败] ${err.message}`);
        }
        // 轮询可能已重绘表格, 重新按 id 查找
        const currentRow = document.getElementById(`run-out-${id}`);
        if (currentRow && expanded.has(id)) {
            currentRow.querySelector('pre').textContent = outputCache.get(id);
        }
    }
})();
