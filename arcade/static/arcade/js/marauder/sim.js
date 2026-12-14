// Backyard Marauder — DOM-free game simulation.
//
// Everything that decides what happens in a run lives here: scoring, combo,
// damage, death, EMP, collisions, the per-step update order. main.js owns the
// canvas, overlays and network; it calls createGame() + stepGame() and draws
// whatever state results. Keeping this module DOM-free is what lets the
// self-test (and, one day, the server) run a whole game headlessly.
//
// All gameplay randomness goes through g.rng (seeded from the server seed).
// Render-only effects (screen shake) must NOT pull from g.rng.

import {
    VW, VH, PX_PER_METER, SCROLL_BASE, SCROLL_GROWTH, SCROLL_MAX,
    PLAYER_INVULN_MS, PLAYER_STIFFNESS, PLAYER_DAMPING, PLAYER_MAX_HULL,
    PLAYER_START_EMP, EMP_CAP_ABOVE_START,
    SCORE_PER_METER, BOUNTY_SCORE_MULT, BOUNTY_CREDIT_MULT,
    SHAKE_ON_HIT, SHAKE_ON_DEATH, SHAKE_ON_BOSS_KILL, SHAKE_DECAY,
    DAMAGE_FLASH_S, ENEMY_HIT_FLASH_S, POPUP_SECONDS, POPUP_MAX,
    COMBO_WINDOW_S, COMBO_STEP, COMBO_STEP_MULT, COMBO_MAX_MULT,
    SPLITTER_SHARDS,
} from "./const.js";
import { makeRng } from "./rng.js";
import { createPools, createPlayer } from "./entities.js";
import { createParallax, updateParallax } from "./parallax.js";
import { createDirector, updateDirector } from "./director.js";
import { WEAPONS, fireWeapon, updatePlayerBullets, spawnShrapnel } from "./weapons.js";
import { ENEMY_DEFS, spawnEnemy, updateEnemies, updateEnemyBullets } from "./enemies.js";
import { updatePowerups, maybeDrop } from "./powerups.js";
import { hitsPlayer, aabb } from "./collision.js";

const ARC_FADE_S = 0.09;

// ---- hangar loadout -------------------------------------------------------

// Turn the server's loadout ({upgrades: {key: level}, weapon}) into concrete
// starting stats, using the per-level effect values from the server catalog.
export function loadoutEffects(loadout, catalog) {
    const lv = (loadout && loadout.upgrades) || {};
    const per = {};
    for (const item of catalog || []) per[item.key] = item.per_level || 0;
    const L = (k) => Math.max(0, lv[k] | 0);
    const weapon = loadout && WEAPONS[loadout.weapon] ? loadout.weapon : "vulcan";
    return {
        hullBonus: L("hull") * (per.hull || 0),
        empBonus: L("emp") * (per.emp || 0),
        tierBonus: L("firepower") * (per.firepower || 0),
        cadenceMult: 1 / (1 + L("cadence") * (per.cadence || 0)),
        magnetRadius: L("magnet") * (per.magnet || 0),
        startShield: L("shield") > 0,
        weapon,
    };
}

// ---- game construction ----------------------------------------------------

export function createGame({ session, input, audio = null, effects = null }) {
    const fx = effects || loadoutEffects(null, null);
    const rng = makeRng(session.seed);
    const player = createPlayer();
    player.maxHull = player.hull = PLAYER_MAX_HULL + fx.hullBonus;
    player.emp = PLAYER_START_EMP + fx.empBonus;
    player.empCap = player.emp + EMP_CAP_ABOVE_START;
    player.shield = fx.startShield;
    const startTier = Math.min(5, 1 + fx.tierBonus);

    const g = {
        input, audio, rng, session,
        pools: createPools(),
        player,
        parallax: createParallax(rng),
        director: createDirector(),
        state: "playing",
        score: 0,
        credits: 0,        // credits earned THIS run (banked on submit)
        distanceM: 0,
        lastDistanceM: 0,
        scrollPx: 0,
        elapsed: 0,
        kills: 0,
        bossesKilled: 0,
        wave: 0,
        maxTier: startTier,
        weapon: { type: fx.weapon, tier: startTier },
        startWeapon: fx.weapon,
        cadenceMult: fx.cadenceMult,
        magnetRadius: fx.magnetRadius,
        fireCd: 0,
        // false = fire only while input.firing is true (mouse held / touch
        // active), matching the documented control ("hold left mouse"). Gate
        // any future accessibility toggle through a setting, not this default.
        autoFire: false,
        bountyMs: 0,
        boss: null,
        banner: "",
        bannerMs: 0,
        killedBy: "hull failure",
        hasFired: false,
        combo: 0,
        comboTimer: 0,
        bestCombo: 0,
        // Render-only feedback state (see the "juice" block in const.js).
        shake: 0,
        damageFlash: 0,
        popups: [],
        arcs: [],
        onDeath: null,
        notify(text, color, x, y) {
            if (this.popups.length >= POPUP_MAX) this.popups.shift();
            this.popups.push({ text, color, x, y, t: 0 });
        },
        creditMult() { return this.bountyMs > 0 ? BOUNTY_CREDIT_MULT : 1; },
        scoreMult() { return this.bountyMs > 0 ? BOUNTY_SCORE_MULT : 1; },
        comboMult() {
            const steps = Math.floor(this.combo / COMBO_STEP);
            return Math.min(COMBO_MAX_MULT, 1 + steps * COMBO_STEP_MULT);
        },
    };
    g.hitEnemy = (e, dmg) => hitEnemy(g, e, dmg);
    return g;
}

function sfx(g, name) { if (g.audio) g.audio.sfx(name); }

// ---- damage / death -------------------------------------------------------

export function spawnExplosion(g, x, y, color, n, speedMul = 1) {
    for (let i = 0; i < n; i++) {
        const pt = g.pools.particles.acquire();
        if (!pt) break;
        const a = g.rng.range(0, Math.PI * 2);
        const s = g.rng.range(20, 120) * speedMul;
        pt.x = x; pt.y = y; pt.px = x; pt.py = y;
        pt.vx = Math.cos(a) * s; pt.vy = Math.sin(a) * s;
        pt.life = pt.maxLife = g.rng.range(0.2, 0.5);
        pt.color = color; pt.size = g.rng.int(1, 2);
    }
}

const EXPLOSION_COLOR = {
    enforcer: "#37d6ff", liquidator: "#ff5bd0", takeover: "#ffd83b",
    splitter: "#3bff8a", shard: "#3bff8a", turret: "#ff7ab0",
};

function killEnemy(g, i) {
    const e = g.pools.enemies.active[i];
    const def = ENEMY_DEFS[e.type] || {};
    const prevMult = g.comboMult();
    g.combo++;
    g.comboTimer = COMBO_WINDOW_S;
    g.bestCombo = Math.max(g.bestCombo, g.combo);

    // Combo multiplies non-boss kills only (server ceiling relies on this).
    let pts = e.points * g.scoreMult();
    if (!e.boss) pts *= g.comboMult();
    g.score += pts;
    g.credits += e.credits * g.creditMult();
    g.kills++;
    if (g.comboMult() > prevMult) g.notify(`COMBO x${g.comboMult().toFixed(1)}`, "#ff5bd0", g.player.x, g.player.y - 22);
    if (pts >= 100) g.notify(`+${Math.round(pts)}`, "#ffffff", e.x, e.y);

    const big = e.tough || e.boss;
    spawnExplosion(g, e.x, e.y, EXPLOSION_COLOR[e.type] || "#ffb03b", e.boss ? 40 : big ? 22 : 8, e.boss ? 1.8 : 1);
    maybeDrop(g, e);
    if (g.boss === e) {
        g.boss = null;
        g.bossesKilled++;
        g.banner = `${def.title || "BOSS"} DOWN`;
        g.bannerMs = 2;
        g.shake = Math.max(g.shake, SHAKE_ON_BOSS_KILL);
    }
    sfx(g, e.boss ? "bossdown" : "explosion");

    const x = e.x, y = e.y, type = e.type;
    g.pools.enemies.releaseAt(i);

    // Shell Company cracks into shards. Spawned AFTER the release so they land
    // past every index the caller's downward loop still has to visit.
    if (type === "splitter") {
        for (let k = 0; k < SPLITTER_SHARDS; k++) {
            const s = spawnEnemy(g, "shard", x, y);
            if (!s) break;
            const a = Math.PI / 2 + (k - (SPLITTER_SHARDS - 1) / 2) * 0.9;
            s.vx = Math.cos(a) * 80 + (k - 1) * 30;
            s.vy = Math.sin(a) * 40 - 30;
        }
    }
}

// Apply damage to a specific enemy from outside the collision loop (Arc
// Lender). Looks the enemy up by identity because the pool may have moved it.
export function hitEnemy(g, e, dmg) {
    if (!e._alive) return;
    e.hp -= dmg;
    if (e.hp > 0) { e.flash = ENEMY_HIT_FLASH_S; return; }
    const pool = g.pools.enemies;
    for (let i = 0; i < pool.count; i++) {
        if (pool.active[i] === e) { killEnemy(g, i); return; }
    }
}

function damagePlayer(g, source) {
    const p = g.player;
    if (p.invulnMs > 0 || g.state !== "playing") return;
    if (p.shield) {
        p.shield = false;
        p.invulnMs = PLAYER_INVULN_MS;
        g.notify("SHIELD DOWN", "#37d6ff", p.x, p.y - 10);
        sfx(g, "hit");
        return;
    }
    p.hull--;
    p.invulnMs = PLAYER_INVULN_MS;
    p.roll = 0.4;
    g.killedBy = source;
    g.shake = Math.max(g.shake, SHAKE_ON_HIT);
    g.damageFlash = DAMAGE_FLASH_S;
    if (g.combo >= COMBO_STEP) g.notify("COMBO LOST", "#ff5b5b", p.x, p.y - 22);
    g.combo = 0;
    g.comboTimer = 0;
    sfx(g, "hit");
    spawnExplosion(g, p.x, p.y, "#ff5b5b", 6);
    if (p.hull <= 0) die(g);
}

function die(g) {
    g.state = "dying";
    const p = g.player;
    spawnExplosion(g, p.x, p.y, "#ff5b5b", 40, 1.6);
    spawnExplosion(g, p.x, p.y, "#ffd83b", 30, 1.0);
    g.shake = SHAKE_ON_DEATH;
    sfx(g, "gameover");
    if (g.onDeath) g.onDeath(g);
}

function triggerEmp(g) {
    const p = g.player;
    if (p.emp <= 0 || g.state !== "playing") return;
    p.emp--;
    p.roll = 0.5;
    g.pools.eBullets.clear();
    const en = g.pools.enemies;
    for (let i = en.count - 1; i >= 0; i--) {
        if (i >= en.count) continue;
        const e = en.active[i];
        if (e.tough) {
            e.hp -= 8;
            if (e.hp <= 0) killEnemy(g, i);
            else e.flash = ENEMY_HIT_FLASH_S;
        } else {
            killEnemy(g, i);
        }
    }
    spawnExplosion(g, p.x, p.y, "#37d6ff", 24);
    g.shake = Math.max(g.shake, 0.4);
    sfx(g, "emp");
}

// ---- systems --------------------------------------------------------------

function updatePlayerMovement(g, dt) {
    const p = g.player;
    const input = g.input;
    p.px = p.x; p.py = p.y;
    p.vx += (input.targetX - p.x) * PLAYER_STIFFNESS * dt;
    p.vy += (input.targetY - p.y) * PLAYER_STIFFNESS * dt;
    p.vx -= p.vx * PLAYER_DAMPING * dt;
    p.vy -= p.vy * PLAYER_DAMPING * dt;
    p.x += p.vx * dt;
    p.y += p.vy * dt;
    p.x = Math.max(6, Math.min(VW - 6, p.x));
    p.y = Math.max(10, Math.min(VH - 8, p.y));
    if (p.invulnMs > 0) p.invulnMs -= dt * 1000;
    if (p.roll > 0) p.roll -= dt;
}

function updateParticles(g, dt) {
    const pool = g.pools.particles;
    for (let i = pool.count - 1; i >= 0; i--) {
        const pt = pool.active[i];
        pt.px = pt.x; pt.py = pt.y;
        pt.x += pt.vx * dt;
        pt.y += pt.vy * dt;
        pt.life -= dt;
        if (pt.life <= 0) pool.releaseAt(i);
    }
}

function updateFx(g, dt) {
    if (g.shake > 0) g.shake = Math.max(0, g.shake - SHAKE_DECAY * dt);
    if (g.damageFlash > 0) g.damageFlash -= dt;
    for (let i = g.popups.length - 1; i >= 0; i--) {
        const pop = g.popups[i];
        pop.t += dt;
        pop.y -= 14 * dt;
        if (pop.t >= POPUP_SECONDS) g.popups.splice(i, 1);
    }
    for (let i = g.arcs.length - 1; i >= 0; i--) {
        g.arcs[i].t += dt;
        if (g.arcs[i].t >= ARC_FADE_S) g.arcs.splice(i, 1);
    }
}

function resolveCollisions(g) {
    const pB = g.pools.pBullets;
    const enemies = g.pools.enemies;

    // Player bullets vs enemies.
    for (let i = pB.count - 1; i >= 0; i--) {
        const b = pB.active[i];
        let consumed = false;
        for (let j = enemies.count - 1; j >= 0; j--) {
            // Defensive: killEnemy swap-removes from the top and may append
            // (splitter shards), so guard against stepping past the live count.
            if (j >= enemies.count) continue;
            const e = enemies.active[j];
            if (!e._alive || !aabb(b, e)) continue;
            e.hp -= b.dmg;
            spawnExplosion(g, b.x, b.y, b.color, 2);
            if (e.hp <= 0) killEnemy(g, j);
            else e.flash = ENEMY_HIT_FLASH_S;
            if (b.pierce > 0) { b.pierce--; }
            else { consumed = true; break; }
        }
        if (consumed) {
            // Flak shell detonates on contact. Shrapnel is appended past i, so
            // this downward loop won't process it until next frame.
            if (b.burst > 0) spawnShrapnel(g, b);
            pB.releaseAt(i);
        }
    }

    // Enemy bullets vs player.
    const eB = g.pools.eBullets;
    for (let i = eB.count - 1; i >= 0; i--) {
        const b = eB.active[i];
        if (hitsPlayer(g.player, b)) {
            eB.releaseAt(i);
            damagePlayer(g, "enemy fire");
        }
    }

    // Enemy bodies vs player (ramming). Bosses survive a ram.
    for (let j = enemies.count - 1; j >= 0; j--) {
        if (j >= enemies.count) continue;
        const e = enemies.active[j];
        if (hitsPlayer(g.player, e)) {
            const label = (ENEMY_DEFS[e.type] && ENEMY_DEFS[e.type].label) || "an enemy";
            if (!e.boss) killEnemy(g, j);
            damagePlayer(g, `ramming ${label}`);
        }
    }
}

// One fixed step. `empPressed` is the edge-triggered EMP input for this step.
// Paused games should simply not be stepped.
export function stepGame(g, dt, empPressed) {
    if (g.state === "dying" || g.state === "dead") {
        // World keeps moving behind the wreck / game-over panel. No director,
        // no collisions, no pickups -- nothing here can change the result.
        updateParallax(g.parallax, 30 * dt);
        updatePlayerBullets(g, dt);
        updateEnemies(g, dt);
        updateEnemyBullets(g, dt);
        updateParticles(g, dt);
        updateFx(g, dt);
        return;
    }
    if (g.state !== "playing") return;

    if (empPressed) triggerEmp(g);

    g.elapsed += dt;
    const scrollSpeed = Math.min(SCROLL_MAX, SCROLL_BASE + g.elapsed * SCROLL_GROWTH);
    const scrollPxThisFrame = scrollSpeed * dt;
    g.scrollPx += scrollPxThisFrame;
    g.distanceM = Math.floor(g.scrollPx / PX_PER_METER);

    // Distance score (bounty applies, combo never does).
    if (g.distanceM > g.lastDistanceM) {
        g.score += (g.distanceM - g.lastDistanceM) * SCORE_PER_METER * g.scoreMult();
        g.lastDistanceM = g.distanceM;
    }
    if (g.bountyMs > 0) g.bountyMs = Math.max(0, g.bountyMs - dt * 1000);
    if (g.bannerMs > 0) g.bannerMs -= dt;
    if (g.comboTimer > 0) {
        g.comboTimer -= dt;
        if (g.comboTimer <= 0) g.combo = 0;
    }

    updateParallax(g.parallax, scrollPxThisFrame);
    updatePlayerMovement(g, dt);
    fireWeapon(g, dt);
    updatePlayerBullets(g, dt);
    updateDirector(g, dt);
    updateEnemies(g, dt);
    updateEnemyBullets(g, dt);
    updatePowerups(g, dt);
    updateParticles(g, dt);
    updateFx(g, dt);
    resolveCollisions(g);
}

// What net.js submits (checksummed fields + the extras the server grades).
export function runStats(g) {
    return {
        score: Math.round(g.score),
        distance_m: g.distanceM,
        duration_ms: Math.round(g.elapsed * 1000),
        credits_earned: Math.round(g.credits),
        enemies_killed: g.kills,
        wave_reached: g.wave,
        max_weapon_tier: g.maxTier,
    };
}

// Informational run summary stored with the run (not graded).
export function runSummary(g) {
    return {
        killed_by: g.killedBy,
        start_weapon: g.startWeapon,
        end_weapon: g.weapon.type,
        best_combo: g.bestCombo,
        bosses_killed: g.bossesKilled,
        loadout: (g.session && g.session.loadout) || null,
    };
}
