// Upload-and-check forms: one click only, and say what's happening while the check runs.
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

function showError(text) {
  const banner = document.getElementById("error-banner");
  banner.textContent = text;
  banner.hidden = false;
}

document.addEventListener("submit", (e) => {
  const form = e.target;
  if (!form.matches("[data-busy]")) return;
  const file = form.querySelector("input[type=file]")?.files[0];
  if (file && file.size > MAX_UPLOAD_BYTES) {
    e.preventDefault();
    showError("That file is over 10 MB. Export a smaller image, or a PDF of 5 pages or fewer.");
    return;
  }
  const button = form.querySelector("button[type=submit]");
  button.setAttribute("aria-busy", "true");
  button.disabled = true;
  const message = form.querySelector(".busy-message");
  if (message) message.hidden = false;
});

// A panel's submit (marketer Submit, reviewer decision) waits until every autosaved field
// ([data-save]) matches what the server last saved, and won't go while a save failed: a save
// started mid-edit can finish while a newer one is still queued, so "nothing in flight" isn't
// enough. The panel's data-waits-for-saves holds the message for a failed save.
const saving = new Set();
const failed = new Set();
let held = null; // {panel, value}: the submit waiting for saves, and which button sent it

// Fields with data-save set autocomplete="off": otherwise Firefox restores typed text on reload
// and the snapshot below records unsaved text as saved.
const valueOf = (el) => (el.tagName === "FORM" ? new URLSearchParams(new FormData(el)).toString() : el.value);
const unsaved = () => [...document.querySelectorAll("[data-save]")].filter((el) => valueOf(el) !== el.dataset.saved);
const saveAll = () => unsaved().forEach((el) => htmx.trigger(el, "change"));
document.querySelectorAll("[data-save]").forEach((el) => { el.dataset.saved = valueOf(el); });

// A flag call is saved with the call the page last showed, so the server can refuse a stale page
// (another reviewer changed the flag since). Kept out of the form so the snapshot above ignores it.
const callOf = (form) => form.querySelector("input[name=decision]:checked")?.value ?? "";
const noteOf = (form) => form.querySelector("textarea[name=note]").value.trim();
// noteAtReal: the note when the page started showing the flag as a real issue. Flipping it to
// "not an issue" with that note still there would make the real-issue reason the overturn reason,
// so that save waits until the reviewer writes why. Notes typed since then count, in either order.
const track = (f) => { if (f.dataset.shown === "real_issue") f.dataset.noteAtReal ??= noteOf(f); else delete f.dataset.noteAtReal; };
document.querySelectorAll("form.decide").forEach((f) => { f.dataset.shown = callOf(f); track(f); });
const overturnHeld = (f) => f.dataset.shown === "real_issue" && callOf(f) === "not_an_issue"
  && noteOf(f) === f.dataset.noteAtReal;
const savedMark = (f) => f.querySelector("[id^=saved-]");
document.addEventListener("htmx:configRequest", (e) => {
  if (e.detail.elt.matches("form.decide")) e.detail.parameters.shown = e.detail.elt.dataset.shown;
});

document.addEventListener("htmx:beforeRequest", (e) => {
  const el = e.detail.elt;
  if (!el.matches("[data-save]")) return;
  if (el.matches("form.decide") && overturnHeld(el)) {
    e.preventDefault();
    el.querySelector(".note-hint").textContent = el.dataset.overturnHint;
    el.querySelector("textarea[name=note]").focus();
    if (held) { held = null; showError(el.dataset.overturnHint); }
    return;
  }
  saving.add(el);
  el.dataset.sending = valueOf(el);
  el.querySelector(".note-hint")?.replaceChildren();
});

document.addEventListener("htmx:afterRequest", (e) => {
  const el = e.detail.elt;
  if (!el.matches("[data-save]")) return;
  saving.delete(el);
  if (e.detail.successful) {
    el.dataset.saved = el.dataset.sending;
    if (el.matches("form.decide")) {
      el.dataset.shown = new URLSearchParams(el.dataset.sending).get("decision") ?? "";
      track(el);
    }
    failed.delete(el);
  } else {
    failed.add(el);
    // Don't leave an earlier "Saved" next to the error.
    if (el.matches("form.decide")) savedMark(el).innerHTML = '<small class="error">Not saved</small>';
  }
  if (!held || saving.size) return;
  const panel = document.getElementById(held.panel);
  if (!panel) {
    held = null;
  } else if (failed.size) {
    held = null;
    showError(panel.dataset.waitsForSaves);
  } else if (unsaved().length) {
    saveAll();
  } else {
    // The save redrew the panel's buttons; find the one that was clicked, and submit only if
    // it's still enabled.
    const button = [...panel.querySelectorAll("button[type=submit]")].find((b) => b.value === held.value);
    held = null;
    if (button && !button.disabled) button.form.requestSubmit(button);
  }
});

document.addEventListener("submit", (e) => {
  const panel = e.target.closest("[data-waits-for-saves]");
  if (!panel) return;
  if (panel.dataset.sent) {
    e.preventDefault();
    e.stopImmediatePropagation();
  } else if (failed.size) {
    e.preventDefault();
    e.stopImmediatePropagation();
    showError(panel.dataset.waitsForSaves);
  } else if ([...document.querySelectorAll("form.decide")].some(overturnHeld)) {
    e.preventDefault();
    e.stopImmediatePropagation();
    const form = [...document.querySelectorAll("form.decide")].find(overturnHeld);
    showError(form.dataset.overturnHint);
    form.querySelector("textarea[name=note]").focus();
  } else if (saving.size || unsaved().length) {
    e.preventDefault();
    e.stopImmediatePropagation();
    held = { panel: panel.id, value: e.submitter?.value ?? "" };
    // Leaving a box already started a save; this covers an edit with no save coming.
    if (!saving.size) saveAll();
  }
});

// Irreversible buttons ask first. After the save gate, so a held submit asks once, when it goes.
document.addEventListener("submit", (e) => {
  if (e.submitter?.dataset.confirm && !confirm(e.submitter.dataset.confirm)) e.preventDefault();
});

// One decision per page: a double click would send a second POST that lands on a 409.
// Disabling the button instead would drop its value from the form.
document.addEventListener("submit", (e) => {
  const panel = e.target.closest("[data-waits-for-saves]");
  if (panel && !e.defaultPrevented) panel.dataset.sent = "true";
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) document.querySelectorAll("[data-sent]").forEach((el) => delete el.dataset.sent);
});

// Tabs on the review page.
document.addEventListener("click", (e) => {
  const tab = e.target.closest("[role=tab]");
  if (!tab) return;
  tab.closest("[role=tablist]").querySelectorAll("[role=tab]").forEach((t) => {
    t.setAttribute("aria-selected", t === tab);
    document.getElementById(t.getAttribute("aria-controls")).hidden = t !== tab;
  });
});

document.addEventListener("htmx:responseError", (e) => {
  // Our errors are one plain sentence; Flask's 403/404/500 pages are HTML.
  const text = (e.detail.xhr.responseText || "").trim();
  const plain = text && text.length < 300 && !text.startsWith("<");
  showError(plain ? text : "Something went wrong. Refresh and try again.");
});

document.addEventListener("htmx:sendError", () => {
  showError("Couldn't reach the server. Check your connection and try again.");
});

document.addEventListener("change", (e) => {
  if (e.target.name === "channel") {
    const field = document.getElementById("affiliate-field");
    if (field) field.hidden = e.target.value !== "affiliate";
  }
  // A chosen file replaces the text box, so its prefilled text doesn't trip "not both".
  if (e.target.type === "file") {
    const text = e.target.form?.querySelector("textarea[name=text]");
    if (text) text.disabled = e.target.files.length > 0;
  }
});
