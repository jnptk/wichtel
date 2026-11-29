// Small progressive enhancements. Every page also works without JavaScript.

// ---------- multi-step create form ----------
for (const form of document.querySelectorAll("form[data-steps]")) {
  const steps = [...form.querySelectorAll(".step")];
  let current = 0;

  const showStep = (i) => {
    steps.forEach((step, idx) => (step.hidden = idx !== i));
    current = i;
    steps[i].querySelector("input:not([type=radio])")?.focus();
  };

  form.addEventListener("click", (e) => {
    if (e.target.matches("[data-next]")) {
      // validate only the visible step's inputs before moving on
      const inputs = [...steps[current].querySelectorAll("input")];
      if (inputs.every((input) => input.reportValidity())) {
        showStep(current + 1);
      }
    } else if (e.target.matches("[data-prev]")) {
      showStep(current - 1);
    }
  });

  // the draw can't happen after the gift exchange
  const giftDate = form.querySelector("[name=gift_date]");
  const drawDate = form.querySelector("[name=draw_date]");
  const syncDrawMax = () => {
    drawDate.max = giftDate.value;
    if (giftDate.value && !drawDate.value) drawDate.value = giftDate.value;
  };
  giftDate.addEventListener("change", syncDrawMax);
  syncDrawMax();

  showStep(Number(form.dataset.startStep) || 0);
}

// ---------- copy buttons ----------
document.addEventListener("click", async (e) => {
  const button = e.target.closest("[data-copy]");
  if (!button) return;
  const input = document.getElementById(button.dataset.copy);
  input.select();
  try {
    await navigator.clipboard.writeText(input.value);
  } catch {
    document.execCommand("copy");
  }
  const label = button.textContent;
  button.textContent = "Copied!";
  setTimeout(() => (button.textContent = label), 1500);
});

document.addEventListener("focusin", (e) => {
  if (e.target.matches("[data-select-all]")) e.target.select();
});

// ---------- confirm destructive actions ----------
document.addEventListener("submit", (e) => {
  const message = e.target.dataset.confirm;
  if (message && !confirm(message)) e.preventDefault();
});
