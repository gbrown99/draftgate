(() => {
  document.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button) {
      return;
    }

    if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) {
      event.preventDefault();
      return;
    }

    if (button.dataset.copyTarget) {
      const target = document.getElementById(button.dataset.copyTarget);
      const status = document.querySelector("[data-copy-status]");
      try {
        await navigator.clipboard.writeText(target.textContent);
        status.textContent = "Copied.";
      } catch {
        // Browsers only allow this over HTTPS or on localhost.
        status.textContent = "Your browser didn't allow that. Select the text and copy it instead.";
      }
    }
  });
})();
