"use strict";

const id = decodeURIComponent(location.pathname.split("/").pop());
const message = document.getElementById("message");
const loading = document.getElementById("loading");
const fields = document.getElementById("approval-fields");
const form = document.getElementById("approval-form");
const button = document.getElementById("approve");
const credential = document.getElementById("credential");
let revision;

function showMessage(text, error = false) {
  message.textContent = text;
  message.className = error ? "alert error-alert approval-message" : "request-status approval-message";
}

async function loadRevision() {
  try {
    const response = await fetch(`/knowledge/revisions/${encodeURIComponent(id)}`);
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Could not load revision.");
    revision = data;
    for (const [element, value] of Object.entries({question: data.originating_question, title: data.title, answer: data.proposed_text, revision: data.revision_id, scope: data.scope, hash: data.content_sha256, status: data.status})) {
      document.getElementById(element).textContent = value;
    }
    document.getElementById("review").hidden = false;
    loading.hidden = true;
    const approvable = data.status === "draft";
    button.disabled = !approvable;
    credential.disabled = !approvable;
    showMessage(approvable ? "Review the proposed answer and enter your credential to approve." : `This revision is already ${data.status.replaceAll("_", " ")}; approval is unavailable.`);
  } catch (error) {
    loading.textContent = error.message || "Could not load revision.";
    loading.className = "alert error-alert";
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!revision || revision.status !== "draft") return;
  button.disabled = true;
  showMessage("Submitting approval…");
  try {
    const response = await fetch(`/knowledge/revisions/${encodeURIComponent(id)}/approve`, {
      method: "POST",
      headers: {"Content-Type": "application/json", "Authorization": `Bearer ${credential.value}`},
      body: JSON.stringify({approval_statement: revision.approval_statement}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Approval failed.");
    credential.value = "";
    fields.hidden = true;
    revision.status = data.status;
    document.getElementById("status").textContent = data.status;
    message.className = "alert approval-success";
    const heading = document.createElement("h2");
    heading.textContent = "Revision approved";
    const details = document.createElement("p");
    details.textContent = `Approved by ${data.approved_by} at ${data.approved_at}.`;
    const next = document.createElement("p");
    next.textContent = "This revision is ready to publish.";
    message.replaceChildren(heading, details, next);
  } catch (error) {
    button.disabled = false;
    showMessage(error.message || "Approval failed.", true);
  }
});

loadRevision();
