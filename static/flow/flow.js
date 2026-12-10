/**
 * ETF 资金流看板 — 前端逻辑
 * 独立页面, 只调用 /flow/api/* 接口
 */
(function () {
    'use strict';

    const API = '/flow/api';
    const state = {
        tab: 'overview',
        includeT0: true,
        alertType: 'day',
        alertMin: 0,
        category: '',
        trendDays: 90,
        benchRange: '1y',
        benchCode: null,
        detailCode: null,
        detailRange: '1y',
        lastAlertRows: [],
    };
    const charts = {};

    // ─── 工具 ───
    const $ = (sel) => document.querySelector(sel);
    const $$ = (sel) => Array.prototype.slice.call(document.querySelectorAll(sel));

    function esc(v) {
        return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[c]));
    }

    function fmtMoney(v) {
        if (v == null || isNaN(v)) return '-';
        const a = Math.abs(v);
        if (a >= 1e8) return (v / 1e8).toFixed(2) + ' 亿';
        if (a >= 1e4) return (v / 1e4).toFixed(1) + ' 万';
        return v.toFixed(0);
    }

    function fmtShare(v) {
        if (v == null || isNaN(v)) return '-';
        const a = Math.abs(v);
        if (a >= 1e8) return (v / 1e8).toFixed(2) + ' 亿';
        if (a >= 1e4) return (v / 1e4).toFixed(1) + ' 万';
        return v.toFixed(0);
    }

    function fmtPct(v) {
        if (v == null || isNaN(v)) return '-';
        return (v > 0 ? '+' : '') + v.toFixed(2) + '%';
    }

    function cls(v) {
        if (v == null || isNaN(v) || v === 0) return '';
        return v > 0 ? 'up' : 'down';
    }

    function t0Param() {
        return state.includeT0 ? '1' : '0';
    }

    function categoryParam() {
        return state.category ? '&category=' + encodeURIComponent(state.category) : '';
    }

    function exportCsv(filename, headers, rows) {
        const q = v => '"' + String(v == null ? '' : v).replace(/"/g, '""') + '"';
        const lines = [headers.map(q).join(',')].concat(
            rows.map(r => r.map(q).join(',')));
        const blob = new Blob(['\ufeff' + lines.join('\r\n')],
            { type: 'text/csv;charset=utf-8' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(a.href);
    }

    async function api(url) {
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) throw new Error('请求失败 (' + res.status + ')');
        return res.json();
    }

    // ─── 图表 ───
    function renderChart(key, elId, option) {
        const el = document.getElementById(elId);
        if (!el) return;
        if (charts[key]) charts[key].dispose();
        el.innerHTML = '';
        charts[key] = echarts.init(el, null, { renderer: 'canvas' });
        charts[key].setOption(option);
    }

    function lineOption(dates, values, name, color) {
        return {
            grid: { left: 58, right: 20, top: 24, bottom: 34 },
            tooltip: {
                trigger: 'axis',
                backgroundColor: 'rgba(15,22,34,0.95)',
                borderColor: 'rgba(255,255,255,0.1)',
                textStyle: { color: '#e8eef8', fontSize: 12 },
                valueFormatter: v => fmtShare(v) + '份',
            },
            xAxis: {
                type: 'category',
                data: dates,
                axisLine: { lineStyle: { color: 'rgba(255,255,255,0.12)' } },
                axisLabel: { color: '#5d6c82', fontSize: 10 },
            },
            yAxis: {
                type: 'value',
                scale: true,
                splitLine: { lineStyle: { color: 'rgba(255,255,255,0.05)' } },
                axisLabel: { color: '#5d6c82', fontSize: 10, formatter: v => fmtShare(v) },
            },
            series: [{
                name: name,
                type: 'line',
                data: values,
                showSymbol: false,
                lineStyle: { width: 2, color: color },
                areaStyle: {
                    color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                        { offset: 0, color: 'rgba(79,140,255,0.28)' },
                        { offset: 1, color: 'rgba(79,140,255,0)' },
                    ]),
                },
            }],
        };
    }

    function axisMoney(v) {
        return fmtMoney(v);
    }

    function trendOption(dates, flows, cums) {
        return {
            grid: { left: 64, right: 64, top: 38, bottom: 34 },
            legend: {
                data: ['每日净流入', '累计净流入'],
                textStyle: { color: '#8fa0b8', fontSize: 11 },
                top: 0, right: 8,
            },
            tooltip: {
                trigger: 'axis',
                backgroundColor: 'rgba(15,22,34,0.95)',
                borderColor: 'rgba(255,255,255,0.1)',
                textStyle: { color: '#e8eef8', fontSize: 12 },
                valueFormatter: v => fmtMoney(v) + '元',
            },
            xAxis: {
                type: 'category',
                data: dates,
                axisLine: { lineStyle: { color: 'rgba(255,255,255,0.12)' } },
                axisLabel: { color: '#5d6c82', fontSize: 10 },
            },
            yAxis: [
                {
                    type: 'value',
                    splitLine: { lineStyle: { color: 'rgba(255,255,255,0.05)' } },
                    axisLabel: { color: '#5d6c82', fontSize: 10, formatter: axisMoney },
                },
                {
                    type: 'value',
                    splitLine: { show: false },
                    axisLabel: { color: '#5d6c82', fontSize: 10, formatter: axisMoney },
                },
            ],
            series: [
                {
                    name: '每日净流入',
                    type: 'bar',
                    barMaxWidth: 12,
                    data: flows.map(v => ({
                        value: v,
                        itemStyle: { color: v >= 0 ? '#ff5d5d' : '#22c58b' },
                    })),
                },
                {
                    name: '累计净流入',
                    type: 'line',
                    yAxisIndex: 1,
                    data: cums,
                    showSymbol: false,
                    lineStyle: { width: 2, color: '#4f8cff' },
                    itemStyle: { color: '#4f8cff' },
                },
            ],
        };
    }

    function barOption(dates, values) {
        return {
            grid: { left: 64, right: 20, top: 20, bottom: 34 },
            tooltip: {
                trigger: 'axis',
                backgroundColor: 'rgba(15,22,34,0.95)',
                borderColor: 'rgba(255,255,255,0.1)',
                textStyle: { color: '#e8eef8', fontSize: 12 },
                valueFormatter: v => fmtMoney(v) + '元',
            },
            xAxis: {
                type: 'category',
                data: dates,
                axisLine: { lineStyle: { color: 'rgba(255,255,255,0.12)' } },
                axisLabel: { color: '#5d6c82', fontSize: 10 },
            },
            yAxis: {
                type: 'value',
                splitLine: { lineStyle: { color: 'rgba(255,255,255,0.05)' } },
                axisLabel: { color: '#5d6c82', fontSize: 10, formatter: axisMoney },
            },
            series: [{
                type: 'bar',
                barMaxWidth: 10,
                data: values.map(v => ({
                    value: v,
                    itemStyle: { color: v >= 0 ? '#ff5d5d' : '#22c58b' },
                })),
            }],
        };
    }

    // ─── 表格渲染 ───
    function rankTable(el, rows, cols) {
        if (!rows || !rows.length) {
            el.innerHTML = '<tbody><tr><td class="no-data" colspan="' + cols.length + '">暂无数据</td></tr></tbody>';
            return;
        }
        const head = '<thead><tr>' + cols.map(c => '<th>' + esc(c.title) + '</th>').join('') + '</tr></thead>';
        const body = rows.map((r, i) => '<tr data-code="' + esc(r.ts_code) + '">' +
            cols.map(c => '<td class="' + (c.cls || '') + '">' + c.render(r, i) + '</td>').join('') +
            '</tr>').join('');
        el.innerHTML = head + '<tbody>' + body + '</tbody>';
        el.querySelectorAll('tbody tr[data-code]').forEach(tr => {
            tr.addEventListener('click', () => openDetail(tr.dataset.code));
        });
    }

    function nameCell(r) {
        return '<span class="' + (r.is_t0 ? 'name' : 'name') + '">' + esc(r.name) +
            '<span class="code">' + esc(r.ts_code) + '</span>' +
            (r.is_t0 ? '<span class="badge">T+0</span>' : '') + '</span>';
    }

    // ─── 总览 ───
    async function loadOverview() {
        const data = await api(API + '/overview?include_t0=' + t0Param() + categoryParam());
        if (data.share_date) {
            $('#asOfDate').textContent = '份额 ' + data.share_date +
                (data.quote_date ? ' / 行情 ' + data.quote_date : '');
        }
        renderCoverage(data.coverage);

        const kpi = data.kpi;
        const grid = $('#kpiGrid');
        if (!kpi) {
            grid.innerHTML = '<div class="kpi-card"><div class="kpi-label">暂无数据</div><div class="kpi-value">-</div></div>';
        } else {
            const cards = [
                ['全市场 ETF 规模', fmtMoney(kpi.total_scale) + '元', '份额 × 最新收盘价', ''],
                ['总份额', fmtShare(kpi.total_share) + '份', '共 ' + kpi.count + ' 只 ETF', ''],
                ['今日净流入', fmtMoney(kpi.flow_day) + '元', '覆盖 ' + kpi.cover.day + ' 只', cls(kpi.flow_day)],
                ['近一周净流入', fmtMoney(kpi.flow_week) + '元', '覆盖 ' + kpi.cover.week + ' 只', cls(kpi.flow_week)],
                ['近一月净流入', fmtMoney(kpi.flow_month) + '元', '覆盖 ' + kpi.cover.month + ' 只', cls(kpi.flow_month)],
                ['近一年净流入', fmtMoney(kpi.flow_year) + '元', '覆盖 ' + kpi.cover.year + ' 只', cls(kpi.flow_year)],
            ];
            grid.innerHTML = cards.map(c =>
                '<div class="kpi-card"><div class="kpi-label">' + c[0] + '</div>' +
                '<div class="kpi-value ' + c[3] + '">' + c[1] + '</div>' +
                '<div class="kpi-sub">' + c[2] + '</div></div>'
            ).join('');
        }

        const listCols = [
            { title: '名称', render: nameCell },
            { title: '最新价', render: r => r.close == null ? '-' : r.close.toFixed(3) },
            { title: '份额', render: r => fmtShare(r.share) },
            { title: '规模', render: r => fmtMoney(r.scale) },
            {
                title: '今日净流入', cls: '', render: r => {
                    const f = r.flows.day.value;
                    return '<span class="' + cls(f) + '">' + fmtMoney(f) + '</span>';
                }
            },
        ];
        rankTable($('#inflowTable'), data.inflow, listCols);
        rankTable($('#outflowTable'), data.outflow, listCols);

        const scaleCols = [
            { title: '名称', render: nameCell },
            { title: '最新价', render: r => r.close == null ? '-' : r.close.toFixed(3) },
            { title: '份额', render: r => fmtShare(r.share) },
            { title: '规模(元)', render: r => '<b>' + fmtMoney(r.scale) + '</b>' },
            {
                title: '今日净流入', render: r => {
                    const f = r.flows.day.value;
                    return '<span class="' + cls(f) + '">' + fmtMoney(f) + '</span>';
                }
            },
        ];
        rankTable($('#scaleTable'), data.scale_top, scaleCols);
        loadTrend().catch(err => console.error('trend:', err));
    }

    function renderCoverage(cov) {
        const el = $('#coverageLine');
        if (!el) return;
        if (!cov) { el.innerHTML = ''; return; }
        const sh = cov.share_by_exchange || {};
        const part = (item, label) => item
            ? label + ' <b>' + item.count + '</b> 只' +
              (item.first_date ? ' (自 ' + esc(item.first_date) + ')' : '')
            : label + ' <b>0</b> 只';
        el.innerHTML = '份额基准日 <b>' + esc(cov.share_date) + '</b>' +
            ' · ' + part(sh.SH, '沪市') +
            ' · ' + part(sh.SZ, '深市') +
            (cov.quote_date
                ? ' · 行情 <b>' + esc(cov.quote_date) + '</b> 覆盖 <b>' + cov.quote_rows + '</b> 只'
                : '') +
            ' · 深市份额自采集日起累积';
    }

    async function loadTrend() {
        const data = await api(API + '/trend?days=' + state.trendDays +
            '&include_t0=' + t0Param() + categoryParam());
        const el = document.getElementById('trendChart');
        if (!el) return;
        if (!data.series || !data.series.length) {
            if (charts.trend) { charts.trend.dispose(); delete charts.trend; }
            el.innerHTML = '<div class="no-data">暂无趋势数据</div>';
            return;
        }
        renderChart('trend', 'trendChart', trendOption(
            data.series.map(p => p.date),
            data.series.map(p => p.flow),
            data.series.map(p => p.cum)
        ));
    }

    // ─── 六档预警 ───
    async function loadAlerts() {
        const data = await api(API + '/alerts?type=' + state.alertType +
            '&include_t0=' + t0Param() + categoryParam() +
            '&limit=100&min_amount=' + state.alertMin);
        state.lastAlertRows = data.rows || [];

        $('#alertSummary').innerHTML = data.share_date
            ? '基准日 <b>' + esc(data.share_date) + '</b>' +
              ' · 有数据 <b>' + data.count + '</b> 只' +
              ' · 净流入 <b class="up">' + data.inflow + '</b> 只' +
              ' · 净流出 <b class="down">' + data.outflow + '</b> 只' +
              ' · 合计 <b class="' + cls(data.total) + '">' + fmtMoney(data.total) + '元</b>'
            : '暂无数据';

        const cols = [
            { title: '#', render: r => r.rank },
            { title: '名称', render: nameCell },
            { title: '基准', render: r => esc(r.benchmark_name) },
            { title: '最新份额', render: r => fmtShare(r.share) },
            { title: '基期份额', render: r => fmtShare(r.base_share) },
            { title: '份额变动', render: r => '<span class="' + cls(r.pct) + '">' + fmtPct(r.pct) + '</span>' },
            { title: '资金流(元)', render: r => '<span class="' + cls(r.value) + '"><b>' + fmtMoney(r.value) + '</b></span>' },
            {
                title: '连续', render: r => {
                    if (!r.streak || !r.streak.days) return '-';
                    return '<span class="' + (r.streak.dir > 0 ? 'up' : 'down') + '">' +
                        r.streak.days + '日' + (r.streak.dir > 0 ? '流入' : '流出') + '</span>';
                }
            },
            { title: '规模', render: r => fmtMoney(r.scale) },
        ];
        rankTable($('#alertTable'), data.rows, cols);
    }

    function exportAlerts() {
        const rows = state.lastAlertRows || [];
        if (!rows.length) return;
        const headers = ['序号', '代码', '名称', '分类', '基准', '最新份额', '基期份额',
            '份额变动%', '资金流(元)', '规模(元)', '连续'];
        const data = rows.map(r => [
            r.rank, r.ts_code, r.name, r.category || '', r.benchmark_name || '',
            r.share == null ? '' : r.share,
            r.base_share == null ? '' : r.base_share,
            r.pct == null ? '' : r.pct.toFixed(2),
            r.value == null ? '' : Math.round(r.value),
            r.scale == null ? '' : Math.round(r.scale),
            r.streak && r.streak.days
                ? r.streak.days + '日' + (r.streak.dir > 0 ? '流入' : '流出') : '',
        ]);
        const d = new Date().toISOString().slice(0, 10);
        exportCsv('etf_flow_alerts_' + state.alertType + '_' + d + '.csv', headers, data);
    }

    // ─── 基准查询 ───
    async function loadBenchmarks() {
        const data = await api(API + '/benchmark/hot?include_t0=' + t0Param() + categoryParam());
        const grid = $('#benchGrid');
        if (!data.rows || !data.rows.length) {
            grid.innerHTML = '<div class="no-data">暂无数据</div>';
            return;
        }
        grid.innerHTML = data.rows.map(b =>
            '<div class="bench-card' + (b.benchmark_code === state.benchCode ? ' active' : '') + '" data-code="' + esc(b.benchmark_code) + '">' +
            '<div class="bench-name">' + esc(b.benchmark_name) + '</div>' +
            '<div class="bench-meta">' + b.count + ' 只 ETF</div>' +
            '<div class="bench-row"><span>规模</span><span>' + fmtMoney(b.scale) + '</span></div>' +
            '<div class="bench-row"><span>今日净流入</span><span class="' + cls(b.flows.day) + '">' + fmtMoney(b.flows.day) + '</span></div>' +
            '<div class="bench-row"><span>近一月</span><span class="' + cls(b.flows.month) + '">' + fmtMoney(b.flows.month) + '</span></div>' +
            '</div>'
        ).join('');
        grid.querySelectorAll('.bench-card').forEach(card => {
            card.addEventListener('click', () => loadBenchDetail(card.dataset.code));
        });
    }

    async function loadBenchDetail(code) {
        state.benchCode = code;
        $$('.bench-card').forEach(c => c.classList.toggle('active', c.dataset.code === code));
        $('#benchDetail').classList.remove('hidden');
        $('#benchDetailTitle').textContent = '基准详情加载中...';

        const data = await api(API + '/benchmark/' + encodeURIComponent(code) +
            '?range=' + state.benchRange + '&include_t0=' + t0Param());
        $('#benchDetailTitle').textContent = data.benchmark_name + ' · ' + data.count + ' 只 ETF';

        $('#benchSummary').innerHTML =
            '规模 <b>' + fmtMoney(data.scale) + '元</b>' +
            ' · 份额 <b>' + fmtShare(data.share) + '份</b>' +
            ' · 今日净流入 <b class="' + cls(data.flows.day) + '">' + fmtMoney(data.flows.day) + '</b>' +
            ' · 近一周 <b class="' + cls(data.flows.week) + '">' + fmtMoney(data.flows.week) + '</b>' +
            ' · 近一月 <b class="' + cls(data.flows.month) + '">' + fmtMoney(data.flows.month) + '</b>';

        if (data.series && data.series.length) {
            renderChart('bench', 'benchChart', lineOption(
                data.series.map(p => p.date),
                data.series.map(p => p.value),
                data.benchmark_name,
                '#4f8cff'
            ));
        }

        if (data.flow_series && data.flow_series.length) {
            renderChart('benchFlow', 'benchFlowChart', barOption(
                data.flow_series.map(p => p.date),
                data.flow_series.map(p => p.value)
            ));
        } else {
            const el = document.getElementById('benchFlowChart');
            if (charts.benchFlow) { charts.benchFlow.dispose(); delete charts.benchFlow; }
            el.innerHTML = '<div class="no-data">暂无日度资金流数据</div>';
        }

        const cols = [
            { title: '名称', render: nameCell },
            { title: '最新价', render: r => r.close == null ? '-' : r.close.toFixed(3) },
            { title: '份额', render: r => fmtShare(r.share) },
            { title: '规模(元)', render: r => fmtMoney(r.scale) },
            { title: '今日净流入', render: r => '<span class="' + cls(r.flows.day.value) + '">' + fmtMoney(r.flows.day.value) + '</span>' },
            { title: '近一月', render: r => '<span class="' + cls(r.flows.month.value) + '">' + fmtMoney(r.flows.month.value) + '</span>' },
        ];
        rankTable($('#benchTable'), data.members, cols);
    }

    // ─── 单只详情 ───
    async function openDetail(code) {
        state.detailCode = code;
        $('#detailModal').classList.remove('hidden');
        $('#detailTitle').textContent = '加载中...';

        const data = await api(API + '/etf/' + encodeURIComponent(code) +
            '?range=' + state.detailRange);
        const info = data.info || {};
        $('#detailTitle').textContent = info.name + ' · ' + info.ts_code;

        const badges = [
            info.exchange === 'SH' ? '上交所' : '深交所',
            info.is_t0 ? 'T+0' : 'T+1',
            '基准: ' + (info.benchmark_name || '其他'),
            info.fund_type ? '类型: ' + info.fund_type : '',
            info.manager ? '管理人: ' + info.manager : '',
            info.list_date ? '成立: ' + info.list_date : '',
        ].filter(Boolean);
        $('#detailBadges').innerHTML = badges.map(b => '<span>' + esc(b) + '</span>').join('');

        const l = data.latest;
        const kpiGrid = $('#detailKpi');
        if (!l) {
            kpiGrid.innerHTML = '<div class="kpi-card"><div class="kpi-label">暂无份额数据</div><div class="kpi-value">-</div></div>';
        } else {
            const items = [
                ['最新份额', fmtShare(l.share) + '份', ''],
                ['最新价', l.close == null ? '-' : l.close.toFixed(3), ''],
                ['规模', fmtMoney(l.scale) + '元', ''],
                ['今日净流入', fmtMoney(l.flows.day.value) + '元', cls(l.flows.day.value)],
                ['近一周净流入', fmtMoney(l.flows.week.value) + '元', cls(l.flows.week.value)],
                ['近一月净流入', fmtMoney(l.flows.month.value) + '元', cls(l.flows.month.value)],
            ];
            kpiGrid.innerHTML = items.map(it =>
                '<div class="kpi-card"><div class="kpi-label">' + it[0] + '</div>' +
                '<div class="kpi-value ' + it[2] + '">' + it[1] + '</div></div>'
            ).join('');
        }

        if (data.shares && data.shares.length) {
            renderChart('detail', 'detailChart', lineOption(
                data.shares.map(p => p.date),
                data.shares.map(p => p.value),
                info.name,
                '#7c5cff'
            ));
        } else {
            const el = document.getElementById('detailChart');
            if (charts.detail) { charts.detail.dispose(); delete charts.detail; }
            el.innerHTML = '<div class="no-data">暂无份额序列</div>';
        }
    }

    // ─── 搜索 ───
    let searchTimer = null;
    function bindSearch() {
        const input = $('#searchInput');
        const panel = $('#searchResults');

        input.addEventListener('input', () => {
            const q = input.value.trim();
            clearTimeout(searchTimer);
            if (!q) { panel.classList.add('hidden'); return; }
            searchTimer = setTimeout(async () => {
                try {
                    const data = await api(API + '/etf?q=' + encodeURIComponent(q));
                    if (!data.rows.length) {
                        panel.innerHTML = '<div class="empty">无匹配标的</div>';
                    } else {
                        panel.innerHTML = data.rows.map(r =>
                            '<div class="item" data-code="' + esc(r.ts_code) + '">' +
                            '<span>' + esc(r.name) + '</span>' +
                            '<span class="code">' + esc(r.ts_code) + '</span></div>'
                        ).join('');
                        panel.querySelectorAll('.item').forEach(item => {
                            item.addEventListener('click', () => {
                                panel.classList.add('hidden');
                                openDetail(item.dataset.code);
                            });
                        });
                    }
                    panel.classList.remove('hidden');
                } catch (e) {
                    panel.classList.add('hidden');
                }
            }, 250);
        });

        document.addEventListener('click', (e) => {
            if (!e.target.closest('.search-box')) panel.classList.add('hidden');
        });
    }

    // ─── 事件绑定 ───
    function bindEvents() {
        $$('.flow-tabs .tab').forEach(btn => {
            btn.addEventListener('click', () => {
                state.tab = btn.dataset.tab;
                $$('.flow-tabs .tab').forEach(b => b.classList.toggle('active', b === btn));
                $$('.tab-pane').forEach(p => p.classList.toggle('active', p.id === 'tab-' + state.tab));
                if (state.tab === 'benchmark' && !state.benchCode) loadBenchmarks();
                if (state.tab === 'overview') loadOverview();
                if (state.tab === 'alerts') loadAlerts();
                setTimeout(() => {
                    Object.keys(charts).forEach(k => charts[k] && charts[k].resize());
                }, 50);
            });
        });

        $('#t0Toggle').addEventListener('change', (e) => {
            state.includeT0 = e.target.checked;
            loadOverview();
            if (state.tab === 'alerts') loadAlerts();
            if (state.tab === 'benchmark') {
                loadBenchmarks();
                if (state.benchCode) loadBenchDetail(state.benchCode);
            }
        });

        $$('#alertTypes .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                state.alertType = chip.dataset.type;
                $$('#alertTypes .chip').forEach(c => c.classList.toggle('active', c === chip));
                loadAlerts();
            });
        });

        $$('#trendRange .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                state.trendDays = parseInt(chip.dataset.days, 10);
                $$('#trendRange .chip').forEach(c => c.classList.toggle('active', c === chip));
                loadTrend();
            });
        });

        $$('.category-chips .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                state.category = chip.dataset.category || '';
                $$('.category-chips .chip').forEach(c =>
                    c.classList.toggle('active', (c.dataset.category || '') === state.category));
                loadOverview();
                if (state.tab === 'alerts') loadAlerts();
                if (state.tab === 'benchmark') {
                    loadBenchmarks();
                    if (state.benchCode) loadBenchDetail(state.benchCode);
                }
            });
        });

        $$('#alertAmount .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                state.alertMin = parseFloat(chip.dataset.amount) || 0;
                $$('#alertAmount .chip').forEach(c => c.classList.toggle('active', c === chip));
                loadAlerts();
            });
        });

        $('#exportAlerts').addEventListener('click', exportAlerts);

        $$('#benchRange .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                state.benchRange = chip.dataset.range;
                $$('#benchRange .chip').forEach(c => c.classList.toggle('active', c === chip));
                if (state.benchCode) loadBenchDetail(state.benchCode);
            });
        });

        $$('#detailRange .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                state.detailRange = chip.dataset.range;
                $$('#detailRange .chip').forEach(c => c.classList.toggle('active', c === chip));
                if (state.detailCode) openDetail(state.detailCode);
            });
        });

        $('#modalClose').addEventListener('click', closeModal);
        $('#detailModal').addEventListener('click', (e) => {
            if (e.target.id === 'detailModal') closeModal();
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closeModal();
        });

        window.addEventListener('resize', () => {
            Object.keys(charts).forEach(k => charts[k] && charts[k].resize());
        });

        bindSearch();
    }

    function closeModal() {
        $('#detailModal').classList.add('hidden');
        state.detailCode = null;
    }

    // ─── 启动 ───
    document.addEventListener('DOMContentLoaded', () => {
        bindEvents();
        loadOverview().catch(err => console.error('overview:', err));
    });
})();
