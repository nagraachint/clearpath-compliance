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

// Submit waits until every note box matches what the server last saved, and won't go while a
// note failed to save. A save started mid-edit can finish while a newer one is still queued,
// so "nothing in flight" alone isn't enough.
const NOTE_NOT_SAVED = "A note didn't save, so the ad wasn't submitted. Refresh the page and check your notes.";
const savingNotes = new Set();
const failedNotes = new Set();
let submitWaiting = false;

const unsavedNotes = () => [...document.querySelectorAll("textarea[name=note]")]
  .filter((t) => t.value.trim() !== (t.dataset.saved || "").trim());

document.addEventListener("htmx:beforeRequest", (e) => {
  if (e.target.name !== "note") return;
  savingNotes.add(e.target);
  e.target.dataset.sending = e.target.value;
});

document.addEventListener("htmx:afterRequest", (e) => {
  const note = e.target;
  if (note.name !== "note") return;
  savingNotes.delete(note);
  if (e.detail.successful) {
    note.dataset.saved = note.dataset.sending;
    failedNotes.delete(note);
  } else {
    failedNotes.add(note);
  }
  if (!submitWaiting || savingNotes.size) return;
  if (failedNotes.size) {
    submitWaiting = false;
    showError(NOTE_NOT_SAVED);
  } else if (unsavedNotes().length) {
    unsavedNotes().forEach((t) => htmx.trigger(t, "change"));
  } else {
    submitWaiting = false;
    // The save redrew the panel; submit only if its button is still enabled.
    const form = document.querySelector("#submit-panel form");
    if (form && !form.querySelector("button:disabled")) form.requestSubmit();
  }
});

document.addEventListener("submit", (e) => {
  if (!e.target.closest("#submit-panel")) return;
  if (failedNotes.size) {
    e.preventDefault();
    showError(NOTE_NOT_SAVED);
  } else if (savingNotes.size || unsavedNotes().length) {
    e.preventDefault();
    submitWaiting = true;
    // Leaving the box already started a save; this covers an edit with no save coming.
    if (!savingNotes.size) unsavedNotes().forEach((t) => htmx.trigger(t, "change"));
  }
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
