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
function showTab(panelId) {
  const tab = document.querySelector(`[role=tab][aria-controls="${panelId}"]`);
  if (!tab) return; // no tab bar: the panel is always shown
  tab.closest("[role=tablist]").querySelectorAll("[role=tab]").forEach((t) => {
    t.setAttribute("aria-selected", t === tab);
    document.getElementById(t.getAttribute("aria-controls")).hidden = t !== tab;
  });
}
document.addEventListener("click", (e) => {
  const tab = e.target.closest("[role=tab]");
  if (tab) showTab(tab.getAttribute("aria-controls"));
});

// Linked highlighting, review page: clicking a flag card lights up its phrase in the ad text
// (switching to that tab), and clicking a phrase lights up and focuses its card. The ad text has
// a number label (a.n#q-N) before the marks of quote N. Overlapping quotes split into several
// marks, so a phrase is the run of marks after its label; where quotes overlap that's approximate.
const isLabel = (node) => node?.nodeType === 1 && node.matches("a.n");
const isMark = (node) => node?.nodeType === 1 && node.tagName === "MARK";
function phraseOf(n) {
  const label = document.getElementById(`q-${n}`);
  if (!label) return [];
  const parts = [label];
  let node = label.nextSibling;
  while (isLabel(node)) node = node.nextSibling; // several quotes can start at the same word
  while (isMark(node)) { parts.push(node); node = node.nextSibling; }
  return parts;
}
function flagOfMark(mark) {
  let node = mark.previousSibling;
  while (node && !isLabel(node)) node = node.previousSibling;
  return node ? node.id.slice(2) : null;
}
function linkFlag(n, from) {
  document.querySelectorAll(".ad-text .active, .flag-list .flag.active").forEach((el) => el.classList.remove("active"));
  const card = document.getElementById(`flag-${n}`);
  const phrase = phraseOf(n);
  card?.classList.add("active");
  phrase.forEach((el) => el.classList.add("active"));
  if (from === "card") {
    if (!phrase.length) return; // a missing element or visual issue: nothing to point at
    showTab("tab-text");
    phrase[phrase.length > 1 ? 1 : 0].scrollIntoView({ block: "center", behavior: "smooth" });
  } else if (card) {
    card.scrollIntoView({ block: "nearest", behavior: "smooth" });
    const call = card.querySelector("input[name=decision]:checked") ?? card.querySelector("input[name=decision]");
    if (call) call.focus({ preventScroll: true });
    else { card.tabIndex = -1; card.focus({ preventScroll: true }); }
  }
}
document.addEventListener("click", (e) => {
  if (!e.target.closest(".review-grid")) return;
  const phrase = e.target.closest(".ad-text a.n, .ad-text mark");
  if (phrase) {
    e.preventDefault();
    const n = isLabel(phrase) ? phrase.id.slice(2) : flagOfMark(phrase);
    if (n) linkFlag(n, "phrase");
    return;
  }
  const toCard = e.target.closest('a[href^="#flag-"]'); // "flag 2" links on the Changes tab
  if (toCard) {
    e.preventDefault();
    linkFlag(toCard.getAttribute("href").slice(6), "phrase");
    return;
  }
  const card = e.target.closest(".flag-list article.flag[id^=flag-]");
  if (!card || e.target.closest('form, textarea, input, label, button, a:not([href^="#q-"])')) return;
  e.preventDefault();
  linkFlag(card.id.slice(5), "card");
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

// Review page, undecided version only: selecting ad text offers "Add to feedback", which quotes
// the selection into the decision comment. Plain text only; the number labels before flagged
// phrases are left out of the quote.
const quotePop = document.getElementById("quote-to-comment");
if (quotePop) {
  const comment = document.querySelector("#decision-panel textarea[name=comment]");
  const popError = quotePop.querySelector(".error");
  let quote = "";
  const hidePop = () => { quotePop.hidden = true; popError.textContent = ""; quote = ""; };
  const selectedQuote = () => {
    const sel = document.getSelection();
    if (!sel.rangeCount || sel.isCollapsed) return null;
    const range = sel.getRangeAt(0);
    const start = range.startContainer.parentElement?.closest(".ad-text");
    if (!start || start.closest("[hidden]") || !start.contains(range.endContainer)) return null;
    const frag = range.cloneContents();
    frag.querySelectorAll("a.n").forEach((a) => a.remove());
    const text = frag.textContent.replace(/\s+/g, " ").trim();
    return text ? { text, rect: range.getBoundingClientRect() } : null;
  };
  document.addEventListener("selectionchange", () => {
    const found = selectedQuote();
    if (!found) return hidePop();
    if (found.text === quote && !quotePop.hidden) return;
    quote = found.text;
    popError.textContent = "";
    quotePop.hidden = false;
    const { rect } = found;
    const above = rect.top - quotePop.offsetHeight - 8;
    quotePop.style.top = `${above > 8 ? above : rect.bottom + 8}px`;
    quotePop.style.left = `${Math.max(8, Math.min(rect.left + rect.width / 2 - quotePop.offsetWidth / 2,
      window.innerWidth - quotePop.offsetWidth - 8))}px`;
  });
  // Keep the selection when the button is pressed.
  quotePop.addEventListener("mousedown", (e) => e.preventDefault());
  quotePop.querySelector("button").addEventListener("click", () => {
    if (!quote) return;
    const existing = comment.value.replace(/\s+$/, "");
    const value = `${existing}${existing ? "\n" : ""}“${quote}” `;
    if (value.length > comment.maxLength) {
      popError.textContent = `Too long to add: the comment is limited to ${comment.maxLength.toLocaleString()} characters.`;
      return;
    }
    comment.value = value;
    comment.dispatchEvent(new Event("input", { bubbles: true }));
    document.getSelection().removeAllRanges();
    hidePop();
    comment.focus();
    comment.setSelectionRange(value.length, value.length);
    comment.scrollTop = comment.scrollHeight;
  });
  // A click elsewhere doesn't always clear the selection (or fire selectionchange).
  document.addEventListener("mousedown", (e) => { if (!quotePop.contains(e.target)) hidePop(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hidePop(); });
  document.addEventListener("scroll", () => { if (!quotePop.hidden) hidePop(); }, true);
}
