// Dashboard POST forms are sent once: while the page is submitting, repeated
// clicks are ignored (a slow save used to create the same post several times).
// Buttons are not disabled, because a disabled submitter would drop its value.
(() => {
  const BUSY_TEXT = "Зачекайте…";
  const buttonsOf = (form) => form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]');

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== "post") return;
    if (form.dataset.submitting) {
      event.preventDefault();
      return;
    }
    if (event.defaultPrevented) return; // cancelled, e.g. by a confirm() dialog
    form.dataset.submitting = "1";
    form.setAttribute("aria-busy", "true");
    buttonsOf(form).forEach((button) => button.setAttribute("aria-disabled", "true"));
    const submitter = event.submitter;
    if (submitter && submitter.tagName === "BUTTON") {
      submitter.dataset.label = submitter.textContent;
      submitter.textContent = BUSY_TEXT;
    }
  });

  // Back/forward cache restores the page as it was: make the forms usable again
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    document.querySelectorAll("form[data-submitting]").forEach((form) => {
      delete form.dataset.submitting;
      form.removeAttribute("aria-busy");
      buttonsOf(form).forEach((button) => {
        button.removeAttribute("aria-disabled");
        if (button.dataset.label) button.textContent = button.dataset.label;
      });
    });
  });
})();
