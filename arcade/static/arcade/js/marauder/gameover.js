// Start / game-over overlay DOM helpers: renders the leaderboard tables and the
// run summary. Game state transitions are driven by main.js.

const $ = (id) => document.getElementById(id);

// r.username on the global board is server-derived from get_full_name() or
// username -- Django's default User model puts no character restriction on
// first_name/last_name, so it must be escaped before it reaches innerHTML.
// r.date (used on the personal board) is server-formatted and never
// user-controlled, but it's escaped too rather than special-cased, so this
// stays correct if that ever changes.
function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (ch) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
}

function fillTable(tbodyId, rows, personal) {
    const tb = $(tbodyId);
    if (!tb) return;
    tb.innerHTML = "";
    if (!rows || !rows.length) {
        tb.innerHTML = `<tr><td colspan="3" style="color:#5f74a8">—</td></tr>`;
        return;
    }
    for (const r of rows) {
        const label = escapeHtml(personal ? r.date : (r.username || "—"));
        tb.insertAdjacentHTML(
            "beforeend",
            `<tr><td>${r.rank}</td><td>${label}</td><td>${r.score}</td></tr>`
        );
    }
}

export function populateStartScreen(cfg) {
    fillTable("mar-start-global", cfg.globalTop, false);
    fillTable("mar-start-personal", cfg.personalTop, true);
}

const OVERLAYS = ["mar-start-overlay", "mar-over-overlay", "mar-hangar-overlay"];
let hangarReturnTo = "mar-start-overlay";

function showOnly(id) {
    for (const o of OVERLAYS) {
        const n = $(o);
        if (n) n.classList.toggle("mar-hidden", o !== id);
    }
}

export function showStart() { showOnly("mar-start-overlay"); }

export function hideOverlays() { showOnly(null); }

export function overlayVisible() {
    return OVERLAYS.some((o) => $(o) && !$(o).classList.contains("mar-hidden"));
}

export function hangarVisible() {
    return !$("mar-hangar-overlay").classList.contains("mar-hidden");
}

// Remember which panel opened the hangar so BACK returns there.
export function showHangar() {
    if (!$("mar-over-overlay").classList.contains("mar-hidden")) hangarReturnTo = "mar-over-overlay";
    else hangarReturnTo = "mar-start-overlay";
    showOnly("mar-hangar-overlay");
}

export function returnFromHangar() { showOnly(hangarReturnTo); }

function fmtDuration(ms) {
    const s = Math.floor(ms / 1000);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

export function setStartMessage(msg) {
    $("mar-start-msg").textContent = msg || "";
}

export function showGameOver(summary, result) {
    $("mar-over-title").textContent = summary.newBest ? "New Personal Best!" : "Hull Breached";
    $("mar-over-killed").textContent = `Taken out by: ${summary.killed_by}`;

    let rankLine = "";
    if (result && result.run_status === "valid") {
        rankLine = result.global_rank === 1
            ? "#1 on the global board — you're the top pilot!"
            : `Global rank #${result.global_rank} · Your rank #${result.personal_rank}`;
    } else if (result && result.run_status) {
        rankLine = `Run ${result.run_status} — not counted on the board.`;
    } else if (result === "error") {
        rankLine = "Score submission failed — this run wasn't saved.";
    }

    $("mar-over-stats").innerHTML = `
        <div class="col-6">Score: <span class="mar-key">${summary.score}</span></div>
        <div class="col-6">Distance: <span class="mar-key">${summary.distance_m}m</span></div>
        <div class="col-6">Time: <span class="mar-key">${fmtDuration(summary.duration_ms)}</span></div>
        <div class="col-6">Kills: <span class="mar-key">${summary.enemies_killed}</span></div>
        <div class="col-6">Wave: <span class="mar-key">${summary.wave_reached}</span></div>
        <div class="col-6">Credits: <span class="mar-key">${summary.credits_earned}</span></div>
        <div class="col-6">Max Tier: <span class="mar-key">${summary.max_weapon_tier}</span></div>
        <div class="col-6">Best Combo: <span class="mar-key">${summary.best_combo | 0}</span></div>
        <div class="col-6">Bosses: <span class="mar-key">${summary.bosses_killed | 0}</span></div>
        <div class="col-12 mt-1" style="color:#37d6ff">${rankLine}</div>
    `;

    const g = result && result.global_top ? result.global_top : window.MARAUDER.globalTop;
    const p = result && result.personal_top ? result.personal_top : window.MARAUDER.personalTop;
    fillTable("mar-over-global", g, false);
    fillTable("mar-over-personal", p, true);

    showOnly("mar-over-overlay");
}
