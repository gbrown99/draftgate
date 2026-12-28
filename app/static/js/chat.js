(() => {
  // Empty the prompt box after an answer arrives, ready for the next one.
  document.addEventListener("htmx:afterRequest", (event) => {
    const form = event.detail.elt;
    if (!form.hasAttribute("data-chat-form")) {
      return;
    }
    if (event.detail.xhr.getResponseHeader("X-DraftGate-Generation") !== "success") {
      return;
    }
    const prompt = form.querySelector("#prompt");
    prompt.value = "";
    prompt.focus();
  });
})();
