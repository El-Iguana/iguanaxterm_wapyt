// The Admin's notice (#104), as a banner above the workspace.
//
// The server sends it over /ws/notice when the page opens and whenever it
// changes. A socket, so waiting for one never renews the login
// (services/notice.py). It is refused once the login has expired, and drops
// while the server restarts: keep trying, less and less often.
(() => {
  "use strict";
  if (window.IxNotice) return;

  const RETRY_MS = [1000, 2000, 5000, 15000, 60000];
  let tries = 0;
  let notice = null;
  let hidden = null;   // the id of the one this person closed

  function when(seconds) {
    const at = new Date(seconds * 1000);
    const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (at.toDateString() === new Date().toDateString()) return time;
    return `${time} on ${at.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" })}`;
  }

  function show() {
    const banner = document.getElementById("ix-notice");
    if (!banner) return;
    banner.hidden = !notice || notice.id === hidden;
    if (banner.hidden) return;
    // textContent throughout: the message is someone's free text.
    banner.querySelector(".ix-notice-when").textContent =
      notice.at ? `IguanaXterm restarts at ${when(notice.at)}.` : "";
    banner.querySelector(".ix-notice-text").textContent = notice.message;
  }

  function connect() {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    const socket = new WebSocket(`${scheme}://${window.location.host}/ws/notice`);
    socket.onmessage = (event) => {
      tries = 0;
      notice = JSON.parse(event.data).notice;
      show();
    };
    socket.onclose = () => {
      setTimeout(connect, RETRY_MS[Math.min(tries, RETRY_MS.length - 1)]);
      tries += 1;
    };
  }

  document.addEventListener("click", (event) => {
    if (!event.target.closest || !event.target.closest("[data-notice-hide]")) return;
    hidden = notice && notice.id;
    show();
  });

  window.IxNotice = { show };
  connect();
})();
