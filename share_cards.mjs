// Link previews: the picture and title a group chat shows when someone pastes a League HQ link.
// Runs in every build after the data refresh (never blocks the publish). It draws, with the build machine's Chrome:
//   site/og/site.jpg           the card for any link to the site: league name, the week, the top three
//   site/og/m-<week>-<id>.jpg  one score-bug card per matchup this week
// and writes site/s/m-<week>-<id>.html, a tiny page per matchup whose preview tags point at its card and which sends
// people on to the matchup (the Share sheet's "Copy link"). It also fills in the preview tags in site/index.html.
//
//   npm install --no-save playwright-core@1.48.2 && node share_cards.mjs [site_dir]
import { chromium } from "playwright-core";
import { readFile, writeFile, mkdir, readdir, rm } from "node:fs/promises";
import { dirname, join, resolve, extname } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const SITE = resolve(process.argv[2] || join(dirname(fileURLToPath(import.meta.url)), "site"));
const repo = process.env.GITHUB_REPOSITORY || "sivanmanikandan0112-sudo/espn-league";
const BASE = process.env.SITE_URL || `https://${repo.split("/")[0]}.github.io/${repo.split("/")[1]}/`;
const W = 1200, H = 630, STAMP = Date.now().toString(36);

const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = n => Number(n || 0).toFixed(2);
const ini = name => String(name).replace(/[^A-Za-z0-9 ]/g, "").split(/\s+/).filter(Boolean).slice(0, 2).map(w => w[0]).join("").toUpperCase() || "?";

// the data files assign to window.*; run them in a sandbox to read them
async function load(file) {
  const ctx = { window: {} };
  vm.runInNewContext(await readFile(join(SITE, "data", file), "utf8"), ctx, { timeout: 5000 });
  return ctx.window;
}
const IDX = (await load("index.js")).LEAGUE_INDEX;
const D = (await load(`${IDX.current}.js`)).LEAGUE_DATA[IDX.current];
const L = D.league, teamById = Object.fromEntries(D.teams.map(t => [t.id, t]));

// team logos: local files become data URLs (the cards render from a blank page), remote ones stay as they are
const TYPES = { ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".svg": "image/svg+xml", ".gif": "image/gif", ".webp": "image/webp" };
async function logoSrc(t) {
  if (!t || !t.logo) return null;
  if (/^https?:/.test(t.logo)) return t.logo;
  try { return `data:${TYPES[extname(t.logo).toLowerCase()] || "image/png"};base64,${(await readFile(join(SITE, t.logo))).toString("base64")}`; } catch { return null; }
}
const logo = async (t, size) => {
  const src = await logoSrc(t);
  return src ? `<img class="lg" src="${esc(src)}" style="width:${size}px;height:${size}px">` : `<span class="lg ini" style="width:${size}px;height:${size}px;font-size:${size * .36}px">${esc(ini(t ? t.name : "?"))}</span>`;
};
const photo = p => {
  const img = p.pos === "D/ST" ? `/i/teamlogos/nfl/500/${String(p.team || "").toLowerCase()}.png` : `/i/headshots/nfl/players/full/${p.id}.png`;
  return `<img class="ph" src="https://a.espncdn.com/combiner/i?img=${img}&amp;w=192&amp;h=140&amp;cb=1">`;
};

const CSS = `
* { box-sizing: border-box; margin: 0; }
body { width: ${W}px; height: ${H}px; overflow: hidden; font-family: Inter, sans-serif; color: #0f1a16; -webkit-font-smoothing: antialiased; }
.field { background: #0c2a20; color: #eaf5ef;
  background-image: repeating-linear-gradient(90deg, rgba(234,245,239,.09) 0 3px, transparent 3px 240px), repeating-linear-gradient(90deg, rgba(234,245,239,.045) 0 1px, transparent 1px 48px); }
.num { font-family: Archivo, sans-serif; font-stretch: 118%; font-weight: 900; font-variant-numeric: tabular-nums; letter-spacing: -.01em; }
.brand { display: flex; align-items: center; gap: 14px; font-weight: 700; font-size: 26px; }
.brand svg { width: 44px; height: 44px; color: #19a463; }
.lg { border-radius: 50%; object-fit: cover; background: #e8eeea; flex: none; display: inline-grid; place-items: center; font-weight: 800; color: #4a5852; box-shadow: 0 0 0 2px rgba(255,255,255,.9); }
.ph { width: 64px; height: 64px; border-radius: 50%; object-fit: cover; object-position: center top; background: #e8eeea; box-shadow: 0 0 0 2px #fff; }
.live { display: inline-flex; align-items: center; gap: 8px; background: #b5381a; color: #fff; padding: 6px 16px; border-radius: 99px; font-weight: 800; font-size: 22px; letter-spacing: .06em; }
.live::before { content: ""; width: 10px; height: 10px; border-radius: 50%; background: #fff; }
.chip { display: inline-block; background: rgba(234,245,239,.14); padding: 6px 16px; border-radius: 99px; font-weight: 700; font-size: 22px; letter-spacing: .04em; }
`;
const MARK = '<svg viewBox="0 0 40 40"><path d="M6 30 L20 8 L34 30 Z" fill="none" stroke="currentColor" stroke-width="3.5" stroke-linejoin="round"/><path d="M13 30 L20 19 L27 30" fill="none" stroke="currentColor" stroke-width="3.5" stroke-linejoin="round"/></svg>';
const page = body => `<!doctype html><html><head><meta charset="utf-8">
  <link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,500..900&family=Inter:wght@400;600;700;800&display=block" rel="stylesheet">
  <style>${CSS}</style></head><body>${body}</body></html>`;

const curWeek = D.weeks.find(w => w.week === L.currentWeek) || D.weeks[D.weeks.length - 1];
// Same rule as the site's matchup tag: LIVE only while a starter is playing, "N TO PLAY" while some still have
// games ahead, FINAL once everyone is done. The build has kickoff times, so games count as on for 3.5 hours.
const kick = Object.fromEntries((D.nflGames || []).flatMap(g => g.tbd || !g.date ? [] : [[g.home, Date.parse(g.date)], [g.away, Date.parse(g.date)]]));
const NOW = Date.now();
const nflState = abbr => kick[abbr] == null ? "bye" : NOW < kick[abbr] ? "pre" : NOW < kick[abbr] + 3.5 * 3600e3 ? "in" : "post";
function gameState(w, g) {
  if (w.final) return { label: "FINAL", live: false };
  let playing = 0, left = 0;
  for (const s of g.sides) for (const p of (s && s.lineup) || []) {
    if (p.slot === "BE" || p.slot === "IR") continue;
    const st = nflState(p.team);
    if (st === "in") { playing++; left++; } else if (st === "pre") left++;
  }
  return playing ? { label: "LIVE", live: true } : left ? { label: `${left} TO PLAY`, live: false } : { label: "FINAL", live: false };
}
const anyLive = !!curWeek && !curWeek.final && curWeek.games.some(g => gameState(curWeek, g).live);
const weekState = !curWeek ? "" : curWeek.final ? "Final" : anyLive ? "Live" : "";

async function siteCard() {
  const top = D.teams.slice().sort((a, b) => (a.standing || 99) - (b.standing || 99)).slice(0, 3);
  const rows = (await Promise.all(top.map(async (t, i) => `
    <div style="display:flex;align-items:center;gap:20px;padding:16px 0;${i ? "border-top:2px solid rgba(234,245,239,.14);" : ""}">
      <span class="num" style="font-size:44px;width:70px;color:#2bc47b">${String(i + 1).padStart(2, "0")}</span>${await logo(t, 64)}
      <span style="flex:1;min-width:0"><span style="display:block;font-weight:700;font-size:30px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(t.name)}</span>
      <span style="font-size:20px;opacity:.75">${esc(t.manager || "")}</span></span>
      <span class="num" style="font-size:40px">${t.wins}–${t.losses}${t.ties ? "–" + t.ties : ""}</span></div>`))).join("");
  return page(`<div class="field" style="height:100%;padding:56px 64px;display:flex;flex-direction:column">
    <div class="brand">${MARK}<span>League HQ</span><span style="margin-left:auto" class="${weekState === "Live" ? "live" : "chip"}">${L.over ? `${L.season} final` : `WEEK ${L.currentWeek}${weekState === "Live" ? " · LIVE" : ""}`}</span></div>
    <div class="num fit" style="font-size:72px;line-height:1.02;margin:30px 0 18px;text-transform:uppercase;font-stretch:112%;white-space:nowrap;overflow:hidden">${esc(L.name)}</div>
    <div style="flex:1">${rows}</div>
    <div style="font-size:22px;opacity:.8">Live scores, playoff odds, power rankings and league history</div></div>`);
}

async function gameCard(w, g) {
  const [a, b] = g.sides;
  const gs = gameState(w, g), live = !w.final;
  const tot = a.winProb != null && b.winProb != null ? (a.winProb + b.winProb) || 1 : null;
  const pa = live && tot ? Math.round(100 * a.winProb / tot) : null;
  const win = g.winner === "HOME" ? a.team : g.winner === "AWAY" ? b.team : null;
  const stars = s => s.lineup.filter(p => p.slot !== "BE" && p.slot !== "IR" && p.pts > 0).sort((x, y) => y.pts - x.pts).slice(0, 3)
    .map(p => `<span style="display:flex;flex-direction:column;align-items:center;gap:6px">${photo(p)}<span style="font-weight:700;font-size:20px;color:#4a5852">${fmt(p.pts)}</span></span>`).join("");
  const side = async (s, r) => {
    const t = teamById[s.team] || { name: "?" }, lost = win && win !== s.team;
    return `<div style="display:flex;flex-direction:column;align-items:${r ? "flex-end" : "flex-start"};text-align:${r ? "right" : "left"};min-width:0;${lost ? "color:#56645e" : ""}">
      <div style="display:flex;align-items:center;gap:18px;${r ? "flex-direction:row-reverse" : ""};max-width:100%">${await logo(t, 96)}
        <span style="min-width:0"><span class="fit" style="display:block;font-weight:800;font-size:32px;line-height:1.15;max-width:360px;overflow:hidden;white-space:nowrap">${esc(t.name)}</span>
        <span style="font-size:20px;color:#4a5852">${esc(t.manager || "")} · ${t.wins}–${t.losses}</span></span></div>
      <div class="num" style="font-size:104px;line-height:1;margin-top:22px;${lost ? "font-weight:700" : ""}">${fmt(s.pts)}</div>
      <div style="display:flex;gap:14px;margin-top:20px">${stars(s)}</div></div>`;
  };
  return page(`<div style="height:100%;display:flex;flex-direction:column;background:#fff">
    <div class="field" style="padding:26px 56px;display:flex;align-items:center;gap:18px"><div class="brand">${MARK}<span>${esc(L.name)}</span></div>
      <span style="margin-left:auto" class="${gs.live ? "live" : "chip"}">WEEK ${w.week} · ${gs.label}</span></div>
    <div style="flex:1;padding:36px 56px 0;display:grid;grid-template-columns:1fr auto 1fr;gap:24px">${await side(a, false)}
      <span style="align-self:start;margin-top:150px;width:20px;height:5px;border-radius:3px;background:#d5ddd8"></span>${await side(b, true)}</div>
    ${pa != null ? `<div style="padding:0 56px 34px;display:grid;grid-template-columns:auto 1fr auto;gap:18px;align-items:center" class="num">
      <span style="font-size:30px;color:${pa >= 50 ? "#116c41" : "#4a5852"}">${pa}%</span>
      <div style="height:16px;border-radius:99px;background:#cdd5d1;overflow:hidden"><div style="width:${pa}%;height:100%;background:#19a463"></div></div>
      <span style="font-size:30px;color:${pa < 50 ? "#116c41" : "#4a5852"}">${100 - pa}%</span></div>` : `<div style="height:34px"></div>`}</div>`);
}

const metaTags = ({ title, desc, image, url }) => `
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="League HQ">
  <meta property="og:title" content="${esc(title)}">
  <meta property="og:description" content="${esc(desc)}">
  <meta property="og:image" content="${esc(image)}">
  <meta property="og:image:width" content="${W}">
  <meta property="og:image:height" content="${H}">
  <meta property="og:image:alt" content="${esc(title)}">
  <meta property="og:url" content="${esc(url)}">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="description" content="${esc(desc)}">`;

const browser = await chromium.launch(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: "chrome" });
try {
  const ctx = await browser.newContext({ viewport: { width: W, height: H }, deviceScaleFactor: 1 });
  const tab = await ctx.newPage();
  const shoot = async (html, out) => {
    await tab.setContent(html, { waitUntil: "networkidle", timeout: 20000 }).catch(() => {});
    await tab.evaluate(async () => {
      await document.fonts.ready;
      // long names shrink until they fit on one line
      for (const el of document.querySelectorAll(".fit")) {
        let size = parseFloat(getComputedStyle(el).fontSize);
        while (el.scrollWidth > el.clientWidth && size > 28) el.style.fontSize = (size -= 2) + "px";
      }
    });
    await tab.screenshot({ path: out, type: "jpeg", quality: 86 });
  };
  await mkdir(join(SITE, "og"), { recursive: true });
  await mkdir(join(SITE, "s"), { recursive: true });
  // last build's matchup cards and pages go first, so old weeks don't pile up
  for (const dir of ["og", "s"]) for (const f of await readdir(join(SITE, dir))) if (f.startsWith("m-")) await rm(join(SITE, dir, f));

  await shoot(await siteCard(), join(SITE, "og", "site.jpg"));
  let n = 0;
  for (const g of (curWeek ? curWeek.games : []).filter(g => g.sides.length === 2 && g.sides.every(Boolean))) {
    const slug = `m-${curWeek.week}-${g.id}`;
    await shoot(await gameCard(curWeek, g), join(SITE, "og", `${slug}.jpg`));
    const [a, b] = g.sides.map(s => teamById[s.team] || { name: "?" });
    const title = `${a.name} ${fmt(g.sides[0].pts)} – ${fmt(g.sides[1].pts)} ${b.name}`;
    const target = `../#/matchups?week=${curWeek.week}&game=${g.id}`;
    await writeFile(join(SITE, "s", `${slug}.html`), `<!doctype html><html lang="en"><head><meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1"><title>${esc(title)}</title>${metaTags({
      title, desc: `Week ${curWeek.week} · ${gameState(curWeek, g).label.toLowerCase()} · ${L.name} on League HQ`,
      image: `${BASE}og/${slug}.jpg?v=${STAMP}`, url: `${BASE}s/${slug}.html` })}
  <meta http-equiv="refresh" content="0; url=${esc(target)}"><link rel="canonical" href="${esc(BASE + target.slice(3))}">
</head><body><script>location.replace(${JSON.stringify(target)});</script><p><a href="${esc(target)}">Open the matchup on League HQ</a></p></body></html>
`);
    n++;
  }

  // the site's own preview tags, between the markers in index.html
  const idxPath = join(SITE, "index.html");
  const html = await readFile(idxPath, "utf8");
  const tags = metaTags({ title: `${L.name} · League HQ`, desc: `${L.over ? `${L.season} season` : `Week ${L.currentWeek}`}: live scores, playoff odds, power rankings and league history for ${L.name}.`,
    image: `${BASE}og/site.jpg?v=${STAMP}`, url: BASE });
  const next = html.replace(/<!-- og -->[\s\S]*?<!-- \/og -->/, `<!-- og -->${tags}\n  <!-- /og -->`);
  if (next === html) throw new Error("index.html has no <!-- og --> markers");
  await writeFile(idxPath, next);
  console.log(`Link previews: site card + ${n} matchup cards (week ${curWeek ? curWeek.week : "-"}), base ${BASE}`);
} finally {
  await browser.close();
}
