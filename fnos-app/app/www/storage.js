"use strict";

const targets = document.querySelector("#storage-targets");
const storageStatus = document.querySelector("#storage-status");
const previewForm = document.querySelector("#storage-preview");
const previewResult = document.querySelector("#preview-result");
const blockedBy = {
  offline: "Offline",
  unmounted: "Unmounted",
  mount_identity_mismatch: "Unexpected mount identity",
  read_only: "Read-only",
  maintenance: "Under maintenance",
  unknown_status: "Status unknown",
  invalid_capacity: "Invalid capacity",
  insufficient_space: "Insufficient free space",
  source_policy: "Source is unavailable for active seeding",
  destination_policy: "Target is unavailable for active seeding"
};
const bytes = new Intl.NumberFormat();

function capacity(value) {
  return value === null ? "Unknown" : bytes.format(value) + " bytes";
}

function observed(value, yes, no) {
  return value === null ? "Unknown" : value ? yes : no;
}

function showTarget(target) {
  const card = document.createElement("article");
  const title = document.createElement("h3");
  const purpose = document.createElement("p");
  const details = document.createElement("dl");
  title.textContent = target.storage_id;
  purpose.textContent = target.purpose;
  const fields = [
    ["Availability", observed(target.online, "Online", "Offline")],
    ["Mount", observed(target.mounted, "Mounted", "Unmounted")],
    ["Access", observed(target.read_only, "Read-only", "Read-write")],
    ["Maintenance", observed(target.maintenance, "Active", "Inactive")],
    ["Total", capacity(target.total_bytes)],
    ["Free", capacity(target.free_bytes)]
  ];
  for (const [label, value] of fields) {
    const term = document.createElement("dt");
    const description = document.createElement("dd");
    term.textContent = label;
    description.textContent = value;
    details.append(term, description);
  }
  card.append(title, purpose, details);
  if (target.blockers.length) {
    const blockers = document.createElement("p");
    blockers.textContent = target.blockers.map(code => blockedBy[code] || code).join(", ");
    card.append(blockers);
  }
  targets.append(card);
}

async function request(path, options) {
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok || result.mode !== "SIMULATION") {
    throw new Error(result.error || "Unexpected response");
  }
  return result;
}

request("api/storage/status")
  .then(result => {
    result.targets.forEach(showTarget);
    storageStatus.hidden = true;
  })
  .catch(() => {
    storageStatus.textContent = "Unable to load simulated storage targets.";
  });

previewForm.addEventListener("submit", async event => {
  event.preventDefault();
  const values = new FormData(previewForm);
  const requiredBytes = Number(values.get("required_bytes"));
  if (!Number.isSafeInteger(requiredBytes) || requiredBytes <= 0) {
    previewResult.textContent = "Enter a positive whole number of bytes within the supported range.";
    return;
  }
  const button = previewForm.querySelector("button");
  button.disabled = true;
  previewResult.textContent = "Checking simulated feasibility…";
  try {
    const plan = await request("api/storage/preview", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        source: {storage_id: values.get("source"), relative_path: values.get("source_path")},
        destination: {storage_id: values.get("destination"), relative_path: values.get("destination_path")},
        required_bytes: requiredBytes,
        purpose: values.get("purpose")
      })
    });
    const source = plan.source.storage_id + " / " + plan.source.relative_path;
    const destination = plan.destination.storage_id + " / " + plan.destination.relative_path;
    const summary = source + " → " + destination + " · " + capacity(plan.required_bytes);
    previewResult.textContent = plan.allowed
      ? summary + " · Feasible in simulation."
      : summary + " · Blocked: " + plan.blockers.map(item =>
        item.role + " (" + item.storage_id + "): " + (blockedBy[item.code] || item.code)).join(" · ");
  } catch (error) {
    previewResult.textContent = "Preview unavailable. " + error.message;
  } finally {
    button.disabled = false;
  }
});
