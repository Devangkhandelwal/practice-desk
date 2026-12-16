"use strict";

const errorBox = document.getElementById("auth-error");

function showError(message) {
  errorBox.textContent = message || "";
}

async function post(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Request failed");
  }
  return data;
}

document.getElementById("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("");
  const form = new FormData(event.target);
  try {
    await post("/api/auth/login", { email: form.get("email"), password: form.get("password") });
    window.location.href = "/app";
  } catch (error) {
    showError(error.message);
  }
});

document.getElementById("signup-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("");
  const form = new FormData(event.target);
  try {
    await post("/api/auth/signup", {
      firm_name: form.get("firm_name"), email: form.get("email"), password: form.get("password"),
    });
    window.location.href = "/app";
  } catch (error) {
    showError(error.message);
  }
});

document.getElementById("show-signup").addEventListener("click", (event) => {
  event.preventDefault();
  document.getElementById("login-panel").hidden = true;
  document.getElementById("signup-panel").hidden = false;
});
document.getElementById("show-login").addEventListener("click", (event) => {
  event.preventDefault();
  document.getElementById("signup-panel").hidden = true;
  document.getElementById("login-panel").hidden = false;
});
