// Shared helpers for Tabulator edit-tables.

import { getEditVersion, setEditVersion } from "./edit_version.js";

export const TABLE_DEFAULTS = {
    // "fitColumns" divides the container width among columns. We deliberately do
    // NOT use "fitDataTable"/"fitData": those measure every cell's content to size
    // the table, which on Firefox can enter a width/scrollbar feedback loop and
    // hang the page (the script-unresponsive dialog). fitColumns never measures
    // content, so it stays stable across browsers.
    layout: "fitColumns",
    keybindings: true,
    selectableRange: 1,
    editTriggerEvent: "dblclick",
    // Fixed row height (matching the 26px rows in tabulator_overrides.css) lets
    // Tabulator skip measuring each row's height. That measurement is a forced
    // synchronous reflow per row; on Firefox it compounds into a multi-second
    // freeze while the table builds. With a known height there is nothing to
    // measure, so the build stays fast across browsers.
    rowHeight: 26,
    // These grids hold at most a few hundred rows, so skip the virtual renderer:
    // its per-row offset-height measurement is a forced reflow that, like the
    // height measurement above, freezes Firefox for seconds. "basic" renders all
    // rows up front with none of that measurement.
    renderVertical: "basic",
    // Grow with the rows, like read-only tables; use the page for vertical
    // scrolling while Tabulator keeps horizontal scrolling for wide grids.
};

// Every row carries a client-side `_rid` so we can match it against the snapshot
// of the data as it was loaded, regardless of position, edits, or sorting.
let ridSeq = 0;
export const nextRid = () => ++ridSeq;

const norm = v => (v === null || v === undefined ? "" : String(v));

// Tag rows with a fresh `_rid`. Use when replacing the whole dataset (e.g. a
// "generate" button calling setData) so the new rows track correctly.
export function tagRows(rows) {
    return rows.map(r => ({ ...r, _rid: nextRid() }));
}

// --- Change-preview decorations -------------------------------------------
// Compare each row against the snapshot of the data as it loaded and show what
// Save will do: green for added rows and changed cells, red for rows pending
// deletion, plus an action button that deletes / reverts / restores the row.
//
// These are applied as pure DOM updates (classes + the action cell's markup)
// rather than via row.reformat(): reformatting a row inside a cell edit discards
// Tabulator's just-recorded undo-history entry, breaking undo/redo of edits.

const deleteButton =
    "<button type='button' class='row-delete-btn' aria-label='Delete row' title='Delete row'>×</button>";

const restoreButton = title =>
    `<button type='button' class='row-restore-btn' aria-label='${title}' title='${title}'>&#8634;</button>`;

// True when an existing row's cells differ from the loaded snapshot. Added rows
// (no snapshot) and rows already pending deletion are not "edited".
function rowIsEdited(row, original) {
    if (!original) return false;
    const data = row.getData();
    if (data._deleted) return false;
    const orig = original[data._rid];
    if (!orig) return false;
    return Object.keys(orig).some(f => norm(data[f]) !== norm(orig[f]));
}

// The action-column button for a row: restore a deleted row, revert an edited
// row to its loaded values, or (when unchanged) offer to soft-delete it.
function actionButton(row, original) {
    const data = row.getData();
    if (data._deleted) return restoreButton("Restore row");
    if (rowIsEdited(row, original)) return restoreButton("Revert changes");
    return deleteButton;
}

function decorateRow(row, original) {
    const data = row.getData();
    const orig = original ? original[data._rid] : undefined;
    const deleted = !!data._deleted;
    row.getElement().classList.toggle("row-deleted", deleted);
    row.getElement().classList.toggle("row-added", !orig && !deleted);
    row.getCells().forEach(cell => {
        const el = cell.getElement();
        const field = cell.getField();
        if (!field) {                         // action column
            el.innerHTML = actionButton(row, original);
            return;
        }
        const changed = orig && !deleted && norm(data[field]) !== norm(orig[field]);
        el.classList.toggle("cell-changed", !!changed);
    });
}

// Build a Tabulator edit-grid: shared defaults, undo/redo history, and the
// change/add/delete decorations above. `original` (keyed by `_rid`) is stashed
// on the table as `_editOriginal` for the save and delete helpers.
// Stop the grid scrolling the page when it takes focus. With range selection
// on, Tabulator focuses its scrolling body (.tabulator-tableholder) on a
// mousedown and when an edit ends, without preventScroll. On a grid taller than
// the window, with the page scrolled above it, that focus jumps the page to the
// grid's top between mousedown and mouseup: the mouseup lands on another row,
// the browser fires no click, and a click-to-open dropdown stays shut.
export function keepPageStill(table) {
    table.on("tableBuilt", () => {
        const holder = table.element.querySelector(".tabulator-tableholder");
        if (!holder) return;
        holder.focus = function (options) {
            HTMLElement.prototype.focus.call(this, { ...options, preventScroll: true });
        };
    });
}

export function createEditTable(selector, { data, columns, ...options }) {
    const rows = tagRows(data || []);
    const original = {};
    rows.forEach(({ _rid, ...rest }) => { original[_rid] = rest; });
    const decorate = row => decorateRow(row, original);

    const table = new Tabulator(selector, {
        ...TABLE_DEFAULTS,
        history: true,
        data: rows,
        columns,
        rowFormatter: decorate,
        ...options,
    });
    table._editOriginal = original;
    keepPageStill(table);
    // A cell edit can change the whole row's decoration (cells turn green, the
    // delete button becomes a revert button), so re-decorate the row after each
    // interactive edit — without row.reformat(), which would wipe the undo entry.
    table.on("cellEdited", cell => decorate(cell.getRow()));
    return table;
}

// Drop rows marked for deletion for real, then treat the surviving rows as the
// new clean baseline so all change decorations clear. Called after a save.
function rebaseline(table) {
    const original = table._editOriginal;
    if (!original) return;
    table.getRows().forEach(row => {
        if (row.getData()._deleted) row.delete();
    });
    Object.keys(original).forEach(k => delete original[k]);
    table.getRows().forEach(row => {
        const { _rid, _deleted, ...rest } = row.getData();
        original[_rid] = rest;
    });
    table.getRows().forEach(row => decorateRow(row, original));
    if (typeof table.clearHistory === "function") table.clearHistory();
}

export const deleteColumn = () => ({
    title: "",
    width: 50,
    hozAlign: "center",
    headerSort: false,
    // Three states: a deleted row offers to be un-deleted; an edited row offers
    // to revert to its loaded values; an unchanged row offers to be soft-deleted
    // (flagged red rather than removed, so the change is previewed and reversible).
    formatter: cell => actionButton(cell.getRow(), cell.getTable()._editOriginal),
    cellClick: function(e, cell) {
        const row = cell.getRow();
        const original = cell.getTable()._editOriginal;
        const data = row.getData();
        if (data._deleted) {
            row.update({ _deleted: false });
        } else if (rowIsEdited(row, original)) {
            row.update({ ...original[data._rid] });
        } else {
            row.update({ _deleted: true });
        }
        decorateRow(row, original);
    },
});

export const escapeHtml = text =>
    String(text).replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);

// A cell whose value is chosen from a list: the label plus a caret. A Tabulator
// list editor looks exactly like text until it opens, so the caret is what says
// the cell is a dropdown.
export const choiceLabel = label =>
    `<span class="cell-select">${escapeHtml(label ?? "")}` +
    `<span class="cell-select-caret" aria-hidden="true">\u25be</span></span>`;

// The caret looks like a dropdown, so one click opens it. Other editors keep
// TABLE_DEFAULTS' double-click, the spreadsheet convention; without this a
// single click on the caret only selected the cell. cell.edit() still honours
// the column's `editable`.
export const openOnClick = (e, cell) => cell.edit();

// Build {id: label} lookup from an array of {id, label}.
export function buildLookup(items) {
    const o = {};
    items.forEach(it => { o[it.id] = it.label; });
    return o;
}

// A lookup's options for Tabulator's list editor, each value typed like the
// cells (the column's value_type). Handed the {id: label} object itself, the
// editor would offer its keys as strings, and it marks the cell's current value
// with a strict indexOf: 1 never matches "1", so nothing is selected, and
// closing the list without choosing writes the empty value -- blanking the cell.
function choiceOptions(map, valueType) {
    const typed = key =>
        valueType === "bool" ? key === "true" : valueType === "str" ? key : Number(key);
    return Object.entries(map).map(([key, label]) => ({ value: typed(key), label }));
}

// Focus the input inside a Tabulator cell after entering edit mode.
export function editAndFocus(row, fieldName) {
    const cell = row.getCell(fieldName);
    cell.edit();
    setTimeout(() => {
        const input = cell.getElement().querySelector("input");
        if (input) input.focus();
    }, 0);
}

// POST table data to the current URL. payload is the body object to JSONify.
// statusEl receives "Saving...", "Saved!", or an error message.
export function postJson({ url = "", csrfToken, payload, statusEl }) {
    if (statusEl) statusEl.textContent = "Saving...";
    return fetch(url, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": csrfToken,
        },
        body: JSON.stringify(payload),
    })
    .then(resp => resp.json().then(body => ({ ok: resp.ok, body })))
    .then(({ ok, body }) => {
        if (statusEl) {
            statusEl.textContent = ok && body.ok
                ? "Saved!"
                : "Error: " + (body.errors || []).join("; ");
        }
        return { ok: ok && body.ok, body };
    })
    .catch(() => {
        if (statusEl) statusEl.textContent = "Network error.";
        return { ok: false, body: null };
    });
}

// The per-grid config the server rendered into the registry, keyed by grid id
// (the table's dom id). Carries rows, lookups, version, csrfToken, saveUrl.
export function gridConfig(gridId) {
    return (window.editgrids || {})[gridId] || {};
}

// A grid's controls are tagged data-eg="<gridId>" so several grids can share a
// page; look them up by gridId + action rather than a global element id.
function control(gridId, action) {
    return document.querySelector(
        `[data-eg="${gridId}"][data-eg-action="${action}"]`
    );
}

// Flag the grid's Save button as having unsaved changes. The `dataChanged`
// event covers inline edits and row add/delete, but a wholesale
// `table.setData()` (e.g. a Generate button) doesn't fire it, so those callers
// must mark the button dirty themselves.
export function markDirty(gridId) {
    const saveBtn = control(gridId, "save");
    if (saveBtn) saveBtn.classList.add("is-dirty");
}

// Wire the Save button to serialize rows and POST them. Rows flagged for
// deletion are dropped from the payload. The button tracks dirty state: red
// while there are unsaved changes, grey once a save succeeds (see style.css).
// A successful save also re-baselines the grid so all previews clear.
export function wireSaveButton({ table, gridId, serializeRow, beforeSave }) {
    const cfg = gridConfig(gridId);
    const saveBtn = control(gridId, "save");
    const statusEl = control(gridId, "status");
    // Optimistic-concurrency token: sent with each save, refreshed from the
    // server's response so consecutive saves from the same page don't conflict.
    // Held in the shared (keyed) edit-version store so the presence heartbeat
    // can spot when someone else has saved and warn before this user hits Save.
    setEditVersion(gridId, cfg.version);
    table.on("dataChanged", () => markDirty(gridId));
    saveBtn.addEventListener("click", function() {
        // A beforeSave returning false cancels the save (e.g. a declined confirm).
        if (beforeSave && beforeSave(table) === false) return;
        const rows = table.getData()
            .filter(r => !r._deleted)
            .map(serializeRow);
        const payload = { rows };
        const currentVersion = getEditVersion(gridId);
        if (currentVersion !== undefined) payload._version = currentVersion;
        postJson({
            url: cfg.saveUrl || "",
            csrfToken: cfg.csrfToken,
            payload,
            statusEl,
        }).then(result => {
            if (result && result.ok) {
                showNotices(gridId, cfg, result.body.notices || []);
                if (result.body && typeof result.body.version === "number") {
                    setEditVersion(gridId, result.body.version);
                }
                rebaseline(table);
                saveBtn.classList.remove("is-dirty");
                syncUndoRedo(table, gridId);
            }
            // On a conflict the button stays dirty so unsaved edits aren't lost;
            // postJson already shows the server's "reload" message in save-status.
        });
    });
}

// Show the server's post-save warnings (``save_notices``) under the toolbar,
// replacing any from the previous save. A notice's action is a plain form POST,
// so it works through the server's no-JS path and lands on whatever page that
// redirects to.
function showNotices(gridId, cfg, notices) {
    const box = control(gridId, "notices");
    if (!box) return;
    box.replaceChildren();
    for (const notice of notices) {
        const div = document.createElement("div");
        div.className = "eg-notice";
        const text = document.createElement("span");
        text.textContent = notice.text;
        div.append(text);
        if (notice.action) {
            const form = document.createElement("form");
            form.method = "post";
            form.action = notice.action.url;
            const fields = { csrfmiddlewaretoken: cfg.csrfToken, ...notice.action.fields };
            for (const [name, value] of Object.entries(fields)) {
                const input = document.createElement("input");
                input.type = "hidden";
                input.name = name;
                input.value = value;
                form.append(input);
            }
            const button = document.createElement("button");
            button.type = "submit";
            button.textContent = notice.action.label;
            form.append(button);
            div.append(form);
        }
        box.append(div);
    }
}

// Wire the Add Row button. `template` is a row dict, or a function (table) => dict
// to compute one from current data. Every new row gets a `_rid` so it previews
// as added. If `focusField` is set, the new row's cell for that field is opened.
// Grids with a custom add flow (e.g. entrants) have no generic add button; skip
// wiring rather than throwing on the missing control.
export function wireAddRowButton({ table, gridId, template, focusField }) {
    const addBtn = control(gridId, "add");
    if (!addBtn) return;
    addBtn.addEventListener("click", function() {
        const base = typeof template === "function" ? template(table) : { ...template };
        const promise = table.addRow({ ...base, _rid: nextRid() });
        if (focusField) {
            promise.then(r => editAndFocus(r, focusField));
        }
    });
}

// Wire optional Undo / Redo buttons (data-eg-action undo/redo) to Tabulator's
// history. Ctrl/Cmd+Z and Ctrl/Cmd+Y work natively once `history: true` is set;
// these buttons just make it discoverable and reflect availability.
export function wireUndoRedo(table, gridId) {
    const undoBtn = control(gridId, "undo");
    const redoBtn = control(gridId, "redo");
    if (!undoBtn || !redoBtn) return;
    undoBtn.disabled = true;
    redoBtn.disabled = true;
    undoBtn.addEventListener("click", () => table.undo());
    redoBtn.addEventListener("click", () => table.redo());
    // An undo/redo changes cell values; refresh every row's decoration to match.
    const redecorateAll = () => table.getRows().forEach(r => decorateRow(r, table._editOriginal));
    // dataChanged fires just before the history entry is recorded, so read the
    // sizes on the next tick to reflect the action that just happened.
    const sync = () => setTimeout(() => syncUndoRedo(table, gridId), 0);
    table.on("dataChanged", sync);
    table.on("historyUndo", () => { redecorateAll(); sync(); });
    table.on("historyRedo", () => { redecorateAll(); sync(); });
}

function syncUndoRedo(table, gridId) {
    const undoBtn = control(gridId, "undo");
    const redoBtn = control(gridId, "redo");
    if (!undoBtn || !redoBtn) return;
    try {
        undoBtn.disabled = table.getHistoryUndoSize() === 0;
        redoBtn.disabled = table.getHistoryRedoSize() === 0;
    } catch (e) {
        // History module not ready yet; buttons stay disabled until first edit.
    }
}

// Build a Tabulator column from one declarative Column spec (see editgrid.grids).
// `choice` columns resolve their value->label map from a static `values` or the
// grid's lookups; the resolved map is stashed on cfg._lookups[field] so custom
// code (e.g. create-player) can extend it live.
function columnFromSpec(c, cfg) {
    const col = { title: c.title, field: c.field };
    // Hidden columns stay in the row data (so they serialize on save) but are
    // not rendered.
    if (c.hidden) col.visible = false;
    if (c.width) col.width = c.width;
    if (c.min_width) col.minWidth = c.min_width;
    if (c.align) col.hozAlign = c.align;
    if (c.kind === "number") {
        col.editor = "number";
        col.editorParams = { min: c.min != null ? c.min : 0 };
    } else if (c.kind === "text") {
        col.editor = "input";
    } else if (c.kind === "choice") {
        const map = c.values || buildLookup(cfg.lookups[c.lookup] || []);
        cfg._lookups[c.field] = map;
        col.editor = "list";
        col.editorParams = {
            // A function, so options added to the map later still appear.
            valuesLookup: () => choiceOptions(map, c.value_type),
            autocomplete: c.autocomplete,
            // Tabulator rejects listOnEmpty without autocomplete.
            ...(c.autocomplete ? { listOnEmpty: true } : {}),
        };
        if (c.editable === false) {
            col.formatter = cell => escapeHtml(map[cell.getValue()] ?? "");
        } else {
            col.formatter = cell => choiceLabel(map[cell.getValue()]);
            col.cellClick = openOnClick;
        }
        if (!col.minWidth) col.minWidth = 150;
    } else if (c.kind === "flag") {
        // A real checkbox, always visible, toggled by one click on the cell.
        //
        // Not Tabulator's `tickCross` editor: that draws a tick and only turns
        // into a checkbox once the cell is being edited, so setting a flag
        // costs two clicks and the column reads as glyphs rather than as
        // controls. Not a bare `tickCross` formatter either, for the same
        // reason.
        //
        // The toggle goes through `cell.setValue`, which fires `cellEdited` and
        // `dataChanged` — so the row's dirty decoration, the Save button's
        // dirty state and undo/redo all keep working, which a hand-rolled
        // checkbox that wrote to the row data would not.
        const editable = c.editable !== false;
        col.hozAlign = col.hozAlign || "center";
        col.formatter = cell => {
            const box = document.createElement("input");
            box.type = "checkbox";
            box.checked = cell.getValue() === true;
            box.disabled = !editable;
            // The cell handles the click, not the box: letting the input take
            // it too would toggle twice and fight the re-render.
            box.style.pointerEvents = "none";
            box.tabIndex = -1;
            return box;
        };
        if (editable) {
            col.cssClass = "editgrid-flag";
            col.cellClick = (e, cell) => cell.setValue(cell.getValue() !== true);
        }
    }
    // kind "display": no editor — read-only text. `editable: false` also drops
    // whatever editor its kind would have given it (the flag kind hands out no
    // editor at all, so this only matters to the others).
    if (c.editable === false) delete col.editor;
    return col;
}

// Tabulator columns for a grid, from its declarative spec, plus the delete column.
export function buildColumns(gridId) {
    const cfg = gridConfig(gridId);
    cfg._lookups = {};
    const cols = (cfg.columns || []).map(c => columnFromSpec(c, cfg));
    cols.push(deleteColumn());
    return cols;
}

// The resolved value->label map for a choice column (so custom code can extend
// it live, e.g. adding a newly-created player to the dropdown).
export function lookupMap(gridId, field) {
    return (gridConfig(gridId)._lookups || {})[field];
}

// Row serializer derived from the column spec: each field is coerced per its
// value_type (int -> parseInt||null, bool -> true/"true", str -> as-is).
export function serializeRow(gridId) {
    const cols = gridConfig(gridId).columns || [];
    return (r) => {
        const out = {};
        for (const c of cols) {
            const v = r[c.field];
            if (c.value_type === "bool") out[c.field] = v === true || v === "true";
            else if (c.value_type === "str") out[c.field] = v;
            else out[c.field] = parseInt(v) || null;
        }
        return out;
    };
}
