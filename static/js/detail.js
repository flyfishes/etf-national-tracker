/**
 * ETF 国家队量化看板 — 详情页逻辑
 */
(function () {
    'use strict';

    let chartInstance = null;
    let cachedData = null;

    // 从 URL 提取 ETF 代码
    const tsCode = window.location.pathname.split('/').pop();

    document.addEventListener('DOMContentLoaded', () => {
        document.title = `${tsCode} — ETF 详情`;
        document.getElementById('etfCode').textContent = tsCode;
        initChart();
        loadData(365);
        initTimeSelector();
    });

    function initTimeSelector() {
        document.querySelectorAll('.time-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                document.querySelectorAll('.time-btn').forEach(b => b.classList.remove('active'));
                btn.classList.add('active');
                loadData(parseInt(btn.dataset.days));
            });
        });
    }

    function initChart() {
        const el = document.getElementById('detailChart');
        el.innerHTML = '';
        chartInstance = echarts.init(el, null, { renderer: 'canvas' });
        window.addEventListener('resize', () => chartInstance && chartInstance.resize());
    }

    async function loadData(days) {
        try {
            const res = await fetch(`/api/detail/${tsCode}?days=${days}`);
            const data = await res.json();
            if (data.error) {
                document.getElementById('etfName').textContent = '未找到该 ETF';
                return;
            }
            cachedData = data;
            const nameEl = document.getElementById('etfName');
            if (data.stock_link) {
                const link = document.createElement('a');
                link.href = data.stock_link;
                link.target = '_blank';
                link.rel = 'noopener';
                link.title = '查看基金详情';
                link.textContent = data.info.name;
                nameEl.textContent = '';
                nameEl.appendChild(link);
            } else {
                nameEl.textContent = data.info.name;
            }
            document.title = `${tsCode} ${data.info.name} — ETF 详情`;
            renderChart(data);
            renderHolders(data);
        } catch (e) {
            console.error('Load error:', e);
        }
    }

    function fmtVolume(v) {
        if (v == null || isNaN(v)) return '-';
        const a = Math.abs(v);
        if (a >= 1e8) return (v / 1e8).toFixed(2) + ' 亿手';
        if (a >= 1e4) return (v / 1e4).toFixed(2) + ' 万手';
        return String(v);
    }

    function renderChart(data) {
        const indexPoints = (data.index && data.index.series) || [];
        const hasIndex = indexPoints.length > 0;

        // 合并价格 / 份额 / 对应指数日期轴
        const allDates = [...new Set([
            ...data.prices.map(d => d.date),
            ...data.shares.map(d => d.date),
            ...indexPoints.map(d => d.date),
        ])].sort();

        // 对齐数据
        const priceMap = {}, shareMap = {}, volMap = {}, idxMap = {};
        data.prices.forEach(d => {
            priceMap[d.date] = d.close;
            volMap[d.date] = d.volume;
        });
        data.shares.forEach(d => shareMap[d.date] = (d.total_share / 1e8).toFixed(2));
        indexPoints.forEach(d => idxMap[d.date] = d.close);

        const alignedPrices = allDates.map(d => priceMap[d] == null ? null : priceMap[d]);
        const alignedShares = allDates.map(d => shareMap[d] == null ? null : shareMap[d]);
        const alignedVolume = allDates.map(d => volMap[d] == null ? null : volMap[d]);
        const alignedIndex = allDates.map(d => idxMap[d] == null ? null : idxMap[d]);

        // 收盘价日涨跌标记: 相对前一交易日涨为红点, 跌为绿点
        const priceDots = [];
        let prevClose = null;
        alignedPrices.forEach((v) => {
            if (v == null) {
                priceDots.push(null);
                return;
            }
            if (prevClose != null && prevClose !== 0 && v !== prevClose) {
                priceDots.push({
                    value: v,
                    itemStyle: { color: v > prevClose ? '#ef4444' : '#22c55e' },
                });
            } else {
                priceDots.push(null);
            }
            prevClose = v;
        });

        // 上图: 价格 / 对应指数 / 份额; 下图: 成交量
        const volumeAxisIndex = hasIndex ? 3 : 2;

        const legendData = [{ name: '收盘价', textStyle: { color: '#06b6d4' } }];
        if (hasIndex) {
            legendData.push({ name: data.index.name + ' 指数', textStyle: { color: '#f59e0b' } });
        }
        legendData.push({ name: '总份额(亿份)', textStyle: { color: '#8b5cf6' } });
        legendData.push({ name: '成交量', textStyle: { color: '#64748b' } });

        const yAxis = [
            {
                type: 'value', gridIndex: 0, name: '价格(元)',
                nameTextStyle: { color: '#64748b', fontSize: 10 },
                axisLabel: { color: '#64748b', fontSize: 10 },
                splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
                axisLine: { show: false },
            },
            {
                type: 'value', gridIndex: 0, name: '份额(亿份)',
                nameTextStyle: { color: '#64748b', fontSize: 10 },
                axisLabel: { color: '#64748b', fontSize: 10 },
                splitLine: { show: false },
                axisLine: { show: false },
            },
        ];
        if (hasIndex) {
            yAxis.push({
                type: 'value', gridIndex: 0, name: '指数点位',
                nameTextStyle: { color: '#64748b', fontSize: 10 },
                axisLabel: { color: '#64748b', fontSize: 10 },
                splitLine: { show: false },
                axisLine: { show: false },
                scale: true,
            });
        }
        yAxis.push({
            type: 'value', gridIndex: 1, name: '成交量(手)',
            nameTextStyle: { color: '#64748b', fontSize: 10 },
            axisLabel: { color: '#64748b', fontSize: 9, formatter: v => fmtVolume(v) },
            splitLine: { show: false },
            axisLine: { show: false },
            splitNumber: 2,
        });

        const series = [
            {
                name: '收盘价', type: 'line', xAxisIndex: 0, yAxisIndex: 0,
                data: alignedPrices, smooth: true, showSymbol: false,
                lineStyle: { width: 2, color: '#06b6d4' },
                itemStyle: { color: '#06b6d4' },
                z: 10,
            },
            {
                name: '涨跌',
                type: 'scatter', xAxisIndex: 0, yAxisIndex: 0,
                data: priceDots, symbol: 'circle', symbolSize: 6,
                itemStyle: { color: '#94a3b8' },
                z: 12,
                tooltip: { show: false },
            },
        ];
        if (hasIndex) {
            series.push({
                name: data.index.name + ' 指数', type: 'line',
                xAxisIndex: 0, yAxisIndex: 2,
                data: alignedIndex, smooth: true, showSymbol: false, connectNulls: true,
                lineStyle: { width: 1.5, color: '#f59e0b' },
                itemStyle: { color: '#f59e0b' },
                z: 6,
            });
        }
        series.push({
            name: '总份额(亿份)', type: 'line', xAxisIndex: 0, yAxisIndex: 1,
            data: alignedShares, smooth: true, showSymbol: false,
            lineStyle: { width: 2, color: '#8b5cf6' },
            itemStyle: { color: '#8b5cf6' },
            areaStyle: {
                color: {
                    type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
                    colorStops: [
                        { offset: 0, color: 'rgba(139,92,246,0.2)' },
                        { offset: 1, color: 'rgba(139,92,246,0.01)' },
                    ],
                },
            },
            z: 5,
        });
        series.push({
            name: '成交量', type: 'bar', xAxisIndex: 1, yAxisIndex: volumeAxisIndex,
            data: alignedVolume,
            itemStyle: { color: 'rgba(100,116,139,0.55)' },
            barMaxWidth: 10,
        });

        chartInstance.setOption({
            backgroundColor: 'transparent',
            tooltip: {
                trigger: 'axis',
                backgroundColor: 'rgba(17,24,39,0.95)',
                borderColor: 'rgba(99,102,241,0.3)',
                textStyle: { color: '#f1f5f9', fontSize: 12 },
                axisPointer: { type: 'cross', crossStyle: { color: '#64748b' } },
                formatter: function (params) {
                    if (!params || !params.length) return '';
                    let html = params[0].axisValue + '<br>';
                    params.forEach(p => {
                        if (p.value == null || p.seriesName === '涨跌') return;
                        let v;
                        if (p.seriesName === '成交量') v = fmtVolume(p.value);
                        else if (p.seriesName === '总份额(亿份)') v = p.value + ' 亿份';
                        else if (p.seriesName === '收盘价') v = Number(p.value).toFixed(3) + ' 元';
                        else v = Number(p.value).toFixed(2);
                        html += p.marker + p.seriesName + ': ' + v + '<br>';
                    });
                    return html;
                },
            },
            legend: {
                data: legendData,
                top: 4,
                textStyle: { color: '#94a3b8', fontSize: 11 },
                icon: 'roundRect', itemWidth: 14, itemHeight: 3,
            },
            axisPointer: { link: [{ xAxisIndex: 'all' }] },
            grid: [
                { left: 70, right: 80, top: 50, height: '46%' },
                { left: 70, right: 80, top: '68%', bottom: 30 },
            ],
            xAxis: [
                {
                    type: 'category', gridIndex: 0, data: allDates,
                    axisLine: { lineStyle: { color: 'rgba(255,255,255,0.06)' } },
                    axisLabel: { show: false },
                    axisTick: { show: false },
                },
                {
                    type: 'category', gridIndex: 1, data: allDates,
                    axisLine: { lineStyle: { color: 'rgba(255,255,255,0.06)' } },
                    axisLabel: { color: '#64748b', fontSize: 10 },
                    axisTick: { show: false },
                },
            ],
            yAxis: yAxis,
            dataZoom: [{ type: 'inside', xAxisIndex: [0, 1], start: 0, end: 100 }],
            series: series,
        }, true);
    }

    function renderHolders(data) {
        // Report dates
        const rdEl = document.getElementById('reportDates');
        rdEl.innerHTML = `
            <span>📅 最新报告期: <strong>${data.latest_report_date || '-'}</strong></span>
            <span>📅 上期报告期: <strong>${data.prev_report_date || '-'}</strong></span>
        `;

        // Build prev map
        const prevMap = {};
        if (data.holders_prev) {
            data.holders_prev.forEach(h => {
                prevMap[h.holder_name] = h;
            });
        }

        const tbody = document.getElementById('holdersBody');
        if (!data.holders_latest || !data.holders_latest.length) {
            tbody.innerHTML = '<tr><td colspan="7" class="no-data">暂无持有人数据</td></tr>';
            return;
        }

        tbody.innerHTML = data.holders_latest.map((h, i) => {
            const prev = prevMap[h.holder_name];
            const prevAmt = prev ? (prev.hold_amount / 1e4).toFixed(2) : '-';
            const prevRatio = prev ? prev.hold_ratio.toFixed(2) : '-';
            const change = prev && prev.hold_amount > 0
                ? ((h.hold_amount - prev.hold_amount) / prev.hold_amount * 100).toFixed(2)
                : '新进';
            const changeCls = change === '新进' ? '' :
                parseFloat(change) > 0 ? 'val-up' : parseFloat(change) < 0 ? 'val-down' : 'val-neutral';
            const changeDisplay = change === '新进' ?
                '<span class="badge badge-new">✨ 新进</span>' :
                `<span class="${changeCls}">${parseFloat(change) > 0 ? '+' : ''}${change}%</span>`;
            const rowCls = h.is_nt ? 'nt-highlight' : '';

            return `<tr class="${rowCls}">
                <td>${i + 1}</td>
                <td class="holder-name" title="${h.holder_name}">
                    ${h.holder_name}
                    ${h.is_nt ? '<span class="badge badge-nt" style="margin-left:6px">国家队</span>' : ''}
                </td>
                <td>${(h.hold_amount / 1e4).toFixed(2)}</td>
                <td>${h.hold_ratio.toFixed(2)}</td>
                <td>${prevAmt}</td>
                <td>${prevRatio}</td>
                <td>${changeDisplay}</td>
            </tr>`;
        }).join('');
    }
})();
