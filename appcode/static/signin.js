// Sign in again without leaving the page.
//
// pytincture answers an expired login with 401, and its generated stubs then
// send the page to /login, which closes every open terminal and desktop: those
// run over WebSockets that outlive the login. So fetch is wrapped here. On a
// 401 from our own server it asks for the password over the page, then sends
// the same request once more, which the server had refused without running.
//
// The dialog is a native modal: everything behind it is inert, so nothing
// typed into it can reach a terminal or a desktop, and nobody can use those
// until someone has signed in.
(() => {
  "use strict";
  if (window.IxSignIn) return;

  const realFetch = window.fetch.bind(window);
  let pending = null;   // the one open prompt, as a promise
  let lost = 0;         // requests whose caller gave up while it was open

  const application = () => window.location.pathname.split("/").filter(Boolean)[0];
  const loginPage = () => `/${application()}/login`;

  function ours(input) {
    if (typeof input !== "string" && !(input instanceof URL)) return false;
    const url = new URL(input, window.location.href);
    return url.origin === window.location.origin && !url.pathname.includes("/auth/");
  }

  function csrf() {
    const name = window.__pytinctureCsrfCookieName || "";
    for (const part of document.cookie.split(";")) {
      const [key, ...value] = part.trim().split("=");
      if (name && key === name) return value.join("=");
    }
    return "";
  }

  // The request again, with the new login's CSRF token.
  function renewed(init) {
    if (!init) return init;
    const given = init.headers instanceof Map ? [...init.headers] : init.headers;
    const headers = new Headers(given || {});
    if (headers.has("X-CSRF-Token")) headers.set("X-CSRF-Token", csrf());
    return { ...init, headers };
  }

  // null when signed in, else what to tell the person.
  async function authenticate(user, password) {
    const url = `/${application()}/auth/mcp`;
    let response;
    try {
      response = await realFetch(url, { credentials: "same-origin" });
      const { login_csrf_token } = await response.json();
      response = await realFetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: user, password, login_csrf_token }),
      });
    } catch (error) {
      return "The server does not answer. Try again in a moment.";
    }
    if (response.ok) return null;
    if (response.status === 401) return "That password is not right.";
    if (response.status === 429) return "Too many attempts. Wait a minute and try again.";
    return `Could not sign in (${response.status}).`;
  }

  function prompt(user) {
    return new Promise((resolve) => {
      const dialog = document.createElement("dialog");
      dialog.className = "ix-signin";
      dialog.setAttribute("aria-labelledby", "ix-signin-title");
      dialog.innerHTML = `
        <form>
          <h2 id="ix-signin-title">Sign in again</h2>
          <p>Your login has expired. Open connections are still running.</p>
          <label>Username<input name="username" autocomplete="username" readonly></label>
          <label>Password<input name="password" type="password" autocomplete="current-password" required></label>
          <p class="ix-signin-error" role="alert"></p>
          <div class="ix-signin-actions">
            <button type="button" data-signin="leave">Use another account</button>
            <button type="submit" class="ix-signin-primary">Sign in</button>
          </div>
        </form>`;
      const form = dialog.querySelector("form");
      const error = dialog.querySelector(".ix-signin-error");
      const submit = dialog.querySelector("[type=submit]");
      form.username.value = user;

      // Escape must not uncover the page. Chromium closes on a second Escape
      // whatever "cancel" says, so the key itself is stopped too.
      dialog.addEventListener("cancel", (event) => event.preventDefault());
      for (const type of ["keydown", "keyup", "keypress", "paste"]) {
        dialog.addEventListener(type, (event) => {
          event.stopPropagation();
          if (event.key === "Escape") event.preventDefault();
        });
      }
      dialog.addEventListener("close", () => { if (dialog.isConnected) dialog.showModal(); });

      dialog.querySelector("[data-signin=leave]").addEventListener("click", () => {
        if (window.confirm("This closes your open connections. Continue?")) {
          window.location.assign(loginPage());
        }
      });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        submit.disabled = true;
        error.textContent = "";
        const problem = await authenticate(user, form.password.value);
        submit.disabled = false;
        form.password.value = "";
        if (problem) {
          error.textContent = problem;
          form.password.focus();
          return;
        }
        const before = dialog.ixFocus;
        dialog.remove();
        if (before && before.isConnected) before.focus({ preventScroll: true });
        resolve();
      });

      dialog.ixFocus = document.activeElement;
      document.body.appendChild(dialog);
      dialog.showModal();
      form.password.focus();
    });
  }

  function signIn() {
    if (!pending) {
      lost = 0;
      pending = prompt(api.user).finally(() => {
        pending = null;
        if (api.ondone) api.ondone(lost);
      });
    }
    return pending;
  }

  const api = window.IxSignIn = {
    user: "",      // set once the app knows who is signed in
    leaving: false,  // signing out: an expired login is no reason to ask
    ondone: null,  // called with how many requests gave up waiting
  };

  window.fetch = async (input, init) => {
    const response = await realFetch(input, init);
    // Before the app knows who this is there is nothing open to lose, so the
    // ordinary trip to the login page is right.
    if (response.status !== 401 || !api.user || api.leaving || !ours(input)) return response;
    const signal = init && init.signal;
    const gaveUp = () => { lost += 1; };
    if (signal) signal.addEventListener("abort", gaveUp, { once: true });
    await signIn();
    if (signal) signal.removeEventListener("abort", gaveUp);
    return realFetch(input, renewed(init));
  };
})();
