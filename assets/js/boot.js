// Everyone starts here. Without a session only the home page's own files are available (see ppm_auth.PUBLIC_STATIC); Launch Platform Manager goes to the company sign-in,
// and the full application loads only for someone who has signed in.
const hash = location.hash.slice(1).split("/")[0];
const probe = await fetch("/api/me", { cache: "no-store", headers: { "X-PPM": "1" } }).catch(() => null);
if (probe && probe.status === 401) {
  if (!hash || hash === "home") {
    await import("./publichome.js");
  } else {
    try { sessionStorage.setItem("ppm-return", location.hash); } catch { /* storage blocked */ }
    location.assign("/auth/login");
  }
} else {
  await import("./main.js"); // signed in, sign-in switched off, or a server from before the sign-in update: main.js decides what to show
}
