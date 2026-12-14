// Hangar screen: spend banked credits on permanent upgrades and pick the
// starting weapon. The server owns the catalog, prices and the pilot's levels
// (CFG.hangar, refreshed from every buy/loadout response); this module only
// renders that state and posts choices. Built with DOM nodes + textContent,
// never innerHTML, so catalog text can't inject markup.

import { hangarBuy, hangarLoadout } from "./net.js";
import { WEAPONS } from "./weapons.js";

const $ = (id) => document.getElementById(id);

function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
}

export function createHangar(CFG, { onCredits, onClose } = {}) {
    let busy = false;

    function state() { return CFG.hangar || { credits: 0, upgrades: {}, catalog: [], unlocked: ["vulcan"], weapon: "vulcan" }; }

    function msg(text, bad) {
        const m = $("mar-hangar-msg");
        if (!m) return;
        m.textContent = text || "";
        m.style.color = bad ? "#ff7a7a" : "#37ff8a";
    }

    function apply(hangar) {
        if (!hangar) return;
        CFG.hangar = hangar;
        if (onCredits) onCredits(hangar.credits);
        render();
    }

    async function act(fn, okText) {
        if (busy) return;
        busy = true;
        try {
            const data = await fn();
            apply(data.hangar);
            msg(okText, false);
        } catch (err) {
            if (err.hangar) apply(err.hangar);
            msg(err.message || "Request failed.", true);
        } finally {
            busy = false;
        }
    }

    function upgradeRow(item, level, credits) {
        const row = el("div", "mar-hangar-row");
        const info = el("div", "mar-hangar-info");
        info.appendChild(el("div", "mar-key", item.name));
        info.appendChild(el("div", "mar-hangar-desc", item.desc));
        row.appendChild(info);

        const pips = el("div", "mar-hangar-pips");
        for (let i = 0; i < item.max_level; i++) pips.appendChild(el("span", i < level ? "on" : ""));
        row.appendChild(pips);

        const maxed = level >= item.max_level;
        const cost = maxed ? 0 : item.costs[level];
        const btn = el("button", "btn btn-sm " + (maxed ? "btn-outline-secondary" : "btn-warning"),
            maxed ? "MAXED" : `${cost} cr`);
        btn.type = "button";
        btn.disabled = maxed || credits < cost;
        btn.addEventListener("click", () => act(() => hangarBuy(item.key), `${item.name} upgraded.`));
        row.appendChild(btn);
        return row;
    }

    function weaponCard(key, s, unlockItem) {
        const w = WEAPONS[key];
        const owned = s.unlocked.includes(key);
        const selected = s.weapon === key;
        const card = el("div", "mar-weapon" + (selected ? " selected" : "") + (owned ? "" : " locked"));
        card.appendChild(el("div", "mar-key", w ? w.short : key.toUpperCase()));
        card.appendChild(el("div", "mar-hangar-desc", w ? w.name : key));
        let btn;
        if (selected) {
            btn = el("button", "btn btn-sm btn-info", "EQUIPPED");
            btn.disabled = true;
        } else if (owned) {
            btn = el("button", "btn btn-sm btn-outline-info", "EQUIP");
            btn.addEventListener("click", () => act(() => hangarLoadout(key), `${w.name} equipped.`));
        } else if (unlockItem) {
            const cost = unlockItem.costs[0];
            btn = el("button", "btn btn-sm btn-warning", `UNLOCK ${cost} cr`);
            btn.disabled = s.credits < cost;
            btn.addEventListener("click", () => act(() => hangarBuy(unlockItem.key), `${w.name} unlocked and equipped.`));
        }
        if (btn) { btn.type = "button"; card.appendChild(btn); }
        return card;
    }

    function render() {
        const body = $("mar-hangar-body");
        if (!body) return;
        const s = state();
        $("mar-hangar-credits").textContent = `${s.credits} cr`;
        body.replaceChildren();

        body.appendChild(el("h6", "mar-hangar-head", "Starting weapon"));
        const grid = el("div", "mar-weapon-grid");
        const unlockFor = {};
        for (const item of s.catalog) if (item.weapon) unlockFor[item.weapon] = item;
        for (const key of ["vulcan", "scatter", "laser", "seeker", "flak", "arc"]) {
            grid.appendChild(weaponCard(key, s, unlockFor[key]));
        }
        body.appendChild(grid);

        body.appendChild(el("h6", "mar-hangar-head", "Upgrades"));
        for (const item of s.catalog) {
            if (item.weapon) continue;
            body.appendChild(upgradeRow(item, s.upgrades[item.key] || 0, s.credits));
        }
    }

    const back = $("mar-hangar-back");
    if (back) back.addEventListener("click", () => { msg(""); if (onClose) onClose(); });

    return {
        render,
        setCredits(n) { if (CFG.hangar) { CFG.hangar.credits = n; } },
    };
}
