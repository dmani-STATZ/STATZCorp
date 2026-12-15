// Enemy archetypes + AI. Enemies are spawned by the wave director/formations
// and updated here each fixed step. Enemy bullets live in the eBullets pool.
//
// Flags on a def:
//   boss  -- one at a time, sets game.boss, never culled by ramming, no combo
//   tough -- EMP chips it (8 dmg) instead of deleting it
//   label -- "taken out by ..." text on the game-over panel
//   title -- boss banner / health-bar name
//
// !! SERVER COUPLING !! services_marauder.py mirrors the richest non-boss
// `points` (MAX_NONBOSS_POINTS) and the richest boss `points`
// (MAX_BOSS_POINTS). Raise either here and you raise it there, same commit.

import {
    VW, VH, BOSS_PHASE2_FRAC,
    KAMIKAZE_LOCK_S, KAMIKAZE_DASH_SPEED, TURRET_RING,
} from "./const.js";

export const ENEMY_DEFS = {
    // Repo Scout — fast zig-zag dives, straight kinetic bursts. Swarm fodder.
    scout: {
        w: 10, h: 8, radius: 5, hp: 2, points: 10, credits: 3, loot: "low",
        fireEvery: 3.2, speed: 70, label: "a Repo Scout",
    },
    // Syndicate Skiff — drifts along the top third, matches player X, aimed bursts.
    skiff: {
        w: 12, h: 8, radius: 6, hp: 3, points: 25, credits: 6, loot: "low",
        fireEvery: 4.0, speed: 40, label: "a Syndicate Skiff",
    },
    // Guild Hauler — slow heavy barricade down the center, big loot on death.
    hauler: {
        w: 24, h: 20, radius: 12, hp: 34, points: 150, credits: 40, loot: "high",
        fireEvery: 2.4, speed: 22, tough: true, label: "a Guild Hauler",
    },
    // Debt Collector — drops in, flashes a red tell, then dashes at where you were.
    kamikaze: {
        w: 10, h: 10, radius: 5, hp: 2, points: 20, credits: 4, loot: "low",
        fireEvery: 99, speed: 80, label: "a Debt Collector",
    },
    // Toll Booth — slow armored emplacement that fires rotating 8-way rings.
    turret: {
        w: 12, h: 13, radius: 6, hp: 10, points: 60, credits: 12, loot: "mid",
        fireEvery: 2.6, speed: 30, tough: true, label: "a Toll Booth",
    },
    // Shell Company — sturdy drifter; cracks into shards when it dies.
    splitter: {
        w: 15, h: 11, radius: 7, hp: 6, points: 40, credits: 8, loot: "low",
        fireEvery: 3.5, speed: 38, label: "a Shell Company",
    },
    shard: {
        w: 7, h: 5, radius: 3, hp: 1, points: 5, credits: 1, loot: "none",
        fireEvery: 99, speed: 0, label: "a Shell Company fragment",
    },
    // Corporate Enforcer — boss #1: dual rotating hardpoints.
    enforcer: {
        w: 40, h: 24, radius: 18, hp: 130, points: 1500, credits: 220, loot: "boss",
        fireEvery: 0.09, speed: 18, boss: true, tough: true,
        label: "a Corporate Enforcer", title: "ENFORCER",
    },
    // Liquidator — boss #2: rotating spiral; launches drones in overdrive.
    liquidator: {
        w: 31, h: 14, radius: 14, hp: 200, points: 2000, credits: 230, loot: "boss",
        fireEvery: 0.15, speed: 18, boss: true, tough: true,
        label: "the Liquidator", title: "LIQUIDATOR",
    },
    // Hostile Takeover — boss #3: ring bursts with a gap aimed at you.
    takeover: {
        w: 31, h: 15, radius: 15, hp: 280, points: 2500, credits: 250, loot: "boss",
        fireEvery: 1.6, speed: 16, boss: true, tough: true,
        label: "a Hostile Takeover", title: "HOSTILE TAKEOVER",
    },
};

const BOSS_HOVER_Y = 69;

export function spawnEnemy(game, type, x, y) {
    const def = ENEMY_DEFS[type];
    if (!def) return null;
    const e = game.pools.enemies.acquire();
    if (!e) return null;
    e.type = type;
    e.x = x; e.y = y; e.px = x; e.py = y;
    e.baseX = x;
    e.vx = 0; e.vy = def.speed;
    e.w = def.w; e.h = def.h; e.radius = def.radius;
    e.hp = def.hp; e.maxHp = def.hp;
    e.points = def.points; e.credits = def.credits; e.loot = def.loot;
    e.boss = !!def.boss; e.tough = !!def.tough;
    e.fireEvery = def.fireEvery;
    e.fireTimer = def.fireEvery * (0.4 + game.rng.next() * 0.6);
    e.t = 0; e.phase = 0; e.angle = 0;
    e.flash = 0;
    e.state = 0; e.stateT = 0; e.tx = 0; e.ty = 0;
    e.enraged = false; e.altTimer = 0;
    if (e.boss) game.boss = e;
    return e;
}

function eShot(game, x, y, vx, vy, opts) {
    const b = game.pools.eBullets.acquire();
    if (!b) return;
    b.x = x; b.y = y; b.px = x; b.py = y;
    b.vx = vx; b.vy = vy;
    b.faction = 1;
    b.dmg = 1;
    b.w = opts.w || 3; b.h = opts.h || 3;
    b.kind = opts.kind || "kinetic";
    b.color = opts.color || "#ff4d4d";
    b.life = 6; b.homing = false; b.pierce = 0;
}

function aimAt(fromX, fromY, tx, ty, spd) {
    const ang = Math.atan2(ty - fromY, tx - fromX);
    return { vx: Math.cos(ang) * spd, vy: Math.sin(ang) * spd };
}

// Boss phase change: below BOSS_PHASE2_FRAC HP the boss goes into overdrive.
function checkOverdrive(game, e) {
    if (e.enraged || e.hp > e.maxHp * BOSS_PHASE2_FRAC) return;
    e.enraged = true;
    game.banner = `${ENEMY_DEFS[e.type].title} OVERDRIVE`;
    game.bannerMs = 1.6;
    game.shake = Math.max(game.shake || 0, 0.5);
    if (game.audio) game.audio.sfx("boss");
}

// Shared boss entry: descend to hover height. Returns true once in position.
function bossEnter(e, dt) {
    if (e.y < BOSS_HOVER_Y) { e.y += e.vy * dt; return false; }
    return true;
}

export function updateEnemies(game, dt) {
    const pool = game.pools.enemies;
    const p = game.player;
    for (let i = pool.count - 1; i >= 0; i--) {
        const e = pool.active[i];
        e.px = e.x; e.py = e.y;
        e.t += dt;
        e.fireTimer -= dt;
        if (e.flash > 0) e.flash -= dt;

        switch (e.type) {
            case "scout": {
                e.y += e.vy * dt;
                e.x = e.baseX + Math.sin(e.t * 4) * 26;
                if (e.fireTimer <= 0) {
                    e.fireTimer = e.fireEvery;
                    eShot(game, e.x, e.y + 5, 0, 150, { color: "#ff7a7a" });
                }
                break;
            }
            case "skiff": {
                // Descend into the top third, then hold and track player X.
                const holdY = 51 + (e.baseX % 3) * 12;
                if (e.y < holdY) e.y += e.vy * dt;
                e.x += (p.x - e.x) * Math.min(1, dt * 0.6);
                if (e.fireTimer <= 0) {
                    e.fireTimer = e.fireEvery;
                    const s1 = aimAt(e.x - 3, e.y, p.x, p.y, 130);
                    const s2 = aimAt(e.x + 3, e.y, p.x, p.y, 130);
                    eShot(game, e.x - 3, e.y + 4, s1.vx, s1.vy, { color: "#c98bff" });
                    eShot(game, e.x + 3, e.y + 4, s2.vx, s2.vy, { color: "#c98bff" });
                }
                break;
            }
            case "hauler": {
                e.y += e.vy * dt;
                if (e.fireTimer <= 0) {
                    e.fireTimer = e.fireEvery;
                    for (let a = -1; a <= 1; a++) {
                        eShot(game, e.x, e.y + 10, a * 40, 90, { w: 3, h: 3, color: "#e8c85a" });
                    }
                }
                break;
            }
            case "kamikaze": {
                // state 0: drop in -> 1: lock on (red tell) -> 2: dash.
                if (e.state === 0) {
                    const holdY = 40 + (Math.abs(Math.round(e.baseX)) % 5) * 14;
                    e.y += e.vy * dt;
                    if (e.y >= holdY) { e.state = 1; e.stateT = 0; }
                } else if (e.state === 1) {
                    e.stateT += dt;
                    e.tx = p.x; e.ty = p.y;
                    if (e.stateT >= KAMIKAZE_LOCK_S) {
                        const v = aimAt(e.x, e.y, e.tx, e.ty, KAMIKAZE_DASH_SPEED);
                        e.vx = v.vx; e.vy = v.vy;
                        e.state = 2;
                    }
                } else {
                    e.x += e.vx * dt;
                    e.y += e.vy * dt;
                    if (e.y < -40 || e.x < -30 || e.x > VW + 30) { pool.releaseAt(i); continue; }
                }
                break;
            }
            case "turret": {
                e.y += e.vy * dt;
                if (e.y > 0 && e.fireTimer <= 0) {
                    e.fireTimer = e.fireEvery;
                    e.angle += Math.PI / TURRET_RING / 2;
                    for (let k = 0; k < TURRET_RING; k++) {
                        const a = e.angle + (k / TURRET_RING) * Math.PI * 2;
                        eShot(game, e.x, e.y, Math.cos(a) * 95, Math.sin(a) * 95, { w: 3, h: 3, color: "#ff7ab0" });
                    }
                }
                break;
            }
            case "splitter": {
                e.y += e.vy * dt;
                e.x = e.baseX + Math.sin(e.t * 1.5) * 18;
                if (e.y > 0 && e.fireTimer <= 0) {
                    e.fireTimer = e.fireEvery;
                    const s = aimAt(e.x, e.y, p.x, p.y, 120);
                    eShot(game, e.x, e.y + 6, s.vx, s.vy, { color: "#7dffb5" });
                }
                break;
            }
            case "shard": {
                e.vy += 60 * dt;              // fragments fall away
                e.x += e.vx * dt;
                e.y += e.vy * dt;
                if (e.x < -20 || e.x > VW + 20) { pool.releaseAt(i); continue; }
                break;
            }
            case "enforcer": {
                // Enter, then hover and sweep dual rotating hardpoints.
                const ready = bossEnter(e, dt);
                if (ready) e.x = VW / 2 + Math.sin(e.t * 0.6) * 70;
                checkOverdrive(game, e);
                e.angle += dt * (e.enraged ? 2.5 : 1.4);
                if (ready && e.fireTimer <= 0) {
                    e.fireTimer = e.fireEvery;
                    for (const hp of [-16, 16]) {
                        const ang = Math.PI / 2 + Math.sin(e.angle + (hp > 0 ? Math.PI : 0)) * 0.9;
                        eShot(game, e.x + hp, e.y + 8, Math.cos(ang) * 160, Math.sin(ang) * 160,
                            { w: 3, h: 5, kind: "gate", color: "#37d6ff" });
                    }
                }
                // Overdrive: aimed 3-shot spread on top of the sweep.
                if (ready && e.enraged) {
                    e.altTimer -= dt;
                    if (e.altTimer <= 0) {
                        e.altTimer = 1.3;
                        const base = Math.atan2(p.y - e.y, p.x - e.x);
                        for (const off of [-0.18, 0, 0.18]) {
                            eShot(game, e.x, e.y + 10, Math.cos(base + off) * 150, Math.sin(base + off) * 150,
                                { w: 4, h: 4, color: "#ffffff" });
                        }
                    }
                }
                break;
            }
            case "liquidator": {
                const ready = bossEnter(e, dt);
                if (ready) e.x = VW / 2 + Math.sin(e.t * 0.4) * 110;
                checkOverdrive(game, e);
                if (ready && e.fireTimer <= 0) {
                    e.fireTimer = e.enraged ? 0.11 : e.fireEvery;
                    const arms = e.enraged ? 4 : 3;
                    e.angle += 0.33;
                    for (let k = 0; k < arms; k++) {
                        const a = e.angle + (k / arms) * Math.PI * 2;
                        eShot(game, e.x, e.y + 4, Math.cos(a) * 105, Math.sin(a) * 105,
                            { w: 3, h: 3, color: "#ff5bd0" });
                    }
                }
                // Overdrive: launch a pair of scout drones every few seconds.
                if (ready && e.enraged) {
                    e.altTimer -= dt;
                    if (e.altTimer <= 0) {
                        e.altTimer = 4;
                        spawnEnemy(game, "scout", e.x - 18, e.y + 8);
                        spawnEnemy(game, "scout", e.x + 18, e.y + 8);
                    }
                }
                break;
            }
            case "takeover": {
                const ready = bossEnter(e, dt);
                if (ready) {
                    const tx = Math.max(60, Math.min(VW - 60, p.x));
                    e.x += (tx - e.x) * Math.min(1, dt * 0.35);
                }
                checkOverdrive(game, e);
                if (ready && e.fireTimer <= 0) {
                    e.fireTimer = e.enraged ? 1.15 : e.fireEvery;
                    // 20-way ring with a 3-bullet gap pointed at the player:
                    // the safe lane is always toward you, so hold your nerve.
                    const N = 20;
                    const toP = Math.atan2(p.y - e.y, p.x - e.x);
                    for (let k = 0; k < N; k++) {
                        const a = toP + (k / N) * Math.PI * 2;
                        if (k === 0 || k === 1 || k === N - 1) continue;
                        eShot(game, e.x, e.y + 6, Math.cos(a) * 85, Math.sin(a) * 85,
                            { w: 4, h: 4, color: "#ffd83b" });
                    }
                }
                if (ready && e.enraged) {
                    e.altTimer -= dt;
                    if (e.altTimer <= 0) {
                        e.altTimer = 3;
                        spawnEnemy(game, "kamikaze", e.x, e.y + 12);
                    }
                }
                break;
            }
        }

        // Cull enemies that leave the bottom (bosses never do while alive).
        if (e.y > VH + 24) {
            if (game.boss === e) game.boss = null;
            pool.releaseAt(i);
        }
    }
}

export function updateEnemyBullets(game, dt) {
    const pool = game.pools.eBullets;
    for (let i = pool.count - 1; i >= 0; i--) {
        const b = pool.active[i];
        b.px = b.x; b.py = b.y;
        b.x += b.vx * dt;
        b.y += b.vy * dt;
        b.life -= dt;
        if (b.y < -12 || b.y > VH + 12 || b.x < -12 || b.x > VW + 12 || b.life <= 0) {
            pool.releaseAt(i);
        }
    }
}
