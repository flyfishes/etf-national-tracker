/* 热门指数监控 — 前端逻辑 */
(function () {
    'use strict';

    const $ = (id) => document.getElementById(id);
    const esc = (value) => String(value === null || value === undefined ? '' : value)
        .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    const fmt = (v, d = 2) => (v === null || v === undefined || Number.isNaN(Number(v)))
        ? '—' : Number(v).toFixed(d);
    const fmtSigned = (v, d = 2) => (v === null || v === undefined)
        ? '—' : (Number(v) > 0 ? '+' : '') + Number(v).toFixed(d);
    const fmtPct = (v) => (v === null || v === undefined)
        ? '—' : (Number(v) > 0 ? '+' : '') + Number(v).toFixed(2) + '%';
    const fmtAmount = (v) => (v === null || v === undefined) ? '—' : (Number(v) / 1e8).toFixed(2) + ' 亿';
    const fmtVol = (v) => {
        if (v === null || v === undefined) return '—';
        const n = Number(v);
        return n >= 1e4 ? (n / 1e4).toFixed(1) + ' 万手' : Math.round(n) + ' 手';
    };
    const dirClass = (v) => (v > 0 ? 'up' : (v < 0 ? 'down' : 'flat'));

    const api = {
        async get(path) {
            const resp = await fetch(path, { cache: 'no-store' });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(data.error || ('HTTP ' + resp.status));
            return data;
        },
        async send(path, method, body) {
            const resp = await fetch(path, {
                method,
                headers: { 'Content-Type': 'application/json' },
                body: body === undefined ? undefined : JSON.stringify(body),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(data.error || ('HTTP ' + resp.status));
            return data;
        },
    };

    let toastTimer = null;
    function toast(message, ok) {
        const el = $('toast');
        el.textContent = message;
        el.className = 'toast ' + (ok === false ? 'err' : 'ok');
        el.classList.remove('hidden');
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => el.classList.add('hidden'), 3600);
    }

    let RULE_TYPES = [];
    let INDICES = [];
    let RULES = [];
    let CHANNELS = [];

    // ─── 状态 ───────────────────────────────────────────────
    function renderStatus(s) {
        if (!s) return;
        const engineBadge = $('engineBadge');
        engineBadge.textContent = s.running ? '监控运行中' : '监控未运行';
        engineBadge.className = 'badge ' + (s.running ? 'ok' : 'off');
        const sessionBadge = $('sessionBadge');
        sessionBadge.textContent = s.session_label;
        sessionBadge.className = 'badge ' + (s.in_session ? 'ok' : 'warn');
        $('serverTime').textContent = s.server_time || '-';
        $('statIndices').textContent = (s.enabled_index_count || 0) + ' / ' + (s.index_count || 0);
        $('statRules').textContent = s.rule_count === undefined ? '-' : s.rule_count;
        $('statChannels').textContent = s.channel_count === undefined ? '-' : s.channel_count;
        $('statAlerts').textContent = s.alerts_today === null || s.alerts_today === undefined ? '-' : s.alerts_today;
        $('statPoll').textContent = (s.poll_seconds || '-') + 's';
        $('lastPoll').textContent = s.last_poll ? s.last_poll.slice(11) : '-';
        const line = $('errorLine');
        if (s.last_error) {
            line.textContent = '最近错误: ' + s.last_error;
            line.classList.remove('hidden');
        } else {
            line.classList.add('hidden');
        }
    }

    async function loadStatus() {
        try {
            renderStatus(await api.get('/api/monitor/status'));
        } catch (err) {
            const line = $('errorLine');
            line.textContent = '状态获取失败: ' + err.message;
            line.classList.remove('hidden');
        }
    }

    // ─── 行情卡片 ───────────────────────────────────────────
    function sparkline(values, cls) {
        if (!values || values.length < 2) return '<div class="spark-empty">暂无分时数据</div>';
        const w = 240, h = 46, pad = 2;
        const min = Math.min.apply(null, values);
        const max = Math.max.apply(null, values);
        const span = (max - min) || 1;
        const points = values.map((v, i) => {
            const x = pad + (w - 2 * pad) * i / (values.length - 1);
            const y = h - pad - (h - 2 * pad) * (v - min) / span;
            return x.toFixed(1) + ',' + y.toFixed(1);
        }).join(' ');
        return '<svg class="spark ' + cls + '" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">'
            + '<polyline points="' + points + '" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>';
    }

    function cardHtml(item) {
        const dir = dirClass(item.pct);
        const stale = item.stale ? '<span class="stale-tag">非当日</span>' : '';
        const symbol = item.symbol || item.code;
        // 点击卡片跳转腾讯行情页查看该指数实时行情
        const href = 'https://gu.qq.com/' + encodeURIComponent(symbol) + '/gp';
        return ''
            + '<a class="index-card" href="' + esc(href) + '" target="_blank" rel="noopener"'
            + ' title="查看 ' + esc(item.name) + ' 实时行情">'
            + '  <div class="card-top">'
            + '    <span class="idx-name">' + esc(item.name) + '</span>'
            + '    <span class="idx-code">' + esc(symbol) + '</span>'
            +      stale
            + '    <span class="ext-link" aria-hidden="true">↗</span>'
            + '  </div>'
            + '  <div class="price-row">'
            + '    <span class="price ' + dir + '">' + fmt(item.price) + '</span>'
            + '    <span class="change ' + dir + '">' + fmtSigned(item.change) + ' / ' + fmtPct(item.pct) + '</span>'
            + '  </div>'
            +    sparkline(item.spark, dir)
            + '  <div class="mini-grid">'
            + '    <div><label>今开</label><b>' + fmt(item.open) + '</b></div>'
            + '    <div><label>昨收</label><b>' + fmt(item.prev_close) + '</b></div>'
            + '    <div><label>成交额</label><b>' + fmtAmount(item.amount) + '</b></div>'
            + '    <div><label>最高</label><b>' + fmt(item.high) + '</b></div>'
            + '    <div><label>最低</label><b>' + fmt(item.low) + '</b></div>'
            + '    <div><label>本分钟量</label><b>' + fmtVol(item.minute_volume) + '</b></div>'
            + '    <div><label>1分钟</label><b class="' + dirClass(item.pct_1m) + '">' + fmtPct(item.pct_1m) + '</b></div>'
            + '    <div><label>5分钟</label><b class="' + dirClass(item.pct_5m) + '">' + fmtPct(item.pct_5m) + '</b></div>'
            + '    <div><label>更新</label><b>' + esc(item.minute || '—') + '</b></div>'
            + '  </div>'
            + '</a>';
    }

    function renderQuotes(items, status) {
        const grid = $('indexGrid');
        if (!items || !items.length) {
            grid.innerHTML = '<div class="empty">暂无行情数据 (引擎未取到快照)</div>';
        } else {
            grid.innerHTML = items.map(cardHtml).join('');
        }
        if (status) {
            $('quoteHint').textContent = status.session_label + ' · 服务端 ' + status.server_time
                + ' · SSE 实时推送' + (status.in_session ? '' : ' · 当前非交易时段');
        }
    }

    async function loadQuotes() {
        try {
            const d = await api.get('/api/monitor/quotes');
            renderQuotes(d.data, d);
        } catch (err) {
            $('quoteHint').textContent = '行情获取失败: ' + err.message;
        }
    }

    // ─── 监控指数 ───────────────────────────────────────────
    async function loadIndices() {
        try {
            const d = await api.get('/api/monitor/indices');
            INDICES = d.data || [];
            const body = $('indexTableBody');
            if (!INDICES.length) {
                body.innerHTML = '<tr class="empty-row"><td colspan="6">暂无监控指数</td></tr>';
            } else {
                body.innerHTML = INDICES.map((item) => ''
                    + '<tr>'
                    + '<td class="mono">' + esc(item.code) + '</td>'
                    + '<td>' + esc(item.name) + '</td>'
                    + '<td class="mono">' + esc(item.symbol) + '</td>'
                    + '<td><input type="checkbox" data-idx-toggle="' + esc(item.code) + '"'
                    + (item.enabled ? ' checked' : '') + '></td>'
                    + '<td><input type="number" style="width:72px" data-idx-sort="' + esc(item.code) + '" value="'
                    + Number(item.sort_order || 0) + '"></td>'
                    + '<td><button class="btn small danger" data-idx-del="' + esc(item.code) + '" type="button">删除</button></td>'
                    + '</tr>').join('');
            }
            const select = $('alertIndex');
            const current = select.value;
            select.innerHTML = '<option value="">全部指数</option>' + INDICES.map((item) =>
                '<option value="' + esc(item.code) + '">' + esc(item.name) + '</option>').join('');
            if (current) select.value = current;
        } catch (err) {
            toast('指数列表获取失败: ' + err.message, false);
        }
    }

    // ─── 规则 ───────────────────────────────────────────────
    async function loadRuleTypes() {
        const d = await api.get('/api/monitor/rule-types');
        RULE_TYPES = d.data || [];
        $('ruleType').innerHTML = RULE_TYPES.map((t) =>
            '<option value="' + esc(t.type) + '">' + esc(t.name) + ' (' + esc(t.type) + ')</option>').join('');
    }

    function paramsText(params) {
        if (!params || !Object.keys(params).length) return '<span class="muted">默认</span>';
        return esc(Object.keys(params).map((k) => k + '=' + params[k]).join(' · '));
    }

    function fillRuleDefaults() {
        const type = RULE_TYPES.find((t) => t.type === $('ruleType').value);
        if (!type) return;
        const params = {};
        (type.param_schema || []).forEach((p) => { params[p.key] = p.default; });
        $('ruleParams').value = JSON.stringify(params, null, 2);
        if (!$('ruleName').value) $('ruleName').value = type.name;
    }

    async function loadRules() {
        try {
            const d = await api.get('/api/monitor/rules');
            RULES = d.data || [];
            const body = $('ruleTableBody');
            if (!RULES.length) {
                body.innerHTML = '<tr class="empty-row"><td colspan="7">暂无规则</td></tr>';
            } else {
                body.innerHTML = RULES.map((row) => ''
                    + '<tr>'
                    + '<td>' + esc(row.name) + '</td>'
                    + '<td class="mono">' + esc(row.type) + '</td>'
                    + '<td class="mono">' + paramsText(row.params) + '</td>'
                    + '<td><span class="lvl lvl-' + esc(row.level) + '">' + esc(row.level) + '</span></td>'
                    + '<td class="mono">' + Number(row.cooldown_sec) + '</td>'
                    + '<td><input type="checkbox" data-rule-toggle="' + row.id + '"'
                    + (row.enabled ? ' checked' : '') + '></td>'
                    + '<td><button class="btn small" data-rule-edit="' + row.id + '" type="button">编辑</button> '
                    + '<button class="btn small danger" data-rule-del="' + row.id + '" type="button">删除</button></td>'
                    + '</tr>').join('');
            }
        } catch (err) {
            toast('规则列表获取失败: ' + err.message, false);
        }
    }

    function openRuleModal(row) {
        $('ruleModalTitle').textContent = row ? '编辑规则' : '新增规则';
        $('ruleId').value = row ? row.id : '';
        $('ruleName').value = row ? row.name : '';
        $('ruleType').value = row ? row.type : (RULE_TYPES[0] ? RULE_TYPES[0].type : '');
        $('ruleType').disabled = !!row;
        $('ruleLevel').value = row ? row.level : 'warn';
        $('ruleCooldown').value = row ? row.cooldown_sec : 300;
        $('ruleEnabled').checked = row ? !!row.enabled : true;
        $('ruleParams').value = row ? JSON.stringify(row.params || {}, null, 2) : '';
        if (!row) fillRuleDefaults();
        openModal('ruleModal');
    }

    // ─── Webhook 通道 ───────────────────────────────────────
    async function loadChannels() {
        try {
            const d = await api.get('/api/monitor/channels');
            CHANNELS = d.data || [];
            const body = $('channelTableBody');
            if (!CHANNELS.length) {
                body.innerHTML = '<tr class="empty-row"><td colspan="6">尚未配置 Webhook 通道</td></tr>';
            } else {
                body.innerHTML = CHANNELS.map((row) => ''
                    + '<tr>'
                    + '<td>' + esc(row.name) + '</td>'
                    + '<td class="mono" title="' + esc(row.url) + '">' + esc(String(row.url).slice(0, 46)) + '</td>'
                    + '<td class="mono">' + esc(row.method) + '</td>'
                    + '<td>' + (row.secret ? '<span class="lvl lvl-info">已签名</span>' : '<span class="muted">无</span>') + '</td>'
                    + '<td>' + (row.enabled ? '<span class="badge ok">启用</span>' : '<span class="badge off">停用</span>') + '</td>'
                    + '<td><button class="btn small" data-ch-test="' + row.id + '" type="button">测试</button> '
                    + '<button class="btn small" data-ch-edit="' + row.id + '" type="button">编辑</button> '
                    + '<button class="btn small danger" data-ch-del="' + row.id + '" type="button">删除</button></td>'
                    + '</tr>').join('');
            }
        } catch (err) {
            toast('通道列表获取失败: ' + err.message, false);
        }
    }

    function openChannelModal(row) {
        $('channelModalTitle').textContent = row ? '编辑 Webhook 通道' : '新增 Webhook 通道';
        $('channelId').value = row ? row.id : '';
        $('channelName').value = row ? row.name : '';
        $('channelUrl').value = row ? row.url : '';
        $('channelMethod').value = row ? row.method : 'POST';
        $('channelHeaders').value = JSON.stringify((row && row.headers) || {}, null, 2);
        $('channelPayloadTemplate').value = row && row.payload_template
            ? JSON.stringify(row.payload_template, null, 2) : '';
        $('channelSecret').value = row && row.secret ? row.secret : '';
        $('channelEnabled').checked = row ? !!row.enabled : true;
        openModal('channelModal');
    }

    // ─── 告警历史 ───────────────────────────────────────────
    const PUSH_LABEL = {
        success: '已推送', pending: '待推送', partial: '部分失败',
        failed: '推送失败', no_channel: '未配置通道',
    };

    async function loadAlerts() {
        try {
            const params = new URLSearchParams({ limit: '100' });
            if ($('alertLevel').value) params.set('level', $('alertLevel').value);
            if ($('alertIndex').value) params.set('index', $('alertIndex').value);
            const d = await api.get('/api/monitor/alerts?' + params.toString());
            const body = $('alertTableBody');
            if (!d.data || !d.data.length) {
                body.innerHTML = '<tr class="empty-row"><td colspan="7">暂无告警记录</td></tr>';
                return;
            }
            body.innerHTML = d.data.map((row) => {
                const time = String(row.triggered_at || '').slice(0, 19).replace('T', ' ');
                return ''
                    + '<tr>'
                    + '<td class="mono">' + esc(time) + '</td>'
                    + '<td><span class="lvl lvl-' + esc(row.level) + '">' + esc(row.level) + '</span></td>'
                    + '<td>' + esc(row.rule_name || row.rule_type) + '</td>'
                    + '<td>' + esc(row.index_name || row.index_code) + '</td>'
                    + '<td class="mono ' + dirClass(row.pct) + '">' + fmt(row.price) + '</td>'
                    + '<td><div class="alert-title">' + esc(row.title) + '</div>'
                    + '<div class="alert-msg">' + esc(row.message) + '</div></td>'
                    + '<td><span class="push push-' + esc(row.push_status) + '" title="'
                    + esc(row.push_result || '') + '">' + esc(PUSH_LABEL[row.push_status] || row.push_status) + '</span></td>'
                    + '</tr>';
            }).join('');
        } catch (err) {
            toast('告警记录获取失败: ' + err.message, false);
        }
    }

    // ─── 弹窗 ───────────────────────────────────────────────
    function openModal(id) { $(id).classList.remove('hidden'); }
    function closeModal(id) { $(id).classList.add('hidden'); }

    // ─── 事件绑定 ───────────────────────────────────────────
    function bindEvents() {
        document.querySelectorAll('[data-close]').forEach((btn) => {
            btn.addEventListener('click', () => closeModal(btn.getAttribute('data-close')));
        });
        document.querySelectorAll('.modal').forEach((modal) => {
            modal.addEventListener('click', (event) => {
                if (event.target === modal) closeModal(modal.id);
            });
        });
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') {
                document.querySelectorAll('.modal').forEach((m) => m.classList.add('hidden'));
                hideSearchIfAny();
            }
        });

        $('btnAddRule').addEventListener('click', () => openRuleModal(null));
        $('btnAddChannel').addEventListener('click', () => openChannelModal(null));
        $('btnAlertRefresh').addEventListener('click', loadAlerts);
        $('alertLevel').addEventListener('change', loadAlerts);
        $('alertIndex').addEventListener('change', loadAlerts);

        $('ruleType').addEventListener('change', () => {
            if (!$('ruleId').value) {
                $('ruleName').value = '';
                fillRuleDefaults();
            }
        });

        // 指数新增
        $('indexForm').addEventListener('submit', async (event) => {
            event.preventDefault();
            const body = {
                code: $('idxCode').value.trim(),
                name: $('idxName').value.trim(),
                symbol: $('idxSymbol').value.trim(),
                sort_order: Number($('idxSort').value) || 100,
            };
            if (!body.code || !body.name) { toast('请填写指数代码与名称', false); return; }
            try {
                await api.send('/api/monitor/indices', 'POST', body);
                $('idxCode').value = '';
                $('idxName').value = '';
                $('idxSymbol').value = '';
                toast('指数已添加, 引擎将在轮询时生效', true);
                loadIndices();
                loadStatus();
            } catch (err) {
                toast('添加失败: ' + err.message, false);
            }
        });

        // 指数启用/排序/删除
        $('indexTableBody').addEventListener('change', async (event) => {
            const toggle = event.target.getAttribute('data-idx-toggle');
            const sortInput = event.target.getAttribute('data-idx-sort');
            try {
                if (toggle) {
                    await api.send('/api/monitor/indices/' + encodeURIComponent(toggle), 'PUT',
                        { enabled: event.target.checked });
                } else if (sortInput) {
                    await api.send('/api/monitor/indices/' + encodeURIComponent(sortInput), 'PUT',
                        { sort_order: Number(event.target.value) || 0 });
                } else {
                    return;
                }
                loadIndices();
                loadStatus();
            } catch (err) {
                toast('保存失败: ' + err.message, false);
            }
        });
        $('indexTableBody').addEventListener('click', async (event) => {
            const code = event.target.getAttribute('data-idx-del');
            if (!code) return;
            if (!window.confirm('确认删除指数 ' + code + '? 历史告警会保留。')) return;
            try {
                await api.send('/api/monitor/indices/' + encodeURIComponent(code), 'DELETE');
                toast('已删除', true);
                loadIndices();
                loadStatus();
            } catch (err) {
                toast('删除失败: ' + err.message, false);
            }
        });

        // 规则保存
        $('ruleForm').addEventListener('submit', async (event) => {
            event.preventDefault();
            let params;
            try {
                params = JSON.parse($('ruleParams').value || '{}');
            } catch (err) {
                toast('参数不是合法 JSON', false);
                return;
            }
            if (typeof params !== 'object' || Array.isArray(params)) {
                toast('参数必须是 JSON 对象', false);
                return;
            }
            const ruleId = $('ruleId').value;
            const body = {
                name: $('ruleName').value.trim(),
                level: $('ruleLevel').value,
                cooldown_sec: Number($('ruleCooldown').value) || 0,
                enabled: $('ruleEnabled').checked,
                params,
            };
            if (!ruleId) body.type = $('ruleType').value;
            try {
                if (ruleId) {
                    await api.send('/api/monitor/rules/' + ruleId, 'PUT', body);
                } else {
                    await api.send('/api/monitor/rules', 'POST', body);
                }
                closeModal('ruleModal');
                toast('规则已保存', true);
                loadRules();
                loadStatus();
            } catch (err) {
                toast('保存失败: ' + err.message, false);
            }
        });

        // 规则启用/编辑/删除
        $('ruleTableBody').addEventListener('change', async (event) => {
            const id = event.target.getAttribute('data-rule-toggle');
            if (!id) return;
            try {
                await api.send('/api/monitor/rules/' + id, 'PUT', { enabled: event.target.checked });
                loadRules();
                loadStatus();
            } catch (err) {
                toast('保存失败: ' + err.message, false);
            }
        });
        $('ruleTableBody').addEventListener('click', async (event) => {
            const editId = event.target.getAttribute('data-rule-edit');
            const delId = event.target.getAttribute('data-rule-del');
            if (editId) {
                const row = RULES.find((r) => String(r.id) === String(editId));
                if (row) openRuleModal(row);
                return;
            }
            if (!delId) return;
            if (!window.confirm('确认删除该规则?')) return;
            try {
                await api.send('/api/monitor/rules/' + delId, 'DELETE');
                toast('已删除', true);
                loadRules();
                loadStatus();
            } catch (err) {
                toast('删除失败: ' + err.message, false);
            }
        });

        // 通道保存
        $('channelForm').addEventListener('submit', async (event) => {
            event.preventDefault();
            let headers;
            try {
                headers = JSON.parse($('channelHeaders').value || '{}');
            } catch (err) {
                toast('请求头不是合法 JSON', false);
                return;
            }
            let payloadTemplate = null;
            const rawTemplate = $('channelPayloadTemplate').value.trim();
            if (rawTemplate) {
                try {
                    payloadTemplate = JSON.parse(rawTemplate);
                } catch (err) {
                    toast('消息体模板不是合法 JSON', false);
                    return;
                }
                if (!payloadTemplate || typeof payloadTemplate !== 'object' || Array.isArray(payloadTemplate)) {
                    toast('消息体模板必须是 JSON 对象', false);
                    return;
                }
            }
            const channelId = $('channelId').value;
            const body = {
                name: $('channelName').value.trim(),
                url: $('channelUrl').value.trim(),
                method: $('channelMethod').value,
                headers,
                payload_template: payloadTemplate,
                secret: $('channelSecret').value.trim(),
                enabled: $('channelEnabled').checked,
            };
            try {
                if (channelId) {
                    await api.send('/api/monitor/channels/' + channelId, 'PUT', body);
                } else {
                    await api.send('/api/monitor/channels', 'POST', body);
                }
                closeModal('channelModal');
                toast('通道已保存', true);
                loadChannels();
                loadStatus();
            } catch (err) {
                toast('保存失败: ' + err.message, false);
            }
        });

        // 通道测试/编辑/删除
        $('channelTableBody').addEventListener('click', async (event) => {
            const testId = event.target.getAttribute('data-ch-test');
            const editId = event.target.getAttribute('data-ch-edit');
            const delId = event.target.getAttribute('data-ch-del');
            if (testId) {
                const btn = event.target;
                btn.disabled = true;
                btn.textContent = '发送中';
                try {
                    const res = await api.send('/api/monitor/channels/test', 'POST', { id: Number(testId) });
                    toast('测试成功: ' + res.detail, true);
                } catch (err) {
                    toast('测试失败: ' + err.message, false);
                } finally {
                    btn.disabled = false;
                    btn.textContent = '测试';
                }
                return;
            }
            if (editId) {
                const row = CHANNELS.find((c) => String(c.id) === String(editId));
                if (row) openChannelModal(row);
                return;
            }
            if (!delId) return;
            if (!window.confirm('确认删除该 Webhook 通道?')) return;
            try {
                await api.send('/api/monitor/channels/' + delId, 'DELETE');
                toast('已删除', true);
                loadChannels();
                loadStatus();
            } catch (err) {
                toast('删除失败: ' + err.message, false);
            }
        });
    }

    function hideSearchIfAny() { /* 预留: 页面无搜索框 */ }

    // ─── SSE 实时推送 ───────────────────────────────────────
    function connectStream() {
        if (!window.EventSource) {  // 极旧浏览器回退为低频轮询
            setInterval(() => { loadStatus(); loadQuotes(); }, 5000);
            setInterval(loadAlerts, 15000);
            return;
        }
        const stream = new EventSource('/api/monitor/stream');
        stream.addEventListener('snapshot', (event) => {
            const d = JSON.parse(event.data);
            renderQuotes(d.quotes, d.status);
            renderStatus(d.status);
        });
        stream.addEventListener('status', (event) => {
            renderStatus(JSON.parse(event.data).status);
        });
        stream.addEventListener('alerts', (event) => {
            const d = JSON.parse(event.data);
            if (d.alerts_today !== null && d.alerts_today !== undefined) {
                $('statAlerts').textContent = d.alerts_today;
            }
            loadAlerts();
        });
        stream.onerror = () => {
            $('quoteHint').textContent = '实时推送连接中断, 正在自动重连...';
        };
    }

    // ─── 初始化 ─────────────────────────────────────────────
    async function init() {
        bindEvents();
        try {
            await loadRuleTypes();
        } catch (err) {
            toast('规则类型加载失败: ' + err.message, false);
        }
        await Promise.all([loadIndices(), loadRules(), loadChannels()]);
        await Promise.all([loadStatus(), loadQuotes(), loadAlerts()]);
        connectStream();
    }

    document.addEventListener('DOMContentLoaded', init);
})();
