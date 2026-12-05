// Feedback page: lists the suggestions sent to the bot on Telegram, with a
// link to the GitHub issue each one was uploaded as. Whether a suggestion is
// done is tracked on GitHub (closed issue), not here.

// Escapes text for safe insertion into HTML.
function esc(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// Formats an ISO timestamp as a short local date/time.
function fmtDate(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleString("de-DE", {
    day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

// Renders the counts at the top of the page.
function renderSummary(entries) {
  const uploaded = entries.filter(e => e.issue_url).length;
  const withListing = entries.filter(e => e.listing && e.listing.url).length;
  document.getElementById("feedbackSummary").innerHTML = `
    <div class="feedback-stat"><span>${entries.length}</span>Vorschläge</div>
    <div class="feedback-stat up"><span>${uploaded}</span>Auf GitHub</div>
    <div class="feedback-stat"><span>${withListing}</span>Mit Anzeige</div>`;
}

// Renders the bot message a suggestion was a reply to.
function renderListing(l) {
  if (!l) return "";
  const link = l.url
    ? `<div class="feedback-listing"><a href="${esc(l.url)}" target="_blank" rel="noopener">${esc(l.title)}</a></div>`
    : "";
  const summary = l.url ? "Meldung" : "Antwort auf Nachricht";
  return `${link}<details class="feedback-details"><summary>${summary}</summary><pre>${esc(l.message)}</pre></details>`;
}

// Renders the GitHub issue link, or a note that it's still waiting for upload.
function renderIssue(e) {
  if (e.issue_url) {
    return `<a class="feedback-issue" href="${esc(e.issue_url)}" target="_blank" rel="noopener">Issue #${esc(e.issue_number)}</a>`;
  }
  return `<span class="muted">noch nicht auf GitHub</span>`;
}

// Renders all suggestions, newest first.
function renderList(entries) {
  document.getElementById("feedbackList").innerHTML = entries.map(e => `
    <div class="feedback-item">
      <div class="feedback-head">
        <span class="muted">${fmtDate(e.created_at)} · ${esc(e.sender)}</span>
        ${renderIssue(e)}
      </div>
      <p class="feedback-text">${esc(e.text)}</p>
      ${renderListing(e.listing)}
    </div>`).join("");
  document.getElementById("feedbackEmpty").hidden = entries.length > 0;
}

// Loads all suggestions from the server and renders the page.
async function fetchFeedback() {
  try {
    const res = await fetch("/api/feedback");
    const entries = (await res.json()).entries;
    renderSummary(entries);
    renderList(entries);
  } catch (_) {}
}

document.addEventListener("DOMContentLoaded", fetchFeedback);
