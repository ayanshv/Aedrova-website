// Sign-in and sign-up screens: plan memory, password reveal, strength hint and validation.
(() => {
  const PLANS = new Set(["free", "pro_monthly", "pro_annual", "power_monthly", "power_annual"]);
  const NAMES = { free: "Free", pro: "Pro", power: "Teams" };

  const withPlan = (base, plan) => (plan && plan !== "free" ? `${base}?plan=${encodeURIComponent(plan)}` : base);

  function applyPlan(plan) {
    if (!PLANS.has(plan)) return;
    document.querySelectorAll("[data-plan-field]").forEach((field) => { field.value = plan; });
    document.querySelectorAll("[data-plan-link]").forEach((link) => {
      link.href = withPlan(link.dataset.planLink, plan);
    });
    const tier = plan === "free" ? "free" : plan.split("_")[0];
    const summary = document.querySelector("[data-plan-summary]");
    if (summary) summary.textContent = NAMES[tier];
    const url = new URL(window.location.href);
    if (plan === "free") url.searchParams.delete("plan");
    else url.searchParams.set("plan", plan);
    window.history.replaceState(null, "", url);
  }

  // The plan picker on sign-up: tier and billing cycle together make the plan key.
  const picker = document.querySelector("[data-plan-picker]");
  if (picker) {
    const sync = () => {
      const tier = picker.querySelector("input[name=tier]:checked")?.value || "free";
      const cycle = picker.querySelector("input[name=cycle]:checked")?.value || "monthly";
      picker.dataset.tier = tier;
      picker.querySelectorAll(".plan-price[data-monthly]").forEach((price) => {
        price.querySelector("b").textContent = price.dataset[cycle];
        price.querySelector("small").textContent = price.dataset[`${cycle}Unit`];
        price.querySelector("[data-annual-total]").hidden = cycle !== "annual";
      });
      picker.querySelectorAll("[data-tier-list]").forEach((list) => {
        list.hidden = list.dataset.tierList !== tier;
      });
      picker.querySelectorAll("input[name=cycle]").forEach((input) => { input.disabled = tier === "free"; });
      applyPlan(tier === "free" ? "free" : `${tier}_${cycle}`);
    };
    picker.addEventListener("change", sync);
    sync();
  }

  // Show or hide the password without losing the caret.
  document.querySelectorAll("[data-reveal]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = document.getElementById(button.getAttribute("aria-controls"));
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      button.setAttribute("aria-pressed", String(!showing));
      button.setAttribute("aria-label", showing ? "Show password" : "Hide password");
    });
  });

  // A gentle strength hint; the server still decides what it accepts.
  const meter = document.querySelector("[data-strength]");
  if (meter) {
    const input = meter.closest(".auth-field").querySelector("input");
    const hint = document.querySelector("[data-strength-text]");
    const resting = hint.textContent;
    input.setAttribute("aria-describedby", hint.id);
    input.addEventListener("input", () => {
      const value = input.value;
      let score = 0;
      if (value.length >= 8) score = 1;
      if (score && value.length >= 12 && /[^a-z]/i.test(value)) score = 2;
      if (score && value.length >= 16 && /\s|[^\w]/.test(value)) score = 3;
      if (score && value.length >= 20) score = 3;
      meter.dataset.strength = String(score);
      hint.textContent = !value
        ? resting
        : ["Keep going: 8 characters at least.", "Good enough to start.", "Strong.", "Very strong."][score];
    });
  }

  // Forgot password: the same form, asking only for the email.
  const column = document.querySelector("[data-auth-mode]");
  const setMode = (mode) => {
    if (!column) return;
    column.dataset.authMode = mode;
    column.querySelectorAll("[data-mode-text]").forEach((node) => {
      node.textContent = node.dataset[mode] || node.textContent;
    });
    column.querySelectorAll("[data-signin-only]").forEach((node) => { node.hidden = mode !== "signin"; });
    const back = column.querySelector("[data-recover-end]");
    if (back) back.hidden = mode !== "recover";
    const form = column.querySelector("[data-auth-form]");
    form.querySelectorAll("[data-signin-only] input").forEach((input) => { input.disabled = mode !== "signin"; });
    form.action = mode === "recover" ? "/auth/email/recover" : "/auth/email/sign-in";
    form.querySelector("[data-auth-message]").hidden = true;
    column.querySelector("#email").focus();
  };
  document.querySelector("[data-recover-start]")?.addEventListener("click", () => setMode("recover"));
  document.querySelector("[data-recover-end]")?.addEventListener("click", () => setMode("signin"));

  // Say what is missing next to the form, in words, instead of a browser bubble.
  document.querySelectorAll("[data-auth-form]").forEach((form) => {
    const message = form.querySelector("[data-auth-message]");
    const say = (text, tone = "error") => {
      message.textContent = text;
      message.dataset.tone = tone;
      message.hidden = false;
    };
    form.addEventListener("input", (event) => event.target.removeAttribute("aria-invalid"));
    form.addEventListener("submit", (event) => {
      const recovering = column?.dataset.authMode === "recover";
      const problems = [];
      form.querySelectorAll("input[required]").forEach((input) => {
        if (input.closest("[hidden]")) return;
        const empty = input.type === "checkbox" ? !input.checked : !input.value.trim();
        const short = !recovering && input.minLength > 0 && input.value.length < input.minLength;
        const email = input.type === "email" && input.value && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(input.value);
        if (empty || short || email) {
          problems.push(input);
          if (input.type !== "checkbox") input.setAttribute("aria-invalid", "true");
        }
      });
      if (problems.length) {
        event.preventDefault();
        const first = problems[0];
        if (first.type === "checkbox") say("Please agree to the terms to create your account.");
        else if (first.type === "email" && first.value) say("That email doesn’t look complete. Check it and try again.");
        else if (first.name === "password" && first.value) say("Use at least 8 characters for your password.");
        else say("Fill in the highlighted fields to continue.");
        first.focus();
        return;
      }
      if (form.dataset.emailReady !== "true") {
        event.preventDefault();
        say("Email sign-in opens soon. Continue with Google or Apple for now.", "info");
      }
    });
  });
})();
