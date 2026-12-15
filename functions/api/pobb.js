// Cloudflare Pages Function: GET /api/pobb?id=<pobb_id>
// Fetches raw Path of Building 2 share codes from https://pobb.in/<id>/raw (bypassing browser CORS).

const ID_RE = /^[A-Za-z0-9_-]{4,32}$/;

export async function onRequestGet(context) {
  const url = new URL(context.request.url);
  const rawId = (url.searchParams.get("id") || "").trim();
  const id = rawId.replace(/^https?:\/\/(?:www\.)?pobb\.in\//i, "").replace(/\/raw\/?$/i, "").split(/[/?#]/)[0];

  if (!ID_RE.test(id)) {
    return new Response(JSON.stringify({ ok: false, error: "Invalid pobb.in ID." }), {
      status: 400,
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }

  try {
    const upstream = await fetch(`https://pobb.in/${encodeURIComponent(id)}/raw`, {
      headers: { "User-Agent": "PoE-Engine/2.0 (https://poeengine.com)" },
    });
    if (!upstream.ok) {
      return new Response(
        JSON.stringify({ ok: false, error: `pobb.in returned HTTP ${upstream.status} for '${id}'.` }),
        { status: upstream.status === 404 ? 404 : 502, headers: { "Content-Type": "application/json; charset=utf-8" } }
      );
    }
    const code = (await upstream.text()).trim();
    if (!code || code.length < 40 || code.startsWith("<html") || code.startsWith("<!DOCTYPE")) {
      return new Response(
        JSON.stringify({ ok: false, error: "pobb.in did not return a valid PoB2 share code." }),
        { status: 502, headers: { "Content-Type": "application/json; charset=utf-8" } }
      );
    }
    return new Response(JSON.stringify({ ok: true, id, code }), {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "public, max-age=300",
      },
    });
  } catch (err) {
    return new Response(
      JSON.stringify({ ok: false, error: `Failed to reach pobb.in: ${err?.message || String(err)}` }),
      { status: 502, headers: { "Content-Type": "application/json; charset=utf-8" } }
    );
  }
}
