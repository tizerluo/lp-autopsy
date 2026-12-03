// lpbot-notify: sends lpbot alert emails to the owner only (optional Cloudflare Email Worker).
// POST /notify with "Authorization: Bearer <NOTIFY_TOKEN>" and JSON {subject, text}. The recipient is fixed by
// configuration (OWNER_TO plus the binding's allowed_destination_addresses), never taken from the request.
const MAX_SUBJECT = 200;
const MAX_TEXT = 20000;
const MAX_BODY = 64 * 1024; // bytes; the notifier sends at most ~12000 chars per mail

async function sameSecret(given, expected) {
  // Compare digests so the comparison time does not depend on where the strings differ.
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(given)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  const x = new Uint8Array(a);
  const y = new Uint8Array(b);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/notify") return new Response("not found", { status: 404 });
    if (request.method !== "POST") return new Response("method not allowed", { status: 405 });
    if (!env.NOTIFY_TOKEN || !(await sameSecret(request.headers.get("authorization") || "", `Bearer ${env.NOTIFY_TOKEN}`))) {
      return new Response("forbidden", { status: 403 });
    }
    const declared = Number(request.headers.get("content-length") || 0);
    if (declared > MAX_BODY) return new Response("too large", { status: 413 });
    // Count bytes while streaming and stop at the cap, so an oversized body is never buffered whole.
    const chunks = [];
    let total = 0;
    if (request.body) {
      const reader = request.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        total += value.byteLength;
        if (total > MAX_BODY) {
          await reader.cancel();
          return new Response("too large", { status: 413 });
        }
        chunks.push(value);
      }
    }
    const raw = new Uint8Array(total);
    let at = 0;
    for (const c of chunks) {
      raw.set(c, at);
      at += c.byteLength;
    }
    let body;
    try {
      body = JSON.parse(new TextDecoder().decode(raw));
    } catch {
      return new Response("bad json", { status: 400 });
    }
    if (body === null || typeof body !== "object" || Array.isArray(body)) return new Response("bad json", { status: 400 });
    const { subject, text } = body;
    if (typeof subject !== "string" || typeof text !== "string" || !subject || !text) {
      return new Response("subject and text required", { status: 400 });
    }
    // Reject rather than truncate: a silently cut mail would be acknowledged as delivered (avoid silently truncating alerts).
    if (subject.length > MAX_SUBJECT || text.length > MAX_TEXT) return new Response("too large", { status: 413 });
    try {
      const sent = await env.EMAIL.send({ to: env.OWNER_TO, from: env.FROM, subject, text });
      return Response.json({ ok: true, id: sent && sent.messageId });
    } catch (error) {
      return Response.json({ ok: false, code: error && error.code ? String(error.code) : "send_failed" }, { status: 502 });
    }
  },
};
