const OFFLINE_HTML = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Offline — RSS Distill</title>
  <style>
    :root { color-scheme: light dark; }
    body { margin: 0; min-height: 100dvh; display: grid; place-items: center; padding: 1.5rem;
      font-family: system-ui, -apple-system, sans-serif; background: #f6f7f9; color: #111827; }
    @media (prefers-color-scheme: dark) { body { background: #0b0e14; color: #f1f5f9; } }
    main { max-width: 24rem; text-align: center; }
    a { display: inline-block; margin-top: 1rem; padding: 0.6rem 1.2rem; border-radius: 8px;
      background: #2563eb; color: #fff; text-decoration: none; font-weight: 600; }
  </style>
</head>
<body>
  <main>
    <h1>You are offline</h1>
    <p>Cannot reach RSS Distill right now. Check your connection and try again.</p>
    <a href="">Try again</a>
  </main>
</body>
</html>`;

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET" || event.request.mode !== "navigate") {
    return;
  }
  event.respondWith(
    fetch(event.request).catch(
      () =>
        new Response(OFFLINE_HTML, {
          status: 503,
          headers: { "Content-Type": "text/html; charset=utf-8" },
        }),
    ),
  );
});
