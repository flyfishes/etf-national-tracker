/**
 * ETF 国家队量化看板 — 历史估值页逻辑
 */
(function () {
    'use strict';

    const WINDOW_LABELS = { '3y': '近 3 年', '5y': '近 5 年', '10y': '近 10 年', all: '全部历史' };
    const LEVEL_LABELS = { low: '低估', mid: '中性', high: '高估' };

    let currentWindow = '5y';
    let rows = [];
    let sortKey = 'ts_code';
    let sortDir = 1;
    let selectedIndex = null;
    let selectedTsCode = null;
    let chartInstance = null;

    document.addEventListener('DOMContentLoaded', () => {
        bindWindowSelector();
        bindSort();
        loadTable();
    });

    // ─── 工具 ───
    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[c]));
    }

    function fmtNum(value, digits) {
        return value == null ? '—' : Number(value).toFixed(digits == null ? 2 : digits);
    }

    function fmtPctCell(pct, level) {
        if (pct == null) return '<span class="val-neutral">—</span>';
        const cls = level === 'low' ? 'val-down' : level === 'high' ? 'val-up' : 'val-neutral';
        const badge = level ? `<span class="valuation-badge ${level}">${LEVEL_LABELS[level]}</span>` : '';
        return `<span class="${cls}">${pct.toFixed(1)}%</span> ${badge}`;
    }

    // ─── 窗口切换 ───
    function bindWindowSelector() {
        document.querySelectorAll('#windowSelector .time-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                if (btn.dataset.window === currentWindow) return;
                document.querySelectorAll('#windowSelector .time-btn').forEach(b => b.classList.remove('active'));
                btn.classList.add('active');
                currentWindow = btn.dataset.window;
                loadTable();
            });
        });
    }

    // ─── 表格排序 ───
    function bindSort() {
        document.querySelectorAll('#valuationTable thead th[data-sort]').forEach(th => {
            th.addEventListener('click', () => {
                const key = th.dataset.sort;
                if (sortKey === key) {
                    sortDir = -sortDir;
                } else {
                    sortKey = key;
                    sortDir = 1;
                }
                renderTable();
            });
        });
    }

    // ─── 加载表格 ───
    async function loadTable() {
        try {
            const res = await fetch(`/api/valuation/table?window=${currentWindow}`);
            const data = await res.json();
            rows = data.data || [];
            document.getElementById('latestDate').textContent =
                data.latest_date ? `估值数据 ${data.latest_date}` : '暂无估值数据';
            renderTable();
            if (selectedIndex) loadDetail(selectedIndex);
        } catch (e) {
            console.error('valuation table load error:', e);
            document.getElementById('valuationBody').innerHTML =
                '<tr><td colspan="8" class="no-data">加载失败，请稍后重试</td></tr>';
        }
    }

    function renderTable() {
        const tbody = document.getElementById('valuationBody');
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="no-data">暂无估值数据，请先在任务管理中运行估值采集</td></tr>';
            return;
        }

        const sorted = rows.slice().sort((a, b) => {
            const av = a[sortKey], bv = b[sortKey];
            if (av == null && bv == null) return 0;
            if (av == null) return 1;
            if (bv == null) return -1;
            if (typeof av === 'number' && typeof bv === 'number') return (av - bv) * sortDir;
            return String(av).localeCompare(String(bv), 'zh-CN') * sortDir;
        });

        tbody.innerHTML = sorted.map(r => `
            <tr data-index="${esc(r.index_code || '')}" data-row="${esc(r.ts_code)}"
                class="${r.ts_code === selectedTsCode ? 'row-active' : ''}">
                <td><a class="code-link" href="/detail/${esc(r.ts_code)}">${esc(r.ts_code)}</a></td>
                <td class="name-col">${esc(r.name)}</td>
                <td>${r.index_code ? `${esc(r.index_name)} <span class="val-neutral">${esc(r.index_code)}</span>` : '<span class="val-neutral">—</span>'}</td>
                <td>${fmtNum(r.pe)}</td>
                <td>${fmtPctCell(r.pe_pct, r.pe_level)}</td>
                <td>${fmtNum(r.pb, 3)}</td>
                <td>${fmtPctCell(r.pb_pct, r.pb_level)}</td>
                <td>${esc(r.data_date || '—')}</td>
            </tr>
        `).join('');

        tbody.querySelectorAll('tr[data-index]').forEach(tr => {
            tr.addEventListener('click', () => {
                const code = tr.dataset.index;
                if (!code) return;
                selectedIndex = code;
                selectedTsCode = tr.dataset.row;
                tbody.querySelectorAll('tr').forEach(x => x.classList.remove('row-active'));
                tr.classList.add('row-active');
                loadDetail(code);
            });
            // 点击代码跳转详情页, 不触发切换走势图
            tr.querySelectorAll('a.code-link').forEach(a => {
                a.addEventListener('click', e => e.stopPropagation());
            });
        });

        // 表头排序标记
        document.querySelectorAll('#valuationTable thead th[data-sort]').forEach(th => {
            th.classList.remove('sorted-asc', 'sorted-desc');
            if (th.dataset.sort === sortKey) {
                th.classList.add(sortDir > 0 ? 'sorted-asc' : 'sorted-desc');
            }
        });

        // 首次加载默认选中第一只有估值数据的指数, 页面顶部直接展示曲线
        if (!selectedIndex) {
            const first = sorted.find(r => r.index_code);
            if (first) {
                selectedIndex = first.index_code;
                selectedTsCode = first.ts_code;
                const tr = tbody.querySelector(`tr[data-row="${first.ts_code}"]`);
                if (tr) tr.classList.add('row-active');
            }
        }
    }

    // ─── 详情曲线 ───
    async function loadDetail(indexCode) {
        try {
            const res = await fetch(`/api/valuation/${encodeURIComponent(indexCode)}?window=${currentWindow}`);
            const data = await res.json();
            if (data.error) {
                showNoData(data.error);
                return;
            }
            document.getElementById('chartTitle').textContent =
                `${data.index_name}（${data.index_code}）估值走势 · ${WINDOW_LABELS[currentWindow]}`;
            renderStats(data);
            renderChart(data);
        } catch (e) {
            console.error('valuation detail load error:', e);
            showNoData('加载失败');
        }
    }

    function statChip(label, color, value, pct, level) {
        const levelText = level ? ` · ${LEVEL_LABELS[level]}` : '';
        const pctText = pct == null ? '—' : `${pct.toFixed(1)}%${levelText}`;
        return `<span class="stat-chip">
            <span class="stat-label">${label}</span>
            <span class="stat-value" style="color:${color}">${value}</span>
            <span class="stat-pct">分位 ${pctText}</span>
        </span>`;
    }

    function renderStats(data) {
        const pbPart = data.pb.current == null
            ? statChip('PB', '#8b5cf6', '—', null, null)
            : statChip('PB', '#8b5cf6', data.pb.current.toFixed(3), data.pb.pct, data.pb.level);
        document.getElementById('chartStats').innerHTML =
            statChip('PE-TTM', '#06b6d4', data.pe.current == null ? '—' : data.pe.current.toFixed(2), data.pe.pct, data.pe.level) +
            pbPart;
    }

    function ensureChart() {
        const el = document.getElementById('valuationChart');
        if (chartInstance) {
            chartInstance.dispose();
            chartInstance = null;
        }
        el.innerHTML = '';
        chartInstance = echarts.init(el, null, { renderer: 'canvas' });
        window.addEventListener('resize', () => chartInstance && chartInstance.resize());
        return chartInstance;
    }

    function showNoData(message) {
        if (chartInstance) {
            chartInstance.dispose();
            chartInstance = null;
        }
        document.getElementById('valuationChart').innerHTML =
            `<div class="no-data">${esc(message || '暂无估值数据')}</div>`;
        document.getElementById('chartStats').innerHTML = '';
    }

    function renderChart(data) {
        const pe = data.series.pe || [];
        const pb = data.series.pb || [];
        if (!pe.length && !pb.length) {
            showNoData('暂无估值数据');
            return;
        }

        const chart = ensureChart();
        const allDates = [...new Set([...pe.map(p => p.date), ...pb.map(p => p.date)])].sort();
        const peMap = {}; pe.forEach(p => { peMap[p.date] = p.value; });
        const pbMap = {}; pb.forEach(p => { pbMap[p.date] = p.value; });

        chart.setOption({
            backgroundColor: 'transparent',
            tooltip: {
                trigger: 'axis',
                backgroundColor: 'rgba(17,24,39,0.95)',
                borderColor: 'rgba(99,102,241,0.3)',
                textStyle: { color: '#f1f5f9', fontSize: 12 },
            },
            legend: {
                data: [
                    { name: 'PE-TTM', textStyle: { color: '#06b6d4' } },
                    { name: 'PB', textStyle: { color: '#8b5cf6' } },
                ],
                top: 4,
                textStyle: { color: '#94a3b8', fontSize: 11 },
                icon: 'roundRect', itemWidth: 14, itemHeight: 3,
            },
            grid: { left: 70, right: 80, top: 50, bottom: 76 },
            xAxis: {
                type: 'category', data: allDates,
                axisLine: { lineStyle: { color: 'rgba(255,255,255,0.06)' } },
                axisLabel: { color: '#64748b', fontSize: 10 },
                axisTick: { show: false },
            },
            yAxis: [
                {
                    type: 'value', name: 'PE-TTM', scale: true,
                    nameTextStyle: { color: '#64748b', fontSize: 10 },
                    axisLabel: { color: '#64748b', fontSize: 10 },
                    splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
                    axisLine: { show: false },
                },
                {
                    type: 'value', name: 'PB', scale: true,
                    nameTextStyle: { color: '#64748b', fontSize: 10 },
                    axisLabel: { color: '#64748b', fontSize: 10 },
                    splitLine: { show: false },
                    axisLine: { show: false },
                },
            ],
            dataZoom: [
                { type: 'inside', start: 0, end: 100 },
                {
                    type: 'slider', start: 0, end: 100,
                    height: 22, bottom: 10,
                    borderColor: 'rgba(255,255,255,0.08)',
                    backgroundColor: 'rgba(255,255,255,0.02)',
                    fillerColor: 'rgba(99,102,241,0.18)',
                    handleStyle: { color: '#6366f1', borderColor: '#6366f1' },
                    moveHandleStyle: { color: '#6366f1' },
                    dataBackground: {
                        lineStyle: { color: 'rgba(148,163,184,0.35)' },
                        areaStyle: { color: 'rgba(148,163,184,0.08)' },
                    },
                    selectedDataBackground: {
                        lineStyle: { color: '#06b6d4' },
                        areaStyle: { color: 'rgba(6,182,212,0.12)' },
                    },
                    textStyle: { color: '#64748b', fontSize: 10 },
                    labelFormatter: (value, valueStr) => valueStr,
                },
            ],
            series: [
                {
                    name: 'PE-TTM', type: 'line', yAxisIndex: 0,
                    data: allDates.map(d => peMap[d] == null ? null : peMap[d]),
                    smooth: true, showSymbol: false, connectNulls: true,
                    lineStyle: { width: 2, color: '#06b6d4' },
                    itemStyle: { color: '#06b6d4' },
                    z: 10,
                },
                {
                    name: 'PB', type: 'line', yAxisIndex: 1,
                    data: allDates.map(d => pbMap[d] == null ? null : pbMap[d]),
                    smooth: true, showSymbol: false, connectNulls: true,
                    lineStyle: { width: 2, color: '#8b5cf6' },
                    itemStyle: { color: '#8b5cf6' },
                    z: 5,
                },
            ],
        }, true);
    }
})();
