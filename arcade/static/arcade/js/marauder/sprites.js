// Procedural pixel-art sprite factory. Each sprite is authored as a grid of
// characters mapped to palette colors, rendered once to an offscreen canvas and
// cached. No binary assets — everything is generated at load.

const cache = {};

function build(rows, palette) {
    const h = rows.length;
    const w = rows[0].length;
    const c = document.createElement("canvas");
    c.width = w;
    c.height = h;
    const ctx = c.getContext("2d");
    for (let y = 0; y < h; y++) {
        for (let x = 0; x < w; x++) {
            const ch = rows[y][x];
            const col = palette[ch];
            if (!col) continue;
            ctx.fillStyle = col;
            ctx.fillRect(x, y, 1, 1);
        }
    }
    return c;
}

// . = transparent
const SPRITES = {
    player: {
        rows: [
            "......XX......",
            ".....XCCX.....",
            ".....XCCX.....",
            "....XCBBCX....",
            "...XCBWWBCX...",
            "..GXCBWWBCXG..",
            ".GGXBBWWBBXGG.",
            "GGGXBWWWWBXGGG",
            ".G.XBBWWBBX.G.",
            "...XBRRRRBX...",
            "...XR.RR.RX...",
            "..FF..FF..FF..",
            ".F.F......F.F.",
        ],
        palette: { X: "#0a1030", C: "#37d6ff", B: "#2a5fa8", W: "#dbe8ff", G: "#7fd1ff", R: "#ff6a3b", F: "#ffd83b" },
    },
    scout: {
        rows: [
            "..R....R..",
            ".RRR..RRR.",
            "RRWRRRWRR.",
            ".RRWWWWRR.",
            "..RWKWWR..",
            "...RWWR...",
            "....RR....",
            "...R..R...",
        ],
        palette: { R: "#ff4d4d", W: "#ffd0d0", K: "#3a0000" },
    },
    skiff: {
        rows: [
            "..PPPPPPPP..",
            ".PWWPPPPWWP.",
            "PPWWWWWWWWPP",
            "PGPWKKKKWPGP",
            "PGPWWWWWWPGP",
            ".PPGGGGGGPP.",
            "..P.P..P.P..",
            "..LL....LL..",
        ],
        palette: { P: "#a24dff", W: "#e6d0ff", G: "#6a2fae", K: "#1a0033", L: "#ff8a3b" },
    },
    hauler: {
        rows: [
            "....OOOOOOOOOOOO....",
            "...OYYYYYYYYYYYYO...",
            "..OYSSSSSSSSSSSSYO..",
            ".OYSHHSHHSHHSHHSSYO.",
            "OYSHHSHHSHHSHHSHHSYO",
            "OYSSSSSSSSSSSSSSSSYO",
            "OYSHHSHHSHHSHHSHHSYO",
            ".OYSSSSSSSSSSSSSSYO.",
            "..OYYYYYYYYYYYYYYO..",
            "...OOOO.OOOO.OOOO...",
        ],
        palette: { O: "#5a4a20", Y: "#c8a13a", S: "#8f7326", H: "#e8c85a" },
    },
    enforcer: {
        // Every row is EXACTLY 28 characters and a true left-right palindrome.
        // The old version had 7 of 12 rows short by 1-2 chars against the 28-wide
        // grid the factory derives from rows[0].length -- build() silently reads
        // undefined past a short row's end, which the palette lookup treats as
        // transparent, so the boss rendered with a ragged right edge through the
        // cockpit/weapon-pod band. If you edit this art, keep every row the same
        // length as row 0 and keep each row a palindrome, or the asymmetry comes
        // right back.
        rows: [
            "......TTTTTTTTTTTTTTTT......",
            "....TTNNNNNNNNNNNNNNNNTT....",
            "..TTNNMMMMMMMMMMMMMMMMNNTT..",
            ".TNNMMCCMMMMMMMMMMMMCCMMNNT.",
            "TNNMMCCCCMMMMMMMMMMCCCCMMNNT",
            "TNMMMCCMMMMMRRRRMMMMMCCMMMNT",
            "TNMMMMMMMMRRWWWWRRMMMMMMMMNT",
            "TNNMMMMMMMRRWWWWRRMMMMMMMNNT",
            ".TNNMMMMMMMRRRRRRMMMMMMMNNT.",
            "..TTNNMMMMMMMMMMMMMMMMNNTT..",
            "....TTNNNNNNNNNNNNNNNNTT....",
            "......TTTTTTTTTTTTTTTT......",
        ],
        palette: { T: "#2b2f45", N: "#4a5170", M: "#7c86b8", C: "#37d6ff", R: "#ff3b3b", W: "#ffe0e0" },
    },
    // ---- Expanded roster. Every row below is the same length as row 0 and a
    // true palindrome (generated from mirrored halves, verified by script).
    kamikaze: {
        // Debt Collector — downward dart; glows before it dashes.
        rows: [
            "O.........O",
            "OO.......OO",
            ".OO.KKK.OO.",
            ".OOKKKKKOO.",
            "..OKWEWKO..",
            "..OKKEKKO..",
            "...OKKKO...",
            "....OKO....",
            "....OOO....",
            ".....O.....",
        ],
        palette: { O: "#ff8a3b", K: "#5a1e00", W: "#ffffff", E: "#ff2b2b" },
    },
    turret: {
        // Toll Booth — armored ring-shot emplacement.
        rows: [
            "....SSS....",
            "..SSLLLSS..",
            ".SLLSSSLLS.",
            ".SLSDDDSLS.",
            "SLSDDRDDSLS",
            "SLSDRRRDSLS",
            "SLSDRWRDSLS",
            "SLSDRRRDSLS",
            "SLSDDRDDSLS",
            ".SLSDDDSLS.",
            ".SLLSSSLLS.",
            "..SSLLLSS..",
            "....SSS....",
        ],
        palette: { S: "#2b3145", L: "#8d99b3", D: "#4a5370", R: "#ff3b6b", W: "#ffd0dc" },
    },
    splitter: {
        // Shell Company — cracks into shards on death.
        rows: [
            "...GGGGGGGGG...",
            "..GLLLLLLLLLG..",
            ".GLDDDDDDDDDLG.",
            "GLDDYDDDDDYDDLG",
            "GLDDDDYYYDDDDLG",
            "GLDDDYDDDYDDDLG",
            "GLDDDDYYYDDDDLG",
            ".GLDDDDDDDDDLG.",
            "..GLLLLLLLLLG..",
            "...GGGGGGGGG...",
            "....G.G.G.G....",
        ],
        palette: { G: "#0d4a2a", L: "#3bff8a", D: "#1f8a4f", Y: "#ffd83b" },
    },
    shard: {
        // Shell Company fragment.
        rows: [
            "...L...",
            "..LDL..",
            ".LDDDL.",
            "..LDL..",
            "...L...",
        ],
        palette: { L: "#3bff8a", D: "#c8ffe0" },
    },
    liquidator: {
        // Liquidator — boss #2, spiral gunner / drone carrier.
        rows: [
            "...........MMMMMMMMM...........",
            ".......MMMMPPPPPPPPPMMMM.......",
            "....MMMPPPPPPPPPPPPPPPPPMMM....",
            "..MMPPPPGGPPPPPPPPPPPGGPPPPMM..",
            ".MPPPPPGGGGPPPPPPPPPGGGGPPPPPM.",
            "MPPKKKPPGGPPPKKKKKPPPGGPPKKKPPM",
            "MPPKYYKPPPPPKYYYYYKPPPPPKYYKPPM",
            "MPPKKKPPPPPPPKKKKKPPPPPPPKKKPPM",
            "MPPPPPPPPDDPPPPPPPPPDDPPPPPPPPM",
            ".MPPPPPPDDDDPPPPPPPDDDDPPPPPPM.",
            "..MMPPDDPPPPDDPPPDDPPPPDDPPMM..",
            "....MMDDMMMMDDMMMDDMMMMDDMM....",
            "......DD....DD...DD....DD......",
            "......D......D...D......D......",
        ],
        palette: { M: "#4a1040", P: "#ff5bd0", G: "#ffd83b", K: "#1a0018", Y: "#ffd83b", D: "#a02a88" },
    },
    takeover: {
        // Hostile Takeover — boss #3, ring bursts with an aimed gap.
        rows: [
            "............Y.....Y............",
            "...........YWY...YWY...........",
            "..........YYWYY.YYWYY..........",
            ".....GGGGGYYYYYGYYYYYGGGGG.....",
            "...GGOOOOOOOOOOOOOOOOOOOOOGG...",
            ".GGOOWWOOOOOOOOOOOOOOOOOWWOOGG.",
            "GOOOWWWOOORROOOOOOORROOOWWWOOOG",
            "GOOOOWOOORRRROOOOORRRROOOWOOOOG",
            "GOOOOOOOORRRROOOOORRRROOOOOOOOG",
            "GOOOOOOOOORROOOOOOORROOOOOOOOOG",
            ".GOOOOOOOOOOOOOOOOOOOOOOOOOOOG.",
            "..GGOOKKOOOOKKOOOKKOOOOKKOOGG..",
            "....GGKKGGGGKKGGGKKGGGGKKGG....",
            "......KK....KK...KK....KK......",
            "......K......K...K......K......",
        ],
        palette: { G: "#3a2a00", O: "#d9a92a", Y: "#ffd83b", W: "#fff6c8", R: "#ff3b3b", K: "#5a4410" },
    },
    crate: {
        rows: [
            "KKKKKKKK",
            "KWLLLLWK",
            "KLwwwwLK",
            "KLwCCwLK",
            "KLwCCwLK",
            "KLwwwwLK",
            "KWLLLLWK",
            "KKKKKKKK",
        ],
        // 'C' is the accent square, recolored per powerup kind via CRATE_TINT.
        palette: { K: "#1a1a2a", W: "#ffffff", L: "#9aa4c0", w: "#2a3350", C: "#ffd83b" },
    },
};

export function getSprite(key) {
    if (cache[key]) return cache[key];
    const def = SPRITES[key];
    if (!def) return null;
    const c = build(def.rows, def.palette);
    cache[key] = c;
    return c;
}

// White silhouette of a sprite, used for the one-frame "you hit it" flash on
// enemies. Built once per key from the normal sprite and cached.
const flashCache = {};
export function getFlashSprite(key) {
    if (flashCache[key]) return flashCache[key];
    const base = getSprite(key);
    if (!base) return null;
    const c = document.createElement("canvas");
    c.width = base.width;
    c.height = base.height;
    const x = c.getContext("2d");
    x.drawImage(base, 0, 0);
    x.globalCompositeOperation = "source-in";
    x.fillStyle = "#ffffff";
    x.fillRect(0, 0, c.width, c.height);
    flashCache[key] = c;
    return c;
}

// Crate accent colors per powerup kind.
export const CRATE_TINT = {
    plating: "#37ff8a",
    overclock: "#ffd83b",
    nuke: "#ff5bd0",
    bounty: "#ffbf00",
};
