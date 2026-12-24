// Runs only for /live, /live/* and paths that match no file of the saved demo (see wrangler.toml).
// env.APP_ORIGIN is the tunnel to the live app (https) and env.START_URL the function that starts the app.
// Both are Worker secrets, stored once by the owner with `wrangler secret put`.

const HEALTH = "/live/_stcore/health";
// What Cloudflare answers for a tunnel or app it cannot reach. The app's own errors use other codes,
// except that its health address says 503 while it is not ready, which also means "not running".
const UNREACHABLE = new Set([502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 527, 530]);
const NO_STORE = { "Cache-Control": "no-store" };

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/api/start") return start(request, env);
    if (url.pathname !== "/live" && !url.pathname.startsWith("/live/")) return new Response(null, { status: 404 });

    // The app accepts browsers from one public address only.
    if (url.hostname === "modellm.blaym.io" && url.pathname !== HEALTH && isPageVisit(request)) {
      return redirect("https://factflow.blaym.io" + url.pathname + url.search);
    }

    try {
      const app = new URL(env.APP_ORIGIN);
      // The request is passed on whole: method, headers, streamed body and WebSocket upgrade.
      const response = await fetch(new Request(app.origin + url.pathname + url.search, request), { redirect: "manual" });
      if (!UNREACHABLE.has(response.status)) return keepAddress(response, app);
      // Cloudflare's error page names the tunnel, so none of it is passed on.
      await response.body?.cancel();
    } catch {
      // No address stored, or the app could not be reached.
    }
    if (url.pathname !== HEALTH && isPageVisit(request)) return redirect("/");
    return new Response("The live app is not running.", { status: 503, headers: NO_STORE });
  },
};

// A browser opening a page, as opposed to a script, an upload or a WebSocket.
function isPageVisit(request) {
  if (request.method !== "GET") return false;
  const mode = request.headers.get("Sec-Fetch-Mode");
  return mode ? mode === "navigate" : (request.headers.get("Accept") || "").includes("text/html");
}

function redirect(location) {
  return new Response(null, { status: 302, headers: { ...NO_STORE, Location: location } });
}

// The app redirects to its own name (/live to /live/): keep the visitor on this address.
function keepAddress(response, app) {
  const location = response.headers.get("Location");
  const to = location && new URL(location, app);
  if (!to || to.host !== app.host) return response;
  const moved = new Response(response.body, response);
  moved.headers.set("Location", to.pathname + to.search + to.hash);
  return moved;
}

// The visitor's headers and body stay here: the function needs neither.
async function start(request, env) {
  if (request.method !== "POST") return Response.json({ status: "error" }, { status: 405, headers: { ...NO_STORE, Allow: "POST" } });
  try {
    const response = await fetch(env.START_URL, { method: "POST", redirect: "manual" });
    const { status } = await response.json();
    if (response.status === 200 && (status === "started" || status === "running")) {
      return Response.json({ status }, { headers: NO_STORE });
    }
  } catch {
    // No address stored, the function could not be reached, or its answer was not JSON.
  }
  return Response.json({ status: "error" }, { status: 503, headers: NO_STORE });
}
