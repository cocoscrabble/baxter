const fs = require("node:fs");
const path = require("node:path");

const { expect, test } = require("@playwright/test");

const longPlayerName = "Christopher Alexander-Lewis";
const longPlayerLabel = `${longPlayerName} (#12)`;
const mobileWidths = [320, 360, 375, 390, 414, 430, 600];

const stylesheet = fs.readFileSync(
  path.join(__dirname, "../../static/css/style.css"),
  "utf8",
);

function standingsTable({ includeFirsts, includeTies = true }) {
  const firstsHeading = includeFirsts
    ? '<th class="num standings-firsts">Firsts</th>'
    : "";
  const rows = [
    ["Alec Sjöholm", "1", "16-4", "1977", "10", false],
    ["Jennifer Clinchy", "7", includeTies ? "10.5-9.5" : "14-6", "1032", "9", false],
    ["Evans Clinchy", "2", includeTies ? "9.5-10.5" : "13-7", "224", "10", false],
    [longPlayerName, "12", includeTies ? "10.5-3.5" : "10-4", "576", "10", false],
    ["Eric Fox", "5", "10-10", "-42", "10", true],
  ]
    .map(([player, number, score, spread, firsts, dropped]) => `
      <tr>
        <td class="num standings-rank">1</td>
        <td class="standings-player" title="${player} (#${number})${dropped ? " — withdrew" : ""}">
          <span class="standings-player-name">${player}</span>
          <span class="standings-player-number">(#${number})</span>
          ${dropped ? '<span class="badge badge--tag badge-dropped">withdrew</span>' : ""}
        </td>
        <td class="num standings-record">${score}</td>
        <td class="num standings-spread">${spread}</td>
        ${includeFirsts ? `<td class="num standings-firsts">${firsts}</td>` : ""}
      </tr>`)
    .join("");

  return `
    <div class="table-scroll table-narrow" data-testid="standings-scroll">
      <table class="standings-table">
        <thead>
          <tr>
            <th class="num standings-rank">Rank</th>
            <th class="standings-player">Player</th>
            <th class="num standings-record">W-L</th>
            <th class="num standings-spread">Spread</th>
            ${firstsHeading}
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

async function renderStandings(page, options) {
  await page.setContent(`
    <!doctype html>
    <html>
      <head><style>${stylesheet}</style></head>
      <body>
        <main class="app-main">
          <div class="page">
            <div id="standings-content">
              <div id="round-tab-content">${standingsTable(options)}</div>
            </div>
          </div>
        </main>
      </body>
    </html>`);
}

async function cellLineCounts(locator) {
  return locator.evaluateAll((cells) =>
    cells.map((cell) => {
      const range = document.createRange();
      range.selectNodeContents(cell);
      const lineTops = new Set(
        [...range.getClientRects()]
          .filter((rect) => rect.width > 0 && rect.height > 0)
          .map((rect) => Math.round(rect.top)),
      );
      return {
        classes: [...cell.classList],
        lines: lineTops.size,
        text: cell.textContent.replace(/\s+/g, " ").trim(),
        whiteSpace: getComputedStyle(cell).whiteSpace,
      };
    }),
  );
}

async function expectNumericCellsToFit(page) {
  const cells = await page.locator(".standings-table .num").evaluateAll((elements) =>
    elements.map((element) => ({
      clientWidth: element.clientWidth,
      scrollWidth: element.scrollWidth,
      text: element.textContent.trim(),
    })),
  );
  for (const cell of cells) {
    expect(cell.scrollWidth, cell.text).toBeLessThanOrEqual(cell.clientWidth);
  }
}

async function expectStandingsAlignment(page, { includeFirsts }) {
  const expected = [
    [".standings-rank", "right"],
    [".standings-player", "left"],
    [".standings-record", "center"],
    [".standings-spread", "right"],
  ];
  if (includeFirsts) {
    expected.push([".standings-firsts", "right"]);
  }

  for (const [selector, textAlign] of expected) {
    const cells = page.locator(`.standings-table ${selector}`);
    expect(await cells.count(), selector).toBeGreaterThan(0);
    const styles = await cells.evaluateAll((elements) =>
      elements.map((element) => ({
        fontVariantNumeric: getComputedStyle(element).fontVariantNumeric,
        textAlign: getComputedStyle(element).textAlign,
      })),
    );
    expect(styles.every((style) => style.textAlign === textAlign), selector).toBe(true);
    if (selector !== ".standings-player") {
      expect(
        styles.every((style) => style.fontVariantNumeric.includes("tabular-nums")),
        selector,
      ).toBe(true);
    }
  }
}

for (const width of mobileWidths) {
  for (const includeFirsts of [false, true]) {
    test(`mobile standings fit at ${width}px${includeFirsts ? " with Firsts" : ""}`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 812 });
      await renderStandings(page, { includeFirsts });

      const nonPlayerCells = page.locator(
        ".standings-table th:not(.standings-player), .standings-table td:not(.standings-player)",
      );
      const nonPlayerMeasurements = await cellLineCounts(nonPlayerCells);
      expect(nonPlayerMeasurements).not.toHaveLength(0);
      for (const measurement of nonPlayerMeasurements) {
        expect(measurement, measurement.text).toMatchObject({
          lines: 1,
          whiteSpace: "nowrap",
        });
      }
      await expectNumericCellsToFit(page);
      await expectStandingsAlignment(page, { includeFirsts });

      const overflow = await page.getByTestId("standings-scroll").evaluate((element) => ({
        clientWidth: element.clientWidth,
        scrollWidth: element.scrollWidth,
        pageWidth: document.documentElement.scrollWidth,
        viewportWidth: window.innerWidth,
      }));
      expect(overflow.scrollWidth).toBe(overflow.clientWidth);
      expect(overflow.pageWidth).toBeLessThanOrEqual(overflow.viewportWidth);

      const allCellMeasurements = await cellLineCounts(
        page.locator(".standings-table th, .standings-table td"),
      );
      expect(
        allCellMeasurements
          .filter(({ lines }) => lines > 1)
          .every(({ classes }) => classes.includes("standings-player")),
      ).toBe(true);

      const longPlayer = page.locator(`td[title="${longPlayerLabel}"]`);
      const longPlayerFit = await longPlayer.evaluate((cell) => ({
        clientWidth: cell.clientWidth,
        scrollWidth: cell.scrollWidth,
        text: cell.textContent.replace(/\s+/g, " ").trim(),
        textOverflow: getComputedStyle(cell.querySelector(".standings-player-name")).textOverflow,
        whiteSpace: getComputedStyle(cell).whiteSpace,
      }));
      expect(longPlayerFit).toMatchObject({
        text: longPlayerLabel,
        textOverflow: "clip",
        whiteSpace: "normal",
      });
      expect(longPlayerFit.scrollWidth).toBeLessThanOrEqual(longPlayerFit.clientWidth);
      if (width === 320) {
        const [longPlayerMeasurement] = await cellLineCounts(longPlayer);
        expect(longPlayerMeasurement.lines).toBeGreaterThan(1);
      }

      const number = longPlayer.locator(".standings-player-number");
      expect(await number.innerText()).toBe("(#12)");
      const numberFit = await number.evaluate((element) => {
        const numberRect = element.getBoundingClientRect();
        const cellRect = element.closest("td").getBoundingClientRect();
        return {
          fits: numberRect.left >= cellRect.left && numberRect.right <= cellRect.right,
          whiteSpace: getComputedStyle(element).whiteSpace,
        };
      });
      expect(numberFit).toEqual({ fits: true, whiteSpace: "nowrap" });

      const dropped = page.locator('td[title="Eric Fox (#5) — withdrew"]');
      const droppedTagFit = await dropped.locator(".badge-dropped").evaluate((tag) => {
        const tagRect = tag.getBoundingClientRect();
        const cellRect = tag.closest("td").getBoundingClientRect();
        return {
          fits: tagRect.left >= cellRect.left && tagRect.right <= cellRect.right,
          text: tag.textContent,
          whiteSpace: getComputedStyle(tag).whiteSpace,
        };
      });
      expect(droppedTagFit).toEqual({
        fits: true,
        text: "withdrew",
        whiteSpace: "nowrap",
      });
    });
  }
}

test("tie records widen the W-L column to its widest value", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await renderStandings(page, { includeFirsts: true, includeTies: false });
  const wholeRecordWidth = await page.locator("th.standings-record").evaluate(
    (element) => element.getBoundingClientRect().width,
  );

  await renderStandings(page, { includeFirsts: true, includeTies: true });
  const tieRecordWidth = await page.locator("th.standings-record").evaluate(
    (element) => element.getBoundingClientRect().width,
  );

  expect(tieRecordWidth).toBeGreaterThan(wholeRecordWidth);
  await expectNumericCellsToFit(page);
  await expectStandingsAlignment(page, { includeFirsts: true });
});

test("desktop standings fill the container without horizontal scrolling", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  await renderStandings(page, { includeFirsts: true });

  const dimensions = await page.getByTestId("standings-scroll").evaluate((element) => ({
    clientWidth: element.clientWidth,
    scrollWidth: element.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBe(dimensions.clientWidth);
  await expectNumericCellsToFit(page);
  await expectStandingsAlignment(page, { includeFirsts: true });

  const measurements = await cellLineCounts(
    page.locator(".standings-table th, .standings-table td"),
  );
  expect(
    measurements
      .filter(({ lines }) => lines > 1)
      .every(({ classes }) => classes.includes("standings-player")),
  ).toBe(true);
});

for (const width of [390, 1100]) {
  for (const players of [32, 60]) {
    test(`all ${players} standings rows fit without an internal scrollbar at ${width}px`, async ({ page }) => {
      await page.setViewportSize({width, height: 800});
      await renderStandings(page, {includeFirsts: true});
      await page.locator('.standings-table tbody').evaluate((body, count) => {
        const row = body.firstElementChild.cloneNode(true);
        body.replaceChildren(...Array.from({length: count}, (_, i) => {
          const copy = row.cloneNode(true);
          copy.querySelector('.standings-rank').textContent = `${i + 1}.`;
          return copy;
        }));
      }, players);
      const size = await page.getByTestId('standings-scroll').evaluate(el => ({
        client: el.clientHeight, scroll: el.scrollHeight,
      }));
      expect(size.scroll).toBeLessThanOrEqual(size.client + 1);
      await expect(page.locator('.standings-table tbody tr')).toHaveCount(players);
      await page.locator('.standings-table tbody tr').last().scrollIntoViewIfNeeded();
      await expect(page.locator('.standings-table tbody tr').last()).toBeInViewport();
      // Other read-only tables also grow with their content.
      const internallyScrolled = await page.evaluate(() => {
        const el = document.createElement('div');
        el.className = 'table-scroll';
        el.innerHTML = '<div style="height:3000px"></div>';
        document.body.append(el);
        return el.scrollHeight > el.clientHeight;
      });
      expect(internallyScrolled).toBe(false);
    });
  }
}
