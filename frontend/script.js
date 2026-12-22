const STATUS_LABELS = {
  PENDING: "Pending", ANALYZING: "Analyzing", MATCHED: "Matched", NOT_MATCHED: "Not matched",
  READY_TO_APPLY: "Ready to prepare", FILLING_FORM: "Preparing form",
  WAITING_FOR_APPROVAL: "Review & approve", SUBMITTED: "Submitted", FAILED: "Failed",
  NEEDS_MANUAL_ACTION: "Needs your attention", REJECTED: "Rejected"
};
const VIEW_TITLES = {
  assistant: "My AI Assistant", profile: "My Profile", resume: "My Resume",
  bulk: "Bulk Applications", history: "Application History", settings: "Settings"
};
const PROFILE_TEXT_LIST_FIELDS = ["skills", "programming_languages", "frameworks", "databases", "certifications"];
const PROFILE_JSON_LIST_FIELDS = ["education_entries", "work_experience", "internships", "projects"];
const PROFILE_SCALAR_FIELDS = ["full_name", "email", "phone", "location", "education", "college", "employment_status", "notice_period", "expected_salary"];
const PROFILE_NUMBER_FIELDS = ["graduation_year", "experience_years"];
const PROFILE_FIELDS = [...PROFILE_SCALAR_FIELDS, ...PROFILE_NUMBER_FIELDS, ...PROFILE_TEXT_LIST_FIELDS, ...PROFILE_JSON_LIST_FIELDS];
let applications = [];
let profile = null;
let refreshTimer;
let stagedResumeId = null;
let profileLoaded = false;
let profileLoadPromise = null;
let profileSnapshot = null;
const dirtyProfileFields = new Set();

const $ = (selector, root = document) => root.querySelector(selector);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, char => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[char]));
const showFeedback = (element, message, error = false) => {
  element.textContent = message;
  element.classList.toggle("error", error);
};
const toast = (message, error = false) => {
  const element = $("#toast");
  element.textContent = message;
  element.classList.toggle("error", error);
  element.classList.add("show");
  window.setTimeout(() => element.classList.remove("show"), 2800);
};
async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, options);
  } catch (error) {
    if (error instanceof TypeError) {
      throw new Error("The local backend is unavailable. Start or reconnect the application, then retry.");
    }
    throw error;
  }
  const data = response.status === 204 ? null : await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data?.detail)
      ? data.detail.map(item => `${(item.loc || []).slice(1).join(".") || "request"}: ${item.msg}`).join("; ")
      : data?.detail;
    throw new Error(detail || `Request failed (${response.status})`);
  }
  return data;
}
function setView(view) {
  document.querySelectorAll(".view").forEach(item => item.classList.toggle("active", item.id === `view-${view}`));
  document.querySelectorAll(".nav-link").forEach(item => item.classList.toggle("active", item.dataset.view === view));
  $("#page-title").textContent = VIEW_TITLES[view];
  $(".sidebar").classList.remove("open");
  if (view === "history") loadApplications();
  if ((view === "profile" || view === "resume") && !profileLoaded) loadProfile();
  if (view === "bulk") renderQueueSummary();
}
function statusPill(status) {
  const key = String(status || "PENDING").toLowerCase();
  return `<span class="status status-${escapeHtml(key)}">${escapeHtml(STATUS_LABELS[status] || status)}</span>`;
}
function renderApplication(item, rank, rankedCount) {
  const score = item.match_score == null ? "Not scored" : `${item.match_score}% match`;
  const rankText = rank ? `Rank #${rank} of ${rankedCount}` : "";
  const actionButtons = [];
  if (["READY_TO_APPLY", "MATCHED"].includes(item.status)) {
    actionButtons.push(`<button class="button button-primary button-small" data-action="prepare" data-id="${item.id}">Prepare form for review</button>`);
  } else if (item.status === "WAITING_FOR_APPROVAL") {
    actionButtons.push(`<button class="button button-secondary button-small" data-action="prepare" data-id="${item.id}">Re-prepare form</button>`);
  } else if (item.status === "NEEDS_MANUAL_ACTION" || item.status === "FAILED") {
    actionButtons.push(`<button class="button button-secondary button-small" data-action="retry" data-id="${item.id}">Retry analysis</button>`);
  }
  if (
    item.job_description
    && ["MATCHED", "NOT_MATCHED", "READY_TO_APPLY", "FAILED", "NEEDS_MANUAL_ACTION"].includes(item.status)
  ) {
    actionButtons.push(`<button class="button button-secondary button-small" data-action="reprocess" data-id="${item.id}">Reprocess match</button>`);
  }
  const details = `
    <div class="details-content" hidden>
      <p><strong>Match:</strong> <span class="match-score">${escapeHtml(score)}</span></p>
      <p><strong>Compatibility:</strong> ${escapeHtml(item.match_category || "Unscored")}</p>
      ${item.match_explanation ? `<p><strong>Why this score:</strong> ${escapeHtml(item.match_explanation)}</p>` : ""}
      <p><strong>Location:</strong> ${escapeHtml(item.job_location || "Not identified")}</p>
      <p><strong>Experience:</strong> ${escapeHtml(item.experience_compatibility || "Not assessed")}</p>
      <p><strong>Education:</strong> ${escapeHtml(item.education_compatibility || "Not assessed")}</p>
      ${item.matching_skills?.length ? `<p><strong>Matching skills</strong><br>${item.matching_skills.map(skill => `<span class="skill-chip">${escapeHtml(skill)}</span>`).join("")}</p>` : ""}
      ${item.partial_skill_matches?.length ? `<p><strong>Partial mandatory skill matches</strong><br>${item.partial_skill_matches.map(match => `<span class="skill-chip">${escapeHtml(match.required_skill)} via ${escapeHtml(match.candidate_skill)}</span>`).join("")}</p>` : ""}
      ${item.missing_skills?.length ? `<p><strong>Mandatory skills not listed in your profile</strong><br>${item.missing_skills.map(skill => `<span class="skill-chip missing">${escapeHtml(skill)}</span>`).join("")}</p>` : ""}
      ${item.matched_preferred_skills?.length ? `<p><strong>Matched preferred skills</strong><br>${item.matched_preferred_skills.map(skill => `<span class="skill-chip">${escapeHtml(skill)}</span>`).join("")}</p>` : ""}
      ${item.partial_preferred_matches?.length ? `<p><strong>Partial preferred skill matches</strong><br>${item.partial_preferred_matches.map(match => `<span class="skill-chip">${escapeHtml(match.required_skill)} via ${escapeHtml(match.candidate_skill)}</span>`).join("")}</p>` : ""}
      ${item.missing_preferred_skills?.length ? `<p><strong>Preferred skills not listed in your profile</strong><br>${item.missing_preferred_skills.map(skill => `<span class="skill-chip missing">${escapeHtml(skill)}</span>`).join("")}</p>` : ""}
      ${item.job_description ? `<p><strong>Job description</strong><br>${escapeHtml(item.job_description.slice(0, 3000))}</p>` : ""}
      ${item.application_questions?.length ? `<p><strong>Detected questions</strong><br>${item.application_questions.map(q => `• ${escapeHtml(q)}`).join("<br>")}</p>` : ""}
      ${item.error_details ? `<p class="error-text"><strong>Details:</strong> ${escapeHtml(item.error_details)}</p>` : ""}
      ${item.status === "WAITING_FOR_APPROVAL" ? renderApproval(item) : ""}
    </div>`;
  return `<article class="application-card">
    <div class="application-top"><div><div class="application-company">${escapeHtml(item.company || "Company not identified")}</div>
    <h3>${escapeHtml(item.job_title || "Job listing")}</h3><a class="application-url" href="${escapeHtml(item.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.url)}</a></div>
    ${statusPill(item.status)}</div>
    ${item.status === "NOT_MATCHED" && item.match_explanation ? `<p class="match-reason"><strong>Why not matched:</strong> ${escapeHtml(item.match_explanation)}</p>` : ""}
    <div class="application-meta"><span class="match-score">${escapeHtml(score)}</span>${rankText ? `<span>${escapeHtml(rankText)}</span>` : ""}<span>${item.processed_at ? "Processed" : "Added"} ${new Date(item.processed_at || item.created_at).toLocaleString()}</span>${item.resume_used ? `<span>Resume: ${escapeHtml(item.resume_used)}</span>` : ""}</div>
    <div class="application-actions">${actionButtons.join("")}${item.screenshot_path ? `<a class="button button-secondary button-small" href="/api/screenshots/${item.id}" target="_blank">View screenshot</a>` : ""}</div>
    <button class="details-toggle" data-action="details">Show details ＋</button>${details}
  </article>`;
}
function renderApproval(item) {
  const answers = item.answers || [];
  const enteredData = item.entered_data || {};
  const unsupported = enteredData.unsupported_fields || [];
  const filled = Object.keys(enteredData).filter(key => key !== "unsupported_fields");
  return `<div class="approval-box"><p><strong>Review before taking action</strong> · Form fields filled: ${filled.map(escapeHtml).join(", ") || "none"}</p>
    ${unsupported.length ? `<p><strong>Fields requiring manual review</strong><br>${unsupported.map(field => `• ${escapeHtml(field.label)}${field.required ? " (required)" : ""}: ${escapeHtml(field.reason)}`).join("<br>")}</p>` : ""}
    ${answers.map((answer, index) => `<label class="approval-answer"><small>${escapeHtml(answer.question)}${answer.needs_user_input ? " · your input needed" : ""}</small>
      <textarea data-answer-index="${index}" placeholder="${escapeHtml((answer.missing_information || ["No verified answer available"])[0])}">${escapeHtml(answer.answer || "")}</textarea></label>`).join("")}
    ${item.screenshot_path ? `<img class="screenshot" src="/api/screenshots/${item.id}" alt="Screenshot of prepared application">` : ""}
    <div class="application-actions">
      ${item.approved ? `<button class="button button-primary button-small" data-action="submit" data-id="${item.id}">Submit application</button><span class="muted">Approved. Final submission is a separate action.</span>` : `<button class="button button-primary button-small" data-action="approve" data-id="${item.id}">Approve details</button><button class="button button-danger button-small" data-action="reject" data-id="${item.id}">Reject</button>`}
    </div></div>`;
}
function drawApplications() {
  const ranked = applications
    .filter(item => item.match_score != null)
    .slice()
    .sort((left, right) => right.match_score - left.match_score);
  const rankById = new Map(ranked.map((item, index) => [item.id, index + 1]));
  const renderRanked = item => renderApplication(item, rankById.get(item.id), ranked.length);
  const active = applications.filter(item => !["SUBMITTED", "REJECTED"].includes(item.status)).slice(0, 5);
  $("#active-list").innerHTML = active.length ? active.map(renderRanked).join("") : `<div class="empty-state"><strong>Your queue is clear</strong>Add one or more job URLs above to get started.</div>`;
  const filter = $("#status-filter").value;
  const filtered = filter === "ALL" ? applications : applications.filter(item => item.status === filter);
  $("#history-list").innerHTML = filtered.length ? filtered.map(renderRanked).join("") : `<div class="empty-state"><strong>No applications here yet</strong>Applications will appear as soon as they are queued.</div>`;
  renderQueueSummary();
}
async function loadApplications() {
  try {
    applications = await api("/api/applications");
    drawApplications();
  } catch (error) { toast(error.message, true); }
}
function readProfileControl(form, key) {
  const control = form.elements.namedItem(key);
  if (PROFILE_TEXT_LIST_FIELDS.includes(key)) return toList(control.value);
  if (PROFILE_JSON_LIST_FIELDS.includes(key)) {
    let value;
    try { value = JSON.parse(control.value || "[]"); }
    catch (error) { throw new Error(`${key}: ${error.message}`); }
    if (!Array.isArray(value)) throw new Error(`${key} must be a JSON array.`);
    const invalidIndex = value.findIndex(item => !item || typeof item !== "object" || Array.isArray(item));
    if (invalidIndex !== -1) throw new Error(`${key} item ${invalidIndex + 1} must be a JSON object.`);
    return value;
  }
  if (PROFILE_NUMBER_FIELDS.includes(key)) {
    if (!control.value.trim()) return null;
    const value = Number(control.value);
    if (!Number.isFinite(value)) throw new Error(`${key} must be a valid number.`);
    return value;
  }
  return control.value.trim() || null;
}
function normalizeProfileValue(key, value) {
  if (PROFILE_TEXT_LIST_FIELDS.includes(key) || PROFILE_JSON_LIST_FIELDS.includes(key)) {
    return Array.isArray(value) ? value : [];
  }
  if (PROFILE_NUMBER_FIELDS.includes(key)) {
    return value == null || value === "" ? null : Number(value);
  }
  return typeof value === "string" ? value.trim() || null : value ?? null;
}
function sameProfileValue(key, left, right) {
  return JSON.stringify(normalizeProfileValue(key, left)) === JSON.stringify(normalizeProfileValue(key, right));
}
function refreshDirtyProfileField(key) {
  if (!profileSnapshot || !PROFILE_FIELDS.includes(key)) return;
  try {
    if (sameProfileValue(key, readProfileControl($("#profile-form"), key), profileSnapshot[key])) {
      dirtyProfileFields.delete(key);
    } else {
      dirtyProfileFields.add(key);
    }
  } catch {
    dirtyProfileFields.add(key);
  }
}
function setProfileFormEnabled(enabled) {
  $("#profile-form").querySelectorAll("input, textarea, button").forEach(control => { control.disabled = !enabled; });
}
function syncProfileFromServer(value, {preserveDirty = false} = {}) {
  const pendingEdits = new Set(dirtyProfileFields);
  profile = value;
  profileSnapshot = value;
  const form = $("#profile-form");
  for (const key of PROFILE_FIELDS) {
    if (preserveDirty && pendingEdits.has(key)) continue;
    const control = form.elements.namedItem(key);
    const fieldValue = value[key];
    if (PROFILE_TEXT_LIST_FIELDS.includes(key)) control.value = (fieldValue || []).join(", ");
    else if (PROFILE_JSON_LIST_FIELDS.includes(key)) control.value = JSON.stringify(fieldValue || [], null, 2);
    else if (fieldValue == null) control.value = "";
    else control.value = fieldValue;
  }
  dirtyProfileFields.clear();
  if (preserveDirty) pendingEdits.forEach(refreshDirtyProfileField);
  profileLoaded = true;
  setProfileFormEnabled(true);
  $("#sidebar-name").firstChild.textContent = profile.full_name || "Your profile";
  $("#sidebar-email").textContent = profile.email || "Email not added";
  $("#resume-title").textContent = profile.resume_filename || "No resume uploaded";
  $("#resume-description").textContent = profile.resume_filename ? "Resume stored locally. Replace it any time; profile changes are saved after your review." : "Upload a PDF or DOCX, review extracted fields, then save.";
  $("#resume-status").textContent = profile.resume_text_available ? "Text extracted from uploaded resume" : "";
  $("#resume-text-preview").textContent = profile.resume_text || "No resume text extracted yet.";
}
async function loadProfile({discardChanges = false} = {}) {
  if (profileLoadPromise) return profileLoadPromise;
  if (dirtyProfileFields.size && !discardChanges) {
    showFeedback($("#profile-feedback"), "Unsaved profile edits were kept. Save them or explicitly discard them before reloading.", true);
    return false;
  }
  setProfileFormEnabled(false);
  profileLoadPromise = (async () => {
    try {
      syncProfileFromServer(await api("/api/profile"));
      showFeedback($("#profile-feedback"), "");
      return true;
    } catch (error) {
      showFeedback($("#profile-feedback"), `Could not load saved profile: ${error.message}`, true);
      toast(error.message, true);
      if (!profileLoaded) {
        $("#sidebar-name").firstChild.textContent = "Profile unavailable";
        $("#sidebar-email").textContent = "Reconnect to the local backend";
      }
      setProfileFormEnabled(profileLoaded);
      return false;
    } finally {
      profileLoadPromise = null;
    }
  })();
  return profileLoadPromise;
}
function renderQueueSummary() {
  const counts = applications.reduce((acc, item) => { acc[item.status] = (acc[item.status] || 0) + 1; return acc; }, {});
  const activeCount = applications.filter(item => ["PENDING", "ANALYZING", "FILLING_FORM"].includes(item.status)).length;
  $("#queue-summary").textContent = `${applications.length} total · ${activeCount} processing · ${counts.WAITING_FOR_APPROVAL || 0} awaiting your review · ${counts.FAILED || 0} failed`;
}
async function submitUrls(textarea, feedback) {
  const urls = textarea.value.split(/\r?\n/).map(url => url.trim()).filter(Boolean);
  if (!urls.length) { showFeedback(feedback, "Paste at least one job URL.", true); return; }
  try {
    const result = await api("/api/jobs/bulk", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({urls})});
    const parts = [`Queued ${result.created.length} job${result.created.length === 1 ? "" : "s"}.`];
    if (result.duplicates.length) {
      parts.push(`${result.duplicates.length} duplicate${result.duplicates.length === 1 ? "" : "s"} skipped. Use Reprocess match on the existing job in Application History.`);
    }
    if (result.invalid.length) parts.push(`${result.invalid.length} invalid URL${result.invalid.length === 1 ? "" : "s"} skipped.`);
    showFeedback(feedback, parts.join(" "));
    if (result.invalid.length) showFeedback(feedback, `${parts.join(" ")} ${result.invalid.map(item => item.reason).join(" ")}`, true);
    textarea.value = "";
    await loadApplications();
  } catch (error) { showFeedback(feedback, error.message, true); }
}
async function handleAction(event) {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  if (button.dataset.action === "details") {
    const details = button.nextElementSibling;
    details.hidden = !details.hidden;
    button.textContent = details.hidden ? "Show details ＋" : "Hide details −";
    return;
  }
  const {action, id} = button.dataset;
  button.disabled = true;
  try {
    if (action === "prepare") await api(`/api/applications/${id}/prepare`, {method:"POST"});
    if (action === "retry") await api(`/api/applications/${id}/retry`, {method:"POST"});
    if (action === "reprocess") {
      await api(`/api/applications/${id}/reprocess`, {method:"POST"});
      toast("Saved job details were matched against your current profile.");
    }
    if (action === "approve" || action === "reject") {
      const card = button.closest(".application-card");
      const answers = [...card.querySelectorAll("[data-answer-index]")].map((area, index) => ({
        ...applications.find(item => item.id === id).answers[index],
        answer: area.value || null,
        needs_user_input: !area.value.trim()
      }));
      await api(`/api/applications/${id}/approval`, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({decision:action, answers})});
      if (action === "approve") toast("Reviewed and approved. Submit is still a separate action.");
    }
    if (action === "submit") {
      if (!window.confirm("Submit this application now? This action sends the form to the employer.")) return;
      await api(`/api/applications/${id}/submit`, {method:"POST"});
      toast("Application submitted.");
    }
    await loadApplications();
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
}
function toList(value) { return value.split(",").map(item => item.trim()).filter(Boolean); }

document.querySelectorAll(".nav-link").forEach(link => link.addEventListener("click", () => setView(link.dataset.view)));
document.querySelectorAll("[data-navigate]").forEach(link => link.addEventListener("click", () => setView(link.dataset.navigate)));
$("#mobile-menu").addEventListener("click", () => $(".sidebar").classList.toggle("open"));
$("#refresh-button").addEventListener("click", async () => {
  loadApplications();
  if (dirtyProfileFields.size && !window.confirm("Discard your unsaved profile edits and reload saved data?")) return;
  await loadProfile({discardChanges:true});
});
$("#process-button").addEventListener("click", () => submitUrls($("#job-urls"), $("#bulk-feedback")));
$("#bulk-process-button").addEventListener("click", () => submitUrls($("#bulk-urls"), $("#bulk-page-feedback")));
$("#status-filter").addEventListener("change", drawApplications);
$("#active-list").addEventListener("click", handleAction);
$("#history-list").addEventListener("click", handleAction);
$("#profile-form").addEventListener("input", event => refreshDirtyProfileField(event.target.name));
$("#profile-form").addEventListener("change", event => refreshDirtyProfileField(event.target.name));
$("#profile-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!profileLoaded || !profileSnapshot) {
    showFeedback($("#profile-feedback"), "Saved profile data has not loaded. Retry loading before saving.", true);
    return;
  }
  const form = event.currentTarget;
  const payload = {};
  const clearFields = [];
  try {
    for (const key of PROFILE_FIELDS) {
      const current = readProfileControl(form, key);
      const saved = profileSnapshot[key];
      if (sameProfileValue(key, current, saved)) continue;
      if (current == null || current === "" || (Array.isArray(current) && current.length === 0)) {
        if (!(saved == null || saved === "" || (Array.isArray(saved) && saved.length === 0))) clearFields.push(key);
      } else {
        payload[key] = current;
      }
    }
  } catch (error) {
    showFeedback($("#profile-feedback"), `Validation error: ${error.message}`, true);
    return;
  }
  if (!Object.keys(payload).length && !clearFields.length) {
    showFeedback($("#profile-feedback"), "No profile changes to save.");
    return;
  }
  payload.clear_fields = clearFields;
  const saveButton = form.querySelector('button[type="submit"]');
  saveButton.disabled = true;
  try {
    syncProfileFromServer(await api("/api/profile", {
      method:"PUT",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload)
    }));
    showFeedback($("#profile-feedback"), "Profile saved on this device.");
    await loadApplications();
  } catch (error) {
    showFeedback($("#profile-feedback"), `Profile was not saved: ${error.message}`, true);
  } finally {
    saveButton.disabled = false;
  }
});
$("#resume-upload").addEventListener("change", async event => {
  const file = event.target.files[0];
  if (!file) return;
  const form = new FormData(); form.append("file", file);
  form.append("use_ai", $("#resume-use-ai").checked ? "true" : "false");
  try {
    if (stagedResumeId) {
      await api(`/api/profile/resume/stage/${stagedResumeId}`, {method:"DELETE"});
      stagedResumeId = null;
    }
    $("#resume-review").hidden = true;
    $("#resume-title").textContent = profile?.resume_filename || "No resume uploaded";
    const result = await api("/api/profile/resume/parse", {method:"POST", body:form});
    stagedResumeId = result.staged_id;
    $("#resume-title").textContent = result.filename;
    $("#resume-review-fields").value = JSON.stringify(result.fields, null, 2);
    $("#resume-review-missing").textContent = result.missing_fields.length
      ? `Could not identify: ${result.missing_fields.join(", ")}. Leave unknown fields blank or enter verified details.`
      : "Fields identified; verify every value before saving.";
    $("#resume-text-preview").textContent = result.text_preview || "No selectable resume text was found.";
    $("#resume-status").textContent = `${result.file_type.toUpperCase()} parsed${result.ai_used ? " with Groq" : " locally"}; not saved yet.`;
    $("#resume-review").hidden = false;
    showFeedback($("#resume-review-feedback"), "");
  } catch (error) { toast(error.message, true); }
  event.target.value = "";
});
$("#resume-save-reviewed").addEventListener("click", async () => {
  if (!stagedResumeId) { showFeedback($("#resume-review-feedback"), "Upload a resume to begin review.", true); return; }
  let fields;
  try {
    fields = JSON.parse($("#resume-review-fields").value);
    if (!fields || Array.isArray(fields) || typeof fields !== "object") throw new Error();
  } catch {
    showFeedback($("#resume-review-feedback"), "Extracted fields must be a valid JSON object.", true);
    return;
  }
  const stagedId = stagedResumeId;
  try {
    const savedProfile = await api("/api/profile/resume/save", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({staged_id:stagedId, profile:fields})
    });
    stagedResumeId = null;
    $("#resume-review").hidden = true;
    syncProfileFromServer(savedProfile, {preserveDirty:true});
    await loadApplications();
    toast("Reviewed resume and profile details saved locally.");
  } catch (error) { showFeedback($("#resume-review-feedback"), error.message, true); }
});
$("#resume-discard").addEventListener("click", async () => {
  if (stagedResumeId) {
    try { await api(`/api/profile/resume/stage/${stagedResumeId}`, {method:"DELETE"}); }
    catch (error) { toast(error.message, true); return; }
  }
  stagedResumeId = null;
  $("#resume-review").hidden = true;
  $("#resume-title").textContent = profile?.resume_filename || "No resume uploaded";
  $("#resume-status").textContent = "Review discarded; active profile was not changed.";
});
$("#open-browser").addEventListener("click", async () => {
  try { const result = await api("/api/browser/launch"); toast(result.message); }
  catch (error) { toast(error.message, true); }
});
$("#answer-form").addEventListener("submit", async event => {
  event.preventDefault();
  const question = $("#answer-question").value.trim();
  if (!question) return;
  const resultElement = $("#answer-result");
  resultElement.classList.remove("needs-input");
  resultElement.textContent = "Thinking…";
  try {
    const result = await api("/api/answers/generate", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({question})});
    if (result.needs_user_input) {
      resultElement.classList.add("needs-input");
      resultElement.textContent = `I need more information before I can answer truthfully: ${(result.missing_information || []).join(", ")}.`;
    } else {
      resultElement.textContent = `${result.answer}\n\nBased on: ${(result.grounded_in || []).join(", ") || "your saved profile"}`;
      const save = document.createElement("button");
      save.type = "button";
      save.className = "button button-secondary button-small";
      save.textContent = "Save reusable answer";
      save.addEventListener("click", async () => {
        try {
          await api("/api/answers/reusable", {method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({question, answer:result.answer})});
          toast("Reusable answer saved.");
        } catch (error) { toast(error.message, true); }
      });
      resultElement.append(document.createElement("br"), save);
    }
  } catch (error) { resultElement.classList.add("needs-input"); resultElement.textContent = error.message; }
});
(async function initialize() {
  try {
    const health = await api("/api/health");
    const demo = health.mode.startsWith("demo");
    $("#mode-pill").textContent = demo ? "Demo mode" : "AI enabled";
    $("#settings-mode-pill").textContent = demo ? "Demo mode" : "AI enabled";
    $("#settings-mode").textContent = demo ? "AI key not configured; using local extraction and conservative matching." : `Using ${health.model} for analysis and grounded answer drafting.`;
  } catch (error) { $("#mode-pill").textContent = "Offline"; }
  await Promise.all([loadProfile(), loadApplications()]);
  refreshTimer = window.setInterval(loadApplications, 5000);
})();
