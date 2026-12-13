// The address remains selectable if clipboard access is unavailable.
for (const button of document.querySelectorAll("[data-copy-address]")) {
  const address = button.previousElementSibling;
  const feedback = button.nextElementSibling;
  let timer;
  button.hidden = false;
  button.addEventListener("click", async () => {
    clearTimeout(timer);
    try {
      await navigator.clipboard.writeText(address.textContent);
      feedback.textContent = button.dataset.success;
    } catch {
      const range = document.createRange();
      range.selectNodeContents(address);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      feedback.textContent = button.dataset.fallback;
    }
    timer = setTimeout(() => { feedback.textContent = ""; }, 4000);
  });
}

for (const trigger of document.querySelectorAll(".hub-password-action")) {
  const dialog = document.getElementById(trigger.getAttribute("aria-controls"));
  const form = dialog.querySelector("form");
  const password = form.elements.password;
  const confirm = form.elements.confirm_password;
  trigger.addEventListener("click", () => dialog.showModal());
  form.querySelector("[data-cancel]").addEventListener("click", () => dialog.close());
  form.addEventListener("input", () => {
    confirm.setCustomValidity(confirm.value && confirm.value !== password.value ? form.dataset.mismatch : "");
  });
  dialog.addEventListener("close", () => {
    form.reset();
    confirm.setCustomValidity("");
    for (const toggle of form.querySelectorAll('[data-password-toggle][aria-pressed="true"]')) {
      toggle.click();
    }
  });
}
