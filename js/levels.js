'use strict';

/*
 * Price levels: how much gold traded at each $1 price level and how long the price stayed there,
 * and how each whole-dollar level was tested (held, or broken through).
 *
 * Data: every trade of OKX's XAU/USDT perpetual with its aggressor side. The perp trades in USDT a
 * few dollars away from spot, so each trade is shifted by its minute's perp-minus-index gap onto the
 * OKX XAU/USD index (the price of the live chart) before it is counted at a $1 level.
 *  - levels.json (workflow, every 15 min): minute rows for 36 h, hourly rows for 8 days
 *  - live: trades after the file's end are fetched here every 15 s. The newest page first, then older
 *    pages a few at a time until the file's end is reached, so a slow or failed request never throws
 *    away what was already fetched.
 * OKX is a small venue (roughly 1/200 of COMEX volume): this shows where OKX traders traded.
 */

const LV_INST = 'XAU-USDT-SWAP';
const LV_POLL_MS = 15000;
const LV_FILE_REFRESH_MS = 5 * 60 * 1000;
const LV_LIVE_MAX_MIN = 100;     // live catch-up covers at most this many minutes (one candle request)
const LV_FORWARD_PAGES = 30;     // newest trades: pages back to the trades held (100 trades per page)
const LV_BACKFILL_PAGES = 8;     // older trades: pages per poll until the file's end is reached
const LV_FILE_RETRY_MS = 60000;  // levels.json missing: try again after this
const LV_CONFIRM = 0.5;          // broken: a minute closes $0.50 beyond the level
const LV_TOUCH = 0.15;           // touch: the price comes within $0.15 of the level
const LV_GIVE_UP = 2;            // held: the price closes $2 back on its own side
const LV_TEST_HOURS = 24;
const LV_TESTS_SHOWN = 12;
const LV_PERIODS = { '4h': { label: '4 h', hours: 4 }, '24h': { label: '24 h', hours: 24 }, '1W': { label: '1 week', hours: 168 } };

const lvState = {
    file: null,            // levels.json
    fileTriedAt: 0,
    trades: new Map(),     // live trades: tradeId -> [ts, px, sz, side], one unbroken run back from the newest
    newestId: null,        // newest and oldest trade of that run
    oldestId: null,
    oldestTs: Infinity,
    liveFrom: 0,           // live rows should start here (the file's end)
    rowsFrom: 0,           // live rows start here (later than liveFrom while older trades are still loading)
    liveRows: [],
    fp: null,              // footprint for the chosen period: Map level -> [buy, sell, seconds]
    tests: null,
    error: '',
    busy: false,
};

// Same calculation as build_minute_rows() in extras.py.
function buildMinuteRows(trades, perp, index, ozPerContract, endMs) {
    const basis = new Map();
    for (const [m, bar] of index) if (perp.has(m)) basis.set(m, perp.get(m)[2] - bar[2]);
    let last = basis.size ? basis.get(Math.min(...basis.keys())) : null;
    const cells = new Map();
    trades.forEach(([ts, px, sz, side], i) => {
        const m = Math.floor(ts / 60000) * 60000;
        const b = basis.has(m) ? basis.get(m) : last;
        if (b === null) return;
        last = b;
        const lvl = Math.floor(px - b);
        if (!cells.has(m)) cells.set(m, new Map());
        const cell = cells.get(m).get(lvl) || [0, 0, 0];
        cell[side === 'buy' ? 0 : 1] += sz * ozPerContract;
        const next = i + 1 < trades.length ? trades[i + 1][0] : endMs;
        cell[2] += Math.min(60, (Math.min(next, endMs) - ts) / 1000);
        cells.get(m).set(lvl, cell);
    });
    return [...index.keys()].sort((a, b) => a - b).map((m) => {
        const [high, low, close] = index.get(m);
        const levels = [...(cells.get(m) || new Map()).entries()]
            .map(([lvl, c]) => [lvl, c[0], c[1], c[2]]).sort((a, b) => a[0] - b[0]);
        return [m, high, low, close, levels];
    });
}

function lvAllRows() {
    const fileRows = lvState.file ? lvState.file.minutes.filter((r) => r[0] < lvState.liveFrom) : [];
    return fileRows.concat(lvState.liveRows.filter((r) => r[0] >= lvState.liveFrom));
}

// ---------------------------------------------------------------- loading

// One retry: on a phone a single slow request is common and should not cost the whole update.
async function lvGet(url, timeoutMs = 10000) {
    try {
        return await getJSON(url, {}, timeoutMs);
    } catch (e) {
        await new Promise((r) => setTimeout(r, 1000));
        return getJSON(url, {}, timeoutMs);
    }
}

async function lvLoadFile() {
    lvState.fileTriedAt = Date.now();
    try {
        lvState.file = await getJSON(`levels.json?t=${Date.now()}`, {}, 15000);
    } catch (e) {
        // not there yet (first workflow run) or a failed reload: keep the copy held, if any
    }
    const fileEnd = lvState.file ? lvState.file.until_ms : 0;
    lvState.liveFrom = Math.floor(Math.max(fileEnd, Date.now() - LV_LIVE_MAX_MIN * 60000) / 60000) * 60000;
    for (const [id, t] of lvState.trades) if (t[0] < lvState.liveFrom) lvState.trades.delete(id);
}

const lvPage = async (after) => (await lvGet(`${OKX}/market/history-trades?instId=${LV_INST}&limit=100${after ? `&type=1&after=${after}` : ''}`)).data || [];
const lvAdd = (t) => lvState.trades.set(Number(t.tradeId), [Number(t.ts), Number(t.px), Number(t.sz), t.side]);

async function lvFetchTrades() {
    // 1. newest trades, back to the newest one held. Kept only once they connect to it: a gap in the
    //    middle would count as "nothing traded". Not connected within the page limit (tab was in the
    //    background a long time): start a new run from these pages.
    const fresh = [];
    let connected = false;
    for (let i = 0; i < LV_FORWARD_PAGES; i++) {
        const page = await lvPage(fresh.length ? fresh[fresh.length - 1].tradeId : '');
        if (!page.length) break;
        fresh.push(...page);
        if (lvState.newestId === null) break; // no run yet: one page starts it
        if (Number(page[page.length - 1].tradeId) <= lvState.newestId) { connected = true; break; }
    }
    if (fresh.length) {
        if (!connected) {
            lvState.trades.clear();
            lvState.oldestId = Number(fresh[fresh.length - 1].tradeId);
            lvState.oldestTs = Number(fresh[fresh.length - 1].ts);
        }
        fresh.forEach(lvAdd);
        lvState.newestId = Number(fresh[0].tradeId);
    }
    // 2. older trades, back to the file's end, a few pages per poll; each page is kept as it arrives
    for (let i = 0; i < LV_BACKFILL_PAGES && lvState.oldestId !== null && lvState.oldestTs >= lvState.liveFrom; i++) {
        const page = await lvPage(String(lvState.oldestId));
        if (!page.length) { lvState.oldestTs = 0; break; } // no older trades exist
        page.forEach(lvAdd);
        lvState.oldestId = Number(page[page.length - 1].tradeId);
        lvState.oldestTs = Number(page[page.length - 1].ts);
    }
}

async function lvPollLive() {
    if (lvState.busy) return;
    lvState.busy = true;
    try {
        if (Date.now() - lvState.fileTriedAt > (lvState.file ? LV_FILE_REFRESH_MS : LV_FILE_RETRY_MS)) {
            await lvLoadFile();
            lvRecompute();
        }
        await lvFetchTrades();
        if (lvState.oldestId === null) throw new Error('no trades returned');
        // live rows start at the first complete minute of the trades held
        lvState.rowsFrom = lvState.oldestTs < lvState.liveFrom ? lvState.liveFrom : Math.ceil(lvState.oldestTs / 60000) * 60000;
        const minutes = Math.min(100, Math.ceil((Date.now() - lvState.rowsFrom) / 60000) + 2);
        const bars = async (path, inst) => new Map(((await lvGet(`${OKX}/market/${path}?instId=${inst}&bar=1m&limit=${minutes}`)).data || [])
            .filter((r) => Number(r[0]) >= lvState.rowsFrom).map((r) => [Number(r[0]), [Number(r[2]), Number(r[3]), Number(r[4])]]));
        const [perp, index] = await Promise.all([bars('candles', LV_INST), bars('index-candles', SPOT_INST)]);
        const trades = [...lvState.trades.values()].filter((t) => t[0] >= lvState.rowsFrom).sort((a, b) => a[0] - b[0]);
        lvState.liveRows = buildMinuteRows(trades, perp, index, okxContractOz, Date.now());
        lvState.error = '';
    } catch (e) {
        lvState.error = `live update failed (${e.message}), retrying`;
    } finally {
        lvState.busy = false;
    }
    lvRecompute();
    // still loading older trades: carry on right away instead of waiting for the next 15 s tick
    if (!lvState.error && lvState.oldestId !== null && lvState.oldestTs >= lvState.liveFrom && document.visibilityState === 'visible') setTimeout(lvPollLive, 300);
}

// ---------------------------------------------------------------- analysis

function lvFootprint(rows) {
    const p = LV_PERIODS[settings.lvPeriod] || LV_PERIODS['24h'];
    const since = Date.now() - p.hours * 3600000;
    const fp = new Map();
    const add = (lvl, buy, sell, secs) => {
        const c = fp.get(lvl) || [0, 0, 0];
        c[0] += buy; c[1] += sell; c[2] += secs;
        fp.set(lvl, c);
    };
    if (p.hours > 36 && lvState.file) {
        // longer than the minute rows: hourly rows from the file, then the live minutes
        lvState.file.hours.forEach(([h, lvl, buy, sell, secs]) => { if (h >= since && h < lvState.liveFrom) add(lvl, buy, sell, secs); });
        rows.forEach((r) => { if (r[0] >= lvState.liveFrom) r[4].forEach((c) => add(...c)); });
    } else {
        rows.forEach((r) => { if (r[0] >= since) r[4].forEach((c) => add(...c)); });
    }
    return fp;
}

// Tests of whole-dollar levels. Resistance at L: the price is in the dollar below L ([L-1, L)) and
// either breaks through (a minute closes at L + 0.50 or higher) or gives up (closes below L - 2).
// Support mirrored. Measured per test: duration, volume in that dollar, touches of L.
function lvLevelTests(rows) {
    const since = Date.now() - LV_TEST_HOURS * 3600000;
    const use = rows.filter((r) => r[0] >= since - 2 * 3600000); // lead-in so tests running at the window start are complete
    const events = [];
    const active = [];
    if (!use.length) return { events, active };
    const lo = Math.floor(Math.min(...use.map((r) => r[2])));
    const hi = Math.ceil(Math.max(...use.map((r) => r[1])));
    for (let L = lo; L <= hi; L++) {
        for (const up of [true, false]) {
            const band = up ? L - 1 : L;
            let armed = null;
            let t = null;
            for (const [ts, high, low, close, cells] of use) {
                if (armed === null) armed = up ? close < L : close > L;
                if (!armed) {
                    if (up ? close < L - 1 : close > L + 1) armed = true; // back on its side after a break
                    continue;
                }
                if (!t) {
                    if (up ? high < L - 1 : low > L + 1) continue; // not in the dollar next to L yet
                    t = { level: L, up, start: ts, buy: 0, sell: 0, secs: 0, touches: 0, near: false };
                }
                const cell = cells.find((c) => c[0] === band);
                if (cell) { t.buy += cell[1]; t.sell += cell[2]; t.secs += cell[3]; }
                if ((up ? L - high : low - L) <= LV_TOUCH && !t.near) { t.touches += 1; t.near = true; }
                if ((up ? L - close : close - L) >= 0.5) t.near = false;
                const broke = up ? close >= L + LV_CONFIRM : close <= L - LV_CONFIRM;
                const gaveUp = up ? close < L - LV_GIVE_UP : close > L + LV_GIVE_UP;
                if (broke || gaveUp) {
                    t.end = ts;
                    t.result = broke ? 'broke' : 'held';
                    if (ts >= since) events.push(t);
                    t = null;
                    armed = !broke;
                }
            }
            if (t) active.push(t);
        }
    }
    // the hardest-fought tests (most traded in the dollar next to the level), listed by time
    const minutes = (e) => (e.end - e.start) / 60000 + 1;
    const shown = events.filter((e) => (e.result === 'broke' ? minutes(e) >= 3 || e.touches >= 2 : e.touches >= 1))
        .sort((a, b) => (b.buy + b.sell) - (a.buy + a.sell)).slice(0, LV_TESTS_SHOWN)
        .sort((a, b) => b.end - a.end);
    return { events: shown, active };
}

function lvRecompute() {
    const rows = lvAllRows();
    lvState.fp = lvFootprint(rows);
    lvState.tests = lvLevelTests(rows);
    renderLevelsPanel(rows);
}

// ---------------------------------------------------------------- panel

const lvOz = (x) => fmt(x, x >= 100 ? 0 : 1);

function renderLevelsPanel(rows) {
    const p = LV_PERIODS[settings.lvPeriod] || LV_PERIODS['24h'];
    $('levels-busy-title').textContent = `Busiest levels, ${p.label}`;
    const last = rows[rows.length - 1];
    const spot = state.spot || (last && last[3]);
    const loading = lvState.rowsFrom > lvState.liveFrom
        ? `loading older trades, ${Math.round((lvState.rowsFrom - lvState.liveFrom) / 60000)} min to go` : '';
    $('levels-asof').textContent = lvState.error || loading || (last ? `through ${utcTime(last[0] / 1000 + 60)} UTC` : '');

    // right now: the current dollar, how long the price has closed in it, and tests of its two edges
    const nowEl = $('levels-now');
    if (!spot || !rows.length) {
        nowEl.innerHTML = '<div class="empty">Loading trades…</div>';
    } else {
        const band = Math.floor(spot);
        let since = null;
        let buy = 0, sell = 0;
        for (let i = rows.length - 1; i >= 0; i--) {
            const r = rows[i];
            if (Math.floor(r[3]) !== band) break;
            since = r[0];
            const c = r[4].find((x) => x[0] === band);
            if (c) { buy += c[1]; sell += c[2]; }
        }
        const mins = since === null ? 0 : Math.round((rows[rows.length - 1][0] - since) / 60000) + 1;
        const edge = (L, up) => {
            const t = lvState.tests.active.find((a) => a.level === L && a.up === up);
            if (!t || !t.touches) return `<span class="muted">not touched yet in this test</span>`;
            const m = Math.round((Date.now() - t.start) / 60000);
            return `touched <b>${t.touches}×</b> in ${m} min, not broken; ${lvOz(t.buy + t.sell)} oz traded in the dollar next to it`;
        };
        nowEl.innerHTML = `<div class="lv-now">
            <div class="lv-now-head"><b>${fmt(band, 0)} – ${fmt(band + 1, 0)}</b>
                <span class="muted">${since === null ? 'price just arrived' : `closing in this dollar for ${mins} min`}</span></div>
            <div class="lv-now-line">${buy + sell < 0.05 ? 'Traded here meanwhile: nothing yet'
                : `Traded here meanwhile: <b>${lvOz(buy + sell)} oz</b>
                <span class="up">${lvOz(buy)} aggr. buys</span> / <span class="down">${lvOz(sell)} aggr. sells</span>`}</div>
            <div class="lv-now-line">Above, ${fmt(band + 1, 0)}: ${edge(band + 1, true)}</div>
            <div class="lv-now-line">Below, ${fmt(band, 0)}: ${edge(band, false)}</div>
        </div>`;
    }

    // tests of the last 24 h
    const ev = lvState.tests.events;
    $('levels-tests').innerHTML = ev.length ? `<table class="data-table lv-tests">
        <thead><tr><th>Time</th><th class="num">Level</th><th>Result</th><th class="num">Min</th><th class="num" title="Ounces traded in the dollar next to the level during the test: aggressive buys / sells">Traded, oz</th><th class="num">Touches</th></tr></thead>
        <tbody>${ev.map((e) => {
            const mins = Math.round((e.end - e.start) / 60000) + 1;
            const res = e.result === 'broke'
                ? `<span class="${e.up ? 'up' : 'down'}">Broke ${e.up ? 'up' : 'down'}</span>`
                : `<span class="muted">Held: ${e.up ? 'resistance' : 'support'}</span>`;
            return `<tr><td>${utcTime(e.end / 1000)}</td><td class="num"><b>${fmt(e.level, 0)}</b></td><td>${res}</td>
                <td class="num">${mins}</td>
                <td class="num">${lvOz(e.buy + e.sell)} <span class="muted small">(${lvOz(e.buy)} / ${lvOz(e.sell)})</span></td>
                <td class="num">${e.touches}</td></tr>`;
        }).join('')}</tbody></table>`
        : '<div class="empty">No level tests yet.</div>';

    // busiest levels of the chosen period, shown top to bottom by price
    const top = [...lvState.fp.entries()].sort((a, b) => (b[1][0] + b[1][1]) - (a[1][0] + a[1][1])).slice(0, 10)
        .sort((a, b) => b[0] - a[0]);
    const max = Math.max(1, ...top.map(([, c]) => c[0] + c[1]));
    $('levels-busy').innerHTML = top.length ? `<table class="data-table">
        <thead><tr><th>Level</th><th class="num">Aggr. buys</th><th class="num">Aggr. sells</th><th class="num">Delta</th><th class="num">Time there</th><th class="lv-bar-cell"></th></tr></thead>
        <tbody>${top.map(([lvl, [b, s, secs]]) => `<tr class="${spot && Math.floor(spot) === lvl ? 'lv-current' : ''}">
            <td><b>${fmt(lvl, 0)}</b></td><td class="num up">${lvOz(b)}</td><td class="num down">${lvOz(s)}</td>
            <td class="num ${b >= s ? 'up' : 'down'}">${fmtSigned(b - s, b - s >= 100 || s - b >= 100 ? 0 : 1)}</td>
            <td class="num">${secs >= 3600 ? `${fmt(secs / 3600, 1)} h` : `${Math.round(secs / 60)} min`}</td>
            <td class="lv-bar-cell"><span class="zone-bar"><span class="zb-buy" style="width:${(b / max) * 100}%"></span><span class="zb-sell" style="width:${(s / max) * 100}%"></span></span></td>
        </tr>`).join('')}</tbody></table>`
        : '<div class="empty">No trades yet.</div>';
}

// ---------------------------------------------------------------- chart layer

// Called by the chart overlay loop in market.js: bars from the left edge (the newest candles are on
// the right), next to the volume profile when that is shown too. Green = aggressive buys, red =
// aggressive sells, one bar per $1 (or several dollars when zoomed out).
function drawFootprint(ctx, paneWidth, paneHeight) {
    if (!settings.layers.footprint || !lvState.fp || !lvState.fp.size || !state.series || !state.spot) return;
    const y = (p) => state.series.priceToCoordinate(p);
    const a = y(state.spot), b = y(state.spot + 1);
    if (a === null || b === null) return;
    const step = Math.max(1, Math.ceil(4 / Math.max(0.01, Math.abs(a - b)))); // a bar at least 4 px tall
    const groups = new Map();
    for (const [lvl, [buy, sell]] of lvState.fp) {
        const k = Math.floor(lvl / step) * step;
        const g = groups.get(k) || [0, 0];
        g[0] += buy; g[1] += sell;
        groups.set(k, g);
    }
    const max = Math.max(...[...groups.values()].map((g) => g[0] + g[1]));
    const maxLen = Math.min(180, paneWidth * 0.22);
    const x0 = settings.layers.vp && typeof vpState !== 'undefined' && vpState.profile ? Math.min(240, paneWidth * 0.25) + 8 : 0;
    for (const [k, [buy, sell]] of groups) {
        const yTop = y(k + step), yBot = y(k);
        if (yTop === null || yBot === null || yBot < 0 || yTop > paneHeight) continue;
        const len = ((buy + sell) / max) * maxLen;
        const buyLen = len * (buy / (buy + sell));
        const top = Math.min(yTop, yBot), h = Math.max(1, Math.abs(yBot - yTop) - 1);
        ctx.fillStyle = rgbaDark('up', 0.4);
        ctx.fillRect(x0, top, buyLen, h);
        ctx.fillStyle = rgbaDark('down', 0.4);
        ctx.fillRect(x0 + buyLen, top, len - buyLen, h);
    }
}

function startLevels() {
    const sel = $('opt-lv-period');
    sel.value = settings.lvPeriod;
    sel.addEventListener('change', () => {
        settings.lvPeriod = sel.value;
        saveSettings();
        lvRecompute();
        if (typeof updateLegend === 'function') updateLegend();
    });
    // the file first (shown at once), then the live trades; the poll reloads the file when it is due
    lvLoadFile().then(() => { lvRecompute(); lvPollLive(); });
    setInterval(() => { if (document.visibilityState === 'visible') lvPollLive(); }, LV_POLL_MS);
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') lvPollLive(); });
}
