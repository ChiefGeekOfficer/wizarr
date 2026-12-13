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
