// Capture every page at phone and laptop width, and measure phone overflow.
//
//   node tools/ui-sweep/sweep.js <base-url> <pages.json> <out-dir>
//
// Normally run by run.sh, which seeds the pages file. For each role (editor,
// public) and width it writes a full-page screenshot to
// <out-dir>/<role>-<width>/<page>.png. At phone width it also records what
// sticks out past the right edge of the screen, the commonest phone fault, and
// writes the findings to <out-dir>/report.json and <out-dir>/report.md.
//
// Three findings per phone capture:
//
// - offenders: elements whose right edge is past the viewport and which are not
//   inside something that scrolls or clips sideways. A wide table without a
//   scrolling wrapper widens the whole page. Only the outermost offender is
//   reported, not every descendant that goes with it.
// - whenOpened: the same, inside a closed <details> menu, measured with the
//   menu opened (one at a time, then closed again). A closed menu's content
//   is laid out but contained, so the closed details is its containing block
//   and a measurement there need not say where it opens.
// - scrolled: scrolling containers whose content is wider than they are. That
//   is the intended design for a wide table, but it hides what is past the edge
//   (an action button, say) until the reader scrolls, so it is listed with how
//   much is hidden.

const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("@playwright/test");

const PHONE = 375;
// Clocks and "now" times: masked in the screenshots so two sweeps of the same
// code produce identical images. Everything else in the seed is fixed.
const VOLATILE = [
  ".live-updated", // live pages: "Updated 9:07:32 AM"
  ".pairings-updated", // published pairings: "Last updated …"
  ".log-when", // activity and admin log timestamps
  'input[name="name"][value^="Test Tournament"]', // fake tournament: name holds the time
].join(", ");
const LAPTOP = 1280;
const WIDTHS = [PHONE, LAPTOP];

function slug(url) {
  return url.replace(/^\/+|\/+$/g, "").replace(/[^\w-]+/g, "_").replace(/_+$/, "") || "root";
}

// Runs in the page.
function measureOverflow() {
  const viewport = document.documentElement.clientWidth;
  const clips = (el) => {
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
      const overflow = getComputedStyle(a).overflowX;
      if (overflow === "auto" || overflow === "scroll" || overflow === "hidden") {
        return true;
      }
    }
    return false;
  };
  const sticksOut = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.right > viewport + 1 && !clips(el);
  };
  const describe = (el) => {
    let s = el.tagName.toLowerCase();
    if (el.id) s += `#${el.id}`;
    const classes = [...el.classList].slice(0, 3);
    if (classes.length) s += `.${classes.join(".")}`;
    return s;
  };
  const inClosedMenu = (el) => {
    const menu = el.closest("details:not([open])");
    return menu !== null && !el.closest("summary");
  };
  const offenders = [];
  const whenOpened = [];
  const scrolled = [];
  for (const el of document.body.querySelectorAll("*")) {
    const overflow = getComputedStyle(el).overflowX;
    if (
      (overflow === "auto" || overflow === "scroll") &&
      el.scrollWidth > el.clientWidth + 1 &&
      !inClosedMenu(el)
    ) {
      scrolled.push({ element: describe(el), hides: el.scrollWidth - el.clientWidth });
    }
    if (!sticksOut(el)) continue;
    if (el.parentElement && el.parentElement !== document.body && sticksOut(el.parentElement)) {
      continue;
    }
    const finding = {
      element: describe(el),
      by: Math.round(el.getBoundingClientRect().right - viewport),
    };
    if (!inClosedMenu(el)) offenders.push(finding);
  }
  for (const menu of document.querySelectorAll("details:not([open])")) {
    menu.open = true;
    for (const el of menu.querySelectorAll("*")) {
      if (el.closest("summary") || !sticksOut(el)) continue;
      if (el.parentElement !== menu && sticksOut(el.parentElement)) continue;
      whenOpened.push({
        element: describe(el),
        by: Math.round(el.getBoundingClientRect().right - viewport),
      });
    }
    menu.open = false;
  }
  return {
    pageOverflow: document.documentElement.scrollWidth - viewport,
    offenders: offenders.slice(0, 12),
    whenOpened: whenOpened.slice(0, 6),
    scrolled: scrolled.slice(0, 6),
  };
}

async function login(page, base, { username, password }) {
  await page.goto(`${base}/accounts/login/`);
  await page.fill('input[name="username"]', username);
  await page.fill('input[name="password"]', password);
  await Promise.all([page.waitForNavigation(), page.click('form button[type="submit"], form input[type="submit"]')]);
  if (page.url().includes("/accounts/login/")) {
    throw new Error("login failed");
  }
}

async function main() {
  const [base, pagesFile, outDir] = process.argv.slice(2);
  if (!outDir) {
    console.error("usage: sweep.js <base-url> <pages.json> <out-dir>");
    process.exit(2);
  }
  const pages = JSON.parse(fs.readFileSync(pagesFile, "utf8"));
  const browser = await chromium.launch();
  const report = { phoneWidth: PHONE, pages: [] };
  const errors = [];

  for (const role of ["editor", "public"]) {
    for (const width of WIDTHS) {
      const context = await browser.newContext({
        viewport: { width, height: 800 },
        deviceScaleFactor: 1,
      });
      const page = await context.newPage();
      page.on("pageerror", (err) => errors.push(`${role} ${page.url()}: ${err.message}`));
      if (role === "editor") await login(page, base, pages.login);
      const dir = path.join(outDir, `${role}-${width}`);
      fs.mkdirSync(dir, { recursive: true });
      for (const url of pages[role]) {
        // Live pages hold a Datastar stream open, so "network idle" never
        // comes: wait for load, then a moment for scripts to settle.
        const response = await page.goto(base + url, { waitUntil: "load" });
        await page.waitForTimeout(250);
        await page.screenshot({
          path: path.join(dir, `${slug(url)}.png`),
          fullPage: true,
          mask: [page.locator(VOLATILE)],
          maskColor: "#ff00ff",
        });
        if (width === PHONE) {
          const measured = await page.evaluate(measureOverflow);
          report.pages.push({ role, url, status: response.status(), ...measured });
        }
      }
      await context.close();
      console.log(`${role} at ${width}px: ${pages[role].length} pages`);
    }
  }
  await browser.close();
  report.scriptErrors = errors;

  fs.writeFileSync(path.join(outDir, "report.json"), JSON.stringify(report, null, 2));
  const bad = report.pages.filter(
    (p) => p.pageOverflow > 0 || p.offenders.length || p.whenOpened.length || p.scrolled.length,
  );
  const lines = [
    `# UI sweep: phone overflow at ${PHONE}px`,
    "",
    `${bad.length} of ${report.pages.length} page captures have a finding.`,
    "",
  ];
  for (const p of bad) {
    lines.push(`## ${p.role} ${p.url}`, "");
    if (p.pageOverflow > 0) lines.push(`Page wider than the screen by ${p.pageOverflow}px.`, "");
    for (const o of p.offenders) lines.push(`- sticks out: \`${o.element}\` by ${o.by}px`);
    for (const o of p.whenOpened) lines.push(`- sticks out when opened: \`${o.element}\` by ${o.by}px`);
    for (const o of p.scrolled) lines.push(`- scrolls sideways: \`${o.element}\` hides ${o.hides}px`);
    lines.push("");
  }
  if (errors.length) {
    lines.push("## Script errors", "", ...errors.map((e) => `- ${e}`), "");
  }
  fs.writeFileSync(path.join(outDir, "report.md"), lines.join("\n"));
  console.log(`report: ${path.join(outDir, "report.md")} (${bad.length} with findings)`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
