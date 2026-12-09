'use strict';

/*
 * Inflation panel (Macro tab):
 *  - Reported US inflation: latest published values and the value before, via TradingView's public
 *    scanner (ECONOMICS: series). Each value shows the month it refers to.
 *  - Inflation expectations: 5Y and 10Y breakeven and the 5y5y forward, computed by the workflow from
 *    U.S. Treasury nominal and real (TIPS) yields (macro.json); plus TradingView's consumer series.
 *  - Calendar of upcoming US releases: TradingView's economic calendar widget.
 */

const INFL_POLL_MS = 10 * 60 * 1000;

// yoy / mom: scanner series with that value. momIndex: a price index whose last change is the MoM %.
const INFL_ROWS = [
    { label: 'CPI', hint: 'Consumer prices', yoy: 'USIRYY', mom: 'USIRMM' },
    { label: 'Core CPI', hint: 'Without food and energy', yoy: 'USCIR', mom: 'USCIRMM' },
    { label: 'PCE prices', hint: 'The measure the Fed targets', momIndex: 'USPCEPI' },
    { label: 'Core PCE prices', hint: 'Without food and energy', mom: 'USCPCEPIMM' },
    { label: 'Producer prices (PPI)', hint: 'Prices businesses receive', yoy: 'USPPIYY', mom: 'USPPIMM' },
    { label: 'Average hourly earnings', hint: 'Wages, from the jobs report', yoy: 'USAHEYY', mom: 'USAHE' },
];
const INFL_EXPECT_DAILY = [
    { key: 'BE5', label: '5-year breakeven', hint: 'Average inflation the bond market prices for the next 5 years' },
    { key: 'BE10', label: '10-year breakeven', hint: 'The same for the next 10 years' },
    { key: 'FWD5Y5Y', label: '5y5y forward', hint: 'Average inflation priced for the 5 years starting in 5 years' },
];
const INFL_SURVEY = { sym: 'USIE', label: 'Consumer survey', hint: 'TradingView series "US Inflation Expectations" (ECONOMICS:USIE)' };

const inflState = { quotes: new Map() };

const monthOf = (tsSec) => (tsSec ? new Date(tsSec * 1000).toLocaleString('en-US', { month: 'short', year: 'numeric', timeZone: 'UTC' }) : '');

async function pollInflation() {
    const syms = new Set([INFL_SURVEY.sym]);
    INFL_ROWS.forEach((r) => [r.yoy, r.mom, r.momIndex].forEach((s) => s && syms.add(s)));
    try {
        const j = await getJSON('https://scanner.tradingview.com/global/scan', {
            method: 'POST',
            headers: { 'Content-Type': 'text/plain' },
            body: JSON.stringify({ symbols: { tickers: [...syms].map((s) => `ECONOMICS:${s}`) }, columns: ['close', 'change_abs', 'change', 'time'] }),
        });
        inflState.quotes = new Map((j.data || []).map((r) => [r.s.split(':')[1], r.d]));
        $('infl-status').textContent = `TradingView · checked ${new Date().toISOString().slice(11, 16)} UTC`;
    } catch (e) {
        $('infl-status').textContent = `Published data unavailable (${e.message})`;
    }
    renderInflation();
}

// one value cell: the value, the month it refers to and the value before
function inflCell(sym, fromIndex = false) {
    const d = sym && inflState.quotes.get(sym);
    if (!d || d[0] === null) return '<td class="num muted">–</td>';
    const [close, changeAbs, changePct, time] = d;
    if (fromIndex) {
        return `<td class="num"><b>${fmt(changePct, 1)}%</b><div class="muted small">${monthOf(time)}</div></td>`;
    }
    const prev = changeAbs === null ? null : close - changeAbs;
    const was = prev === null ? '' : Math.abs(close - prev) < 0.05 ? ` · same as before` : ` · ${close > prev ? 'up' : 'down'} from ${fmt(prev, 1)}%`;
    return `<td class="num"><b>${fmt(close, 1)}%</b><div class="muted small">${monthOf(time)}${was}</div></td>`;
}

function renderInflation() {
    if (!$('infl-reported')) return;
    $('infl-reported').innerHTML = `<table class="data-table infl-table">
        <thead><tr><th>US data</th><th class="num">vs a year ago</th><th class="num">vs month before</th></tr></thead>
        <tbody>${INFL_ROWS.map((r) => `<tr>
            <td><b>${r.label}</b><div class="muted small">${r.hint}</div></td>
            ${r.yoy ? inflCell(r.yoy) : '<td class="num muted">–</td>'}
            ${r.momIndex ? inflCell(r.momIndex, true) : inflCell(r.mom)}
        </tr>`).join('')}</tbody></table>`;

    const daily = (typeof macroState !== 'undefined' && macroState.daily) || {};
    const periods = [['1W', 7], ['1M', 30], ['3M', 91]];
    const rows = INFL_EXPECT_DAILY.map((r) => {
        const s = daily[r.key];
        if (!s || !s.points.length) return `<tr><td><b>${r.label}</b><div class="muted small">${r.hint}</div></td><td class="num muted" colspan="4">loading</td></tr>`;
        const [lastDate, last] = s.points[s.points.length - 1];
        const base = Date.parse(lastDate);
        const cells = periods.map(([, days]) => {
            const past = dailyValueAt(s.points, new Date(base - days * 86400000).toISOString().slice(0, 10));
            if (past === null) return '<td class="num muted">–</td>';
            const bp = (last - past) * 100;
            return `<td class="num ${bp >= 0 ? 'up' : 'down'}">${fmtSigned(bp, 0)} bp</td>`;
        }).join('');
        return `<tr><td><b>${r.label}</b><div class="muted small">${r.hint}</div></td>
            <td class="num"><b>${fmt(last, 2)}%</b><div class="muted small">${lastDate}</div></td>${cells}</tr>`;
    });
    const sv = inflState.quotes.get(INFL_SURVEY.sym);
    if (sv && sv[0] !== null) {
        const prev = sv[1] === null ? null : sv[0] - sv[1];
        rows.push(`<tr><td><b>${INFL_SURVEY.label}</b><div class="muted small">${INFL_SURVEY.hint}</div></td>
            <td class="num"><b>${fmt(sv[0], 1)}%</b><div class="muted small">${monthOf(sv[3])}</div></td>
            <td class="num muted small" colspan="3">${prev === null ? '' : `before: ${fmt(prev, 1)}%`}</td></tr>`);
    }
    $('infl-expect').innerHTML = `<table class="data-table infl-table">
        <thead><tr><th>Expected inflation</th><th class="num">Last</th>${periods.map(([p]) => `<th class="num">${p}</th>`).join('')}</tr></thead>
        <tbody>${rows.join('')}</tbody></table>`;
}

// TradingView's economic calendar widget: US releases of medium and high importance
function loadEconomicCalendar() {
    const host = $('econ-calendar');
    host.innerHTML = '<div class="tradingview-widget-container__widget"></div>';
    const s = document.createElement('script');
    s.src = 'https://s3.tradingview.com/external-embedding/embed-widget-events.js';
    s.async = true;
    s.textContent = JSON.stringify({
        colorTheme: 'light', isTransparent: true, width: '100%', height: '100%', locale: 'en',
        importanceFilter: '0,1', countryFilter: 'us',
    });
    s.onerror = () => { host.innerHTML = '<div class="empty">The calendar could not be loaded.</div>'; };
    host.appendChild(s);
}

function startInflation() {
    pollInflation();
    loadEconomicCalendar();
    setInterval(() => { if (document.visibilityState === 'visible') pollInflation(); }, INFL_POLL_MS);
}
