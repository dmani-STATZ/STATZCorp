// Backyard Marauder — entry point. Owns the canvas, overlays, audio, network
// and the run lifecycle. All gameplay rules live in sim.js (DOM-free); this
// file steps the sim at a fixed 60Hz and draws whatever state it produces.

import {
    VW, VH, SHAKE_MAX_PX, DAMAGE_FLASH_S, POPUP_SECONDS, DEATH_OVERLAY_DELAY_MS,
} from "./const.js";
import { setupCanvas } from "./canvas.js";
import { setupInput, isTypingTarget } from "./input.js";
import { createAudio } from "./audio.js";
import { drawParallax } from "./parallax.js";
import { getSprite, getFlashSprite, CRATE_TINT } from "./sprites.js";
import { drawHud } from "./hud.js";
import { createLoop } from "./loop.js";
import { startRun, submitRun } from "./net.js";
import { createGame, stepGame, loadoutEffects, runStats, runSummary } from "./sim.js";
import { createHangar } from "./hangar.js";
import * as ui from "./gameover.js";

const CFG = window.MARAUDER;
const view = setupCanvas();
const ctx = view.ctx;
const input = setupInput(view);
const audio = createAudio();

// Mute survives page reloads.
const MUTE_KEY = "marauder.muted";
const muteBtn = document.getElementById("mar-mute");
function applyMute(muted) {
    audio.setMuted(muted);
    muteBtn.textContent = muted ? "SND: OFF" : "SND: ON";
    try { localStorage.setItem(MUTE_KEY, muted ? "1" : "0"); } catch (e) { /* private mode */ }
}
try { applyMute(localStorage.getItem(MUTE_KEY) === "1"); } catch (e) { /* ignore */ }

let game = null;
let launching = false;

function setCredits(n) {
    CFG.credits = n;
    const badge = document.getElementById("mar-credits-badge");
    if (badge) badge.textContent = n + " cr";
}

const hangar = createHangar(CFG, {
    onCredits: setCredits,
    onClose: () => ui.returnFromHangar(),
});

// ---- update ---------------------------------------------------------------

function update(dt) {
    // EMP is edge-triggered. Consume the press up front, before any early
    // return, so a Space press on a menu never carries into the next run.
    const empPressed = input.empQueued;
    input.empQueued = false;
    if (!game || game.state === "paused") return;
    stepGame(game, dt, empPressed);
}

// ---- rendering ------------------------------------------------------------

function ipos(o, a) { return { x: o.px + (o.x - o.px) * a, y: o.py + (o.y - o.py) * a }; }

function drawSprite(key, cx, cy, alphaScale, flash) {
    const s = flash ? getFlashSprite(key) : getSprite(key);
    if (!s) return;
    const w = s.width * (alphaScale || 1);
    const h = s.height;
    ctx.drawImage(s, Math.round(cx - w / 2), Math.round(cy - h / 2), w, h);
}

// Jagged lightning between two points for the Arc Lender. Math.random() is
// fine here: render-only.
function drawArc(a) {
    const k = 1 - a.t / 0.09;
    ctx.globalAlpha = Math.max(0, k);
    ctx.strokeStyle = "#b9f3ff";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(a.x1, a.y1);
    const segs = 5;
    for (let s = 1; s < segs; s++) {
        const t = s / segs;
        ctx.lineTo(a.x1 + (a.x2 - a.x1) * t + (Math.random() * 2 - 1) * 4,
                   a.y1 + (a.y2 - a.y1) * t + (Math.random() * 2 - 1) * 4);
    }
    ctx.lineTo(a.x2, a.y2);
    ctx.stroke();
    ctx.globalAlpha = 1;
}

function render(alpha) {
    if (!game) return;
    const g = game;

    // Screen shake: offset the world, keep the HUD steady. Math.random() is
    // deliberate -- render-only, must not consume the seeded gameplay RNG.
    ctx.save();
    if (g.shake > 0) {
        ctx.fillStyle = "#05060f";
        ctx.fillRect(0, 0, VW, VH);
        const mag = g.shake * g.shake * SHAKE_MAX_PX;
        ctx.translate(Math.round((Math.random() * 2 - 1) * mag), Math.round((Math.random() * 2 - 1) * mag));
    }
    drawParallax(ctx, g.parallax);

    // Powerup crates.
    for (let i = 0; i < g.pools.powerups.count; i++) {
        const c = g.pools.powerups.active[i];
        const pos = ipos(c, alpha);
        drawSprite("crate", pos.x, pos.y, 1);
        ctx.fillStyle = CRATE_TINT[c.kind] || "#ffd83b";
        ctx.fillRect(Math.round(pos.x) - 2, Math.round(pos.y) - 2, 4, 4);
    }

    // Enemies (+ Debt Collector lock-on tell).
    const blinkOn = Math.floor(g.elapsed * 16) % 2 === 0;
    for (let i = 0; i < g.pools.enemies.count; i++) {
        const e = g.pools.enemies.active[i];
        const pos = ipos(e, alpha);
        if (e.type === "kamikaze" && e.state === 1) {
            ctx.strokeStyle = "rgba(255, 60, 60, 0.45)";
            ctx.lineWidth = 1;
            ctx.setLineDash([3, 3]);
            ctx.beginPath();
            ctx.moveTo(pos.x, pos.y);
            ctx.lineTo(e.tx, e.ty);
            ctx.stroke();
            ctx.setLineDash([]);
        }
        const tell = e.type === "kamikaze" && e.state === 1 && blinkOn;
        drawSprite(e.type, pos.x, pos.y, 1, e.flash > 0 || tell);
    }

    // Player bullets.
    for (let i = 0; i < g.pools.pBullets.count; i++) {
        const b = g.pools.pBullets.active[i];
        const pos = ipos(b, alpha);
        ctx.fillStyle = b.color;
        ctx.fillRect(Math.round(pos.x - b.w / 2), Math.round(pos.y - b.h / 2), b.w, b.h);
    }
    for (const a of g.arcs) drawArc(a);

    // Enemy bullets.
    for (let i = 0; i < g.pools.eBullets.count; i++) {
        const b = g.pools.eBullets.active[i];
        const pos = ipos(b, alpha);
        ctx.fillStyle = b.color;
        ctx.fillRect(Math.round(pos.x - b.w / 2), Math.round(pos.y - b.h / 2), b.w, b.h);
    }

    // Player ship (blink during i-frames, squash for barrel roll).
    const p = g.player;
    const ppos = ipos(p, alpha);
    const blink = p.invulnMs > 0 && Math.floor(g.elapsed * 20) % 2 === 0;
    if ((g.state === "playing" || g.state === "paused") && !blink) {
        const rollScale = p.roll > 0 ? Math.abs(Math.cos(p.roll * 8)) * 0.9 + 0.1 : 1;
        if (p.shield) {
            ctx.strokeStyle = "#37d6ff";
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.arc(Math.round(ppos.x), Math.round(ppos.y), 9, 0, Math.PI * 2);
            ctx.stroke();
        }
        if (g.magnetRadius > 0 && g.pools.powerups.count > 0) {
            ctx.strokeStyle = "rgba(55, 255, 138, 0.12)";
            ctx.beginPath();
            ctx.arc(Math.round(ppos.x), Math.round(ppos.y), g.magnetRadius, 0, Math.PI * 2);
            ctx.stroke();
        }
        drawSprite("player", ppos.x, ppos.y, rollScale);
    }

    // Particles.
    for (let i = 0; i < g.pools.particles.count; i++) {
        const pt = g.pools.particles.active[i];
        const pos = ipos(pt, alpha);
        ctx.globalAlpha = Math.max(0, pt.life / pt.maxLife);
        ctx.fillStyle = pt.color;
        ctx.fillRect(Math.round(pos.x), Math.round(pos.y), pt.size, pt.size);
    }
    ctx.globalAlpha = 1;

    // Pickup / event labels.
    if (g.popups.length) {
        ctx.font = "9px 'Courier New', monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.lineWidth = 3;
        ctx.strokeStyle = "#05060f";
        for (const pop of g.popups) {
            ctx.globalAlpha = Math.max(0, 1 - pop.t / POPUP_SECONDS);
            const x = Math.round(Math.max(30, Math.min(VW - 30, pop.x)));
            const y = Math.round(pop.y);
            ctx.strokeText(pop.text, x, y);
            ctx.fillStyle = pop.color;
            ctx.fillText(pop.text, x, y);
        }
        ctx.globalAlpha = 1;
        ctx.textAlign = "left";
        ctx.textBaseline = "alphabetic";
    }
    ctx.restore(); // end shake

    // Red edge flash after taking hull damage.
    if (g.damageFlash > 0) {
        const k = Math.min(1, g.damageFlash / DAMAGE_FLASH_S);
        ctx.fillStyle = `rgba(255, 40, 40, ${0.12 * k})`;
        ctx.fillRect(0, 0, VW, VH);
        ctx.strokeStyle = `rgba(255, 60, 60, ${0.7 * k})`;
        ctx.lineWidth = 6;
        ctx.strokeRect(3, 3, VW - 6, VH - 6);
    }

    if (g.state === "playing" || g.state === "paused") drawHud(ctx, g);

    if (g.state === "paused") {
        ctx.fillStyle = "rgba(3, 4, 12, 0.6)";
        ctx.fillRect(0, 0, VW, VH);
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillStyle = "#ffd83b";
        ctx.font = "bold 20px 'Courier New', monospace";
        ctx.fillText("PAUSED", VW / 2, VH / 2 - 10);
        ctx.fillStyle = "#9fd0ff";
        ctx.font = "9px 'Courier New', monospace";
        ctx.fillText("CLICK, P OR ESC TO RESUME", VW / 2, VH / 2 + 12);
        ctx.textAlign = "left";
        ctx.textBaseline = "alphabetic";
    }
}

const loop = createLoop(update, render);

// ---- run lifecycle --------------------------------------------------------

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

function setCursor(playing) {
    view.canvas.style.cursor = playing ? "crosshair" : "";
}

function bestScore(rows) {
    return rows && rows.length ? Math.max(...rows.map((r) => r.score || 0)) : 0;
}

async function onDeath(g) {
    setCursor(false);
    const prevBest = bestScore(CFG.personalTop);
    const stats = runStats(g);
    const summary = Object.assign(runSummary(g), stats);

    // Submit right away, but hold the panel until the explosion has played.
    const submitted = submitRun(g.session, stats, runSummary(g)).catch(() => "error");
    const [result] = await Promise.all([submitted, wait(DEATH_OVERLAY_DELAY_MS)]);
    if (game !== g) return; // a new run already started

    g.state = "dead";
    if (result !== "error") {
        // Refresh cached boards + credits for subsequent screens.
        if (result.global_top) CFG.globalTop = result.global_top;
        if (result.personal_top) CFG.personalTop = result.personal_top;
        if (typeof result.credits_total === "number") {
            setCredits(result.credits_total);
            hangar.setCredits(result.credits_total);
        }
        summary.newBest = result.run_status === "valid" && stats.score > prevBest;
    }
    ui.showGameOver(summary, result);
}

async function launch() {
    if (launching || (game && (game.state === "playing" || game.state === "paused"))) return;
    launching = true;
    ui.setStartMessage("Spooling hyper-drive…");
    audio.startMusic();
    try {
        const session = await startRun();
        input.empQueued = false;
        const effects = loadoutEffects(session.loadout, CFG.hangar && CFG.hangar.catalog);
        game = createGame({ session, input, audio, effects });
        game.onDeath = onDeath;
        ui.hideOverlays();
        setCursor(true);
        if (!loop.running) loop.start();
    } catch (err) {
        ui.setStartMessage("Launch failed — check your connection and retry.");
        ui.showStart();
    } finally {
        launching = false;
    }
}

function pause() {
    if (!game || game.state !== "playing") return;
    game.state = "paused";
    input.firing = false;
    setCursor(false);
}

function resume() {
    if (!game || game.state !== "paused") return;
    game.state = "playing";
    setCursor(true);
}

function toStartScreen() {
    ui.populateStartScreen(CFG);
    ui.showStart();
    if (!loop.running) loop.start(); // animate the backdrop behind the menu
}

// ---- wire DOM -------------------------------------------------------------

document.getElementById("mar-launch-btn").addEventListener("click", launch);
document.getElementById("mar-again-btn").addEventListener("click", launch);
for (const id of ["mar-hangar-btn", "mar-over-hangar-btn"]) {
    const btn = document.getElementById(id);
    if (btn) btn.addEventListener("click", () => { ui.showHangar(); hangar.render(); });
}
muteBtn.addEventListener("click", () => {
    audio.resume();
    applyMute(!audio.isMuted());
    muteBtn.blur(); // so Space/Enter don't re-trigger the button
});

// Auto-pause when the player looks away. A hidden tab already stops the loop,
// but coming back used to resume instantly into whatever was on screen.
document.addEventListener("visibilitychange", () => { if (document.hidden) pause(); });
window.addEventListener("blur", pause);
view.canvas.addEventListener("mousedown", () => { if (game && game.state === "paused") resume(); });

window.addEventListener("keydown", (e) => {
    if (isTypingTarget(e.target) || e.repeat) return;
    if (e.code === "KeyP" || e.code === "Escape") {
        if (game && game.state === "playing") { pause(); e.preventDefault(); }
        else if (game && game.state === "paused") { resume(); e.preventDefault(); }
        else if (e.code === "Escape" && ui.hangarVisible()) { ui.returnFromHangar(); e.preventDefault(); }
    } else if (e.code === "KeyM") {
        audio.resume();
        applyMute(!audio.isMuted());
    } else if (e.code === "Enter" || e.code === "NumpadEnter") {
        // Launch / fly again from either panel without reaching for the mouse.
        if (ui.overlayVisible()) { e.preventDefault(); launch(); }
    }
});

toStartScreen();
