// Weapon archetypes. Upgrading a weapon widens/alters its coverage pattern
// rather than only boosting raw damage. Tier ranges 1..5.

import { VW, VH, ARC_RANGE, ARC_CHAIN_RANGE, FLAK_FUSE_S } from "./const.js";

function spawn(game, x, y, vx, vy, opts) {
    const b = game.pools.pBullets.acquire();
    if (!b) return;
    b.x = x; b.y = y; b.px = x; b.py = y;
    b.vx = vx; b.vy = vy;
    b.faction = 0;
    b.dmg = opts.dmg;
    b.w = opts.w; b.h = opts.h;
    b.kind = opts.kind;
    b.color = opts.color;
    b.homing = !!opts.homing;
    b.target = null;
    b.pierce = opts.pierce || 0;
    b.life = opts.life || 3;
    b.burst = opts.burst || 0;
    b.tier = opts.tier || 1;
}

// Flak shells pop into a radial burst of shrapnel -- on contact (sim.js) or
// when their fuse (life) runs out (updatePlayerBullets below).
export function spawnShrapnel(game, b) {
    const n = b.burst;
    for (let k = 0; k < n; k++) {
        const a = (k / n) * Math.PI * 2;
        spawn(game, b.x, b.y, Math.cos(a) * 210, Math.sin(a) * 210,
            { dmg: 1, w: 2, h: 2, kind: "shrapnel", color: "#ffb03b", life: 0.22 });
    }
}

function nearestEnemy(game, x, y, maxDist, skip) {
    const en = game.pools.enemies;
    let best = null, bd = maxDist * maxDist;
    for (let j = 0; j < en.count; j++) {
        const e = en.active[j];
        if (skip.includes(e) || e.y < -4) continue;
        const d = (e.x - x) ** 2 + (e.y - y) ** 2;
        if (d < bd) { bd = d; best = e; }
    }
    return best;
}

export const WEAPONS = {
    vulcan: {
        name: "Standard Vulcan",
        short: "VULCAN",
        cadence: 0.11,
        fire(game, p, tier) {
            const dmg = 1 + Math.floor(tier / 2);
            const spd = -300;
            const lane = 3 + tier * 0.2;
            spawn(game, p.x - lane, p.y - 6, 0, spd, { dmg, w: 2, h: 6, kind: "bolt", color: "#ffe23b" });
            spawn(game, p.x + lane, p.y - 6, 0, spd, { dmg, w: 2, h: 6, kind: "bolt", color: "#ffe23b" });
            if (tier >= 3) spawn(game, p.x, p.y - 8, 0, spd, { dmg, w: 2, h: 6, kind: "bolt", color: "#fff08a" });
            if (tier >= 5) {
                spawn(game, p.x - lane, p.y - 6, -30, spd, { dmg, w: 2, h: 6, kind: "bolt", color: "#ffe23b" });
                spawn(game, p.x + lane, p.y - 6, 30, spd, { dmg, w: 2, h: 6, kind: "bolt", color: "#ffe23b" });
            }
        },
    },
    scatter: {
        name: "Bounty Scatter",
        short: "SCATTER",
        cadence: 0.16,
        fire(game, p, tier) {
            const dmg = 1;
            const spd = 280;
            // Always an odd count so one pellet flies dead ahead. The old
            // 1 + tier gave tier 1 a 2-way fan with a hole in the middle: it
            // could not hit anything straight ahead at range, so a boss could
            // never die and the run stalled (waves pause during boss fights).
            const shots = 1 + 2 * Math.ceil(tier / 2); // 3,3,5,5,7
            const spread = 0.5;      // radians total half-width-ish
            const cols = ["#ff5bd0", "#ffd83b", "#37d6ff"];
            for (let i = 0; i < shots; i++) {
                const t = shots === 1 ? 0 : (i / (shots - 1)) * 2 - 1; // -1..1
                const ang = -Math.PI / 2 + t * spread;
                spawn(game, p.x, p.y - 6, Math.cos(ang) * spd, Math.sin(ang) * spd,
                    { dmg, w: 2, h: 2, kind: "pellet", color: cols[i % cols.length] });
            }
        },
    },
    laser: {
        name: "Corporate Laser",
        short: "LASER",
        cadence: 0.28,
        fire(game, p, tier) {
            const dmg = 1 + Math.floor(tier / 2);
            const w = 3 + tier;      // wider beam per tier
            spawn(game, p.x, p.y - 20, 0, -520,
                { dmg, w, h: 26, kind: "beam", color: "#4dffff", pierce: 99, life: VH / 520 + 0.2 });
        },
    },
    seeker: {
        name: "Seeker Micro-Missiles",
        short: "SEEKER",
        cadence: 0.22,
        fire(game, p, tier) {
            const dmg = 1;
            // 2 forward bolts...
            spawn(game, p.x - 4, p.y - 6, 0, -300, { dmg, w: 2, h: 6, kind: "bolt", color: "#ff8a3b" });
            spawn(game, p.x + 4, p.y - 6, 0, -300, { dmg, w: 2, h: 6, kind: "bolt", color: "#ff8a3b" });
            // ...plus homing arcs (count scales with tier).
            const arcs = 1 + Math.floor(tier / 2);
            for (let i = 0; i < arcs; i++) {
                const dir = i % 2 === 0 ? -1 : 1;
                spawn(game, p.x + dir * 6, p.y, dir * 90, -160,
                    { dmg: dmg + 1, w: 3, h: 3, kind: "missile", color: "#ff3b3b", homing: true, life: 3 });
            }
        },
    },
};

WEAPONS.flak = {
    name: "Flak Repossessor",
    short: "FLAK",
    cadence: 0.32,
    fire(game, p, tier) {
        spawn(game, p.x, p.y - 8, 0, -240, {
            dmg: 2 + Math.floor(tier / 2), w: 4, h: 4, kind: "shell", color: "#ffd0a0",
            life: FLAK_FUSE_S, burst: 6 + tier * 2, tier,
        });
    },
};

WEAPONS.arc = {
    name: "Arc Lender",
    short: "ARC",
    cadence: 0.16,
    // Instant chain lightning: nearest enemy in ARC_RANGE, then hops to the
    // nearest unhit enemy within ARC_CHAIN_RANGE, 1 + tier targets total.
    // Damage goes through game.hitEnemy (sim.js) so kills score normally.
    fire(game, p, tier) {
        const dmg = 1 + Math.floor(tier / 2);
        const hit = [];
        let fromX = p.x, fromY = p.y - 6;
        let target = nearestEnemy(game, fromX, fromY, ARC_RANGE, hit);
        while (target && hit.length < 1 + tier) {
            hit.push(target);
            if (game.arcs) game.arcs.push({ x1: fromX, y1: fromY, x2: target.x, y2: target.y, t: 0 });
            fromX = target.x; fromY = target.y;
            if (game.hitEnemy) game.hitEnemy(target, dmg);
            target = nearestEnemy(game, fromX, fromY, ARC_CHAIN_RANGE, hit);
        }
        return hit.length > 0;
    },
};

export const WEAPON_ORDER = ["vulcan", "scatter", "laser", "seeker", "flak", "arc"];

export function fireWeapon(game, dt) {
    game.fireCd -= dt;
    if (!game.input.firing && !game.autoFire) return;
    const def = WEAPONS[game.weapon.type];
    if (game.fireCd > 0) return;
    game.fireCd = def.cadence * (game.cadenceMult || 1);
    const fired = def.fire(game, game.player, game.weapon.tier);
    game.hasFired = true;
    if (game.audio) game.audio.sfx(fired === true ? "zap" : "shoot");
}

// Move player bullets, apply homing steering, cull spent ones.
export function updatePlayerBullets(game, dt) {
    const pool = game.pools.pBullets;
    const enemies = game.pools.enemies;
    for (let i = pool.count - 1; i >= 0; i--) {
        const b = pool.active[i];
        b.px = b.x; b.py = b.y;
        if (b.homing) {
            // Retarget to nearest live enemy if needed.
            if (!b.target || !b.target._alive) {
                let best = null, bd = 1e9;
                for (let j = 0; j < enemies.count; j++) {
                    const e = enemies.active[j];
                    const d = (e.x - b.x) ** 2 + (e.y - b.y) ** 2;
                    if (d < bd) { bd = d; best = e; }
                }
                b.target = best;
            }
            if (b.target) {
                const ang = Math.atan2(b.target.y - b.y, b.target.x - b.x);
                const spd = Math.hypot(b.vx, b.vy) || 260;
                const desiredX = Math.cos(ang) * spd;
                const desiredY = Math.sin(ang) * spd;
                b.vx += (desiredX - b.vx) * Math.min(1, dt * 6);
                b.vy += (desiredY - b.vy) * Math.min(1, dt * 6);
            }
        }
        b.x += b.vx * dt;
        b.y += b.vy * dt;
        b.life -= dt;
        if (b.y < -10 || b.y > VH + 10 || b.x < -10 || b.x > VW + 10 || b.life <= 0) {
            // Shrapnel is appended past i, so this downward loop won't touch it
            // until next frame.
            if (b.burst > 0 && b.life <= 0) spawnShrapnel(game, b);
            pool.releaseAt(i);
        }
    }
}
