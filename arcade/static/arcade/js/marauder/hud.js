// Heads-up display drawn directly onto the 480x360 buffer each frame.
//
// Layout: left column = hull / EMP / weapon; right column = score / distance /
// credits / combo; center = boss bar (top), bounty timer, transient banner.

import { VW, VH, BOUNTY_SCORE_MULT, MOVE_HINT_SECONDS, COMBO_WINDOW_S } from "./const.js";
import { WEAPONS } from "./weapons.js";
import { ENEMY_DEFS } from "./enemies.js";

export function drawHud(ctx, game) {
    const p = game.player;
    ctx.save();
    ctx.font = "9px 'Courier New', monospace";
    ctx.textBaseline = "top";

    // Hull (row 1). On the last point the pips blink as a low-hull warning.
    const critical = p.hull === 1 && Math.floor(game.elapsed * 4) % 2 === 0;
    for (let i = 0; i < p.maxHull; i++) {
        ctx.fillStyle = i < p.hull ? (critical ? "#ffffff" : "#ff5b5b") : "#3a2030";
        ctx.fillRect(6 + i * 11, 6, 8, 8);
    }
    if (p.shield) {
        ctx.fillStyle = "#37d6ff";
        ctx.fillText("SHLD", 10 + p.maxHull * 11, 6);
    }

    // EMP charges (row 2)
    ctx.fillStyle = "#ffd83b";
    ctx.fillText("EMP", 6, 18);
    for (let i = 0; i < p.emp; i++) ctx.fillRect(28 + i * 8, 18, 5, 8);

    // Weapon + tier (row 3)
    ctx.fillStyle = "#37d6ff";
    ctx.fillText(`${WEAPONS[game.weapon.type].short} T${game.weapon.tier}`, 6, 30);

    // Score + distance + credits (top-right)
    ctx.textAlign = "right";
    ctx.fillStyle = "#ffffff";
    ctx.fillText(`SCORE ${game.score | 0}`, VW - 6, 6);
    ctx.fillStyle = "#9fd0ff";
    ctx.fillText(`${game.distanceM | 0}m`, VW - 6, 18);
    ctx.fillStyle = "#ffd83b";
    ctx.fillText(`${game.credits | 0}cr`, VW - 6, 30);

    // Combo meter: count, multiplier, and a bar draining over the window.
    if (game.combo >= 2) {
        const mult = game.comboMult();
        ctx.fillStyle = mult > 1 ? "#ff5bd0" : "#d7a8ff";
        ctx.fillText(`COMBO ${game.combo}  x${mult.toFixed(1)}`, VW - 6, 42);
        const frac = Math.max(0, Math.min(1, game.comboTimer / COMBO_WINDOW_S));
        ctx.fillStyle = "#3a1840";
        ctx.fillRect(VW - 66, 53, 60, 2);
        ctx.fillStyle = "#ff5bd0";
        ctx.fillRect(VW - 66, 53, 60 * frac, 2);
    }
    ctx.textAlign = "left";

    // Boss health bar + name (top-center)
    if (game.boss && game.boss._alive) {
        const b = game.boss;
        const frac = Math.max(0, b.hp / b.maxHp);
        const x0 = 140, w = VW - 280;
        ctx.fillStyle = "#3a0000";
        ctx.fillRect(x0, 7, w, 5);
        ctx.fillStyle = b.enraged ? "#ff9a3b" : "#ff3b3b";
        ctx.fillRect(x0, 7, w * frac, 5);
        ctx.textAlign = "center";
        ctx.fillStyle = b.enraged ? "#ff9a3b" : "#ffb0b0";
        const title = (ENEMY_DEFS[b.type] && ENEMY_DEFS[b.type].title) || "BOSS";
        ctx.fillText(b.enraged ? `${title} — OVERDRIVE` : title, VW / 2, 15);
        ctx.textAlign = "left";
    }

    // Bounty multiplier timer. Reads BOUNTY_SCORE_MULT, never a literal.
    if (game.bountyMs > 0) {
        ctx.fillStyle = "#ffbf00";
        ctx.textAlign = "center";
        ctx.fillText(`x${BOUNTY_SCORE_MULT} BOUNTY ${(game.bountyMs / 1000).toFixed(1)}s`, VW / 2, 28);
        ctx.textAlign = "left";
    }

    // Transient banner (boss inbound / down / overdrive)
    if (game.banner && game.bannerMs > 0) {
        ctx.textAlign = "center";
        ctx.fillStyle = "#37d6ff";
        ctx.font = "12px 'Courier New', monospace";
        ctx.fillText(game.banner, VW / 2, 48);
        ctx.font = "9px 'Courier New', monospace";
        ctx.textAlign = "left";
    }

    // Opening hint until the player has actually fired once.
    if (!game.hasFired && game.elapsed < MOVE_HINT_SECONDS
        && Math.floor(game.elapsed * 2) % 2 === 0) {
        ctx.textAlign = "center";
        ctx.fillStyle = "#ffd83b";
        ctx.fillText("HOLD LEFT MOUSE TO FIRE  ·  SPACE / RIGHT CLICK = EMP", VW / 2, VH - 22);
        ctx.textAlign = "left";
    }

    ctx.restore();
}
