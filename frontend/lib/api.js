// All calls go through the Next.js proxy: /backend/* -> the FastAPI service.
export async function health() {
  const t0 = performance.now();
  try {
    const r = await fetch("/backend/health", { cache: "no-store" });
    return { ok: r.ok, status: r.status, body: await r.json(), ms: performance.now() - t0 };
  } catch (e) {
    return { ok: false, status: 0, body: { error: String(e) }, ms: performance.now() - t0 };
  }
}

/** POST a raw body to /decide (raw on purpose: malformed JSON can be tested too). */
export async function decide(rawBody) {
  const t0 = performance.now();
  try {
    const r = await fetch("/backend/decide", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: rawBody, cache: "no-store",
    });
    const text = await r.text();
    let body;
    try { body = JSON.parse(text); } catch { body = text; }
    return { status: r.status, body, ms: performance.now() - t0 };
  } catch (e) {
    return { status: 0, body: { error: String(e) }, ms: performance.now() - t0 };
  }
}

// ------------------------------------------------------------------ Night 0 replay (port of scripts/replay_night0.py)

export function compare(expected, got, statusExp, statusGot, tally) {
  const lines = [];
  const check = (dim, exp, act) => {
    const t = (tally[dim] ||= [0, 0]);
    t[1] += 1;
    if (JSON.stringify(exp) === JSON.stringify(act)) t[0] += 1;
    else lines.push(`${dim}: expected ${JSON.stringify(exp)}, got ${JSON.stringify(act)}`);
  };
  check("status", statusExp, statusGot);
  if (statusExp !== 200 || statusGot !== 200) return lines;
  for (const dim of ["decision", "reason_codes", "matched_rules", "actions"]) check(dim, expected[dim], got?.[dim]);
  if ("balance_after" in expected) check("balance_after", expected.balance_after, got?.balance_after);
  for (const [name, v] of Object.entries(expected.facts || {})) check(`fact ${name}`, v, got?.facts?.[name] ?? "<absent>");
  return lines;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export async function replayNight0(onStep) {
  const night = await (await fetch("/night0.json")).json();
  const suffix = Date.now().toString(36).slice(-5);
  const sid = `${night.deliveries[0].event.session_id}-${suffix}`; // fresh session per run
  const tally = {};
  const bySeq = Object.fromEntries(night.deliveries.map((d) => [d.event.seq, d]));
  const send = async (d, delay = 0) => {
    await sleep(delay);
    const res = await decide(JSON.stringify({ ...d.event, session_id: sid }));
    const lines = compare(d.body, res.body, d.status, res.status, tally);
    const row = { seq: d.event.seq, type: d.event.type, ms: res.ms, lines, body: res.body };
    onStep(row);
    return row;
  };
  const rows = [];
  let i = 0;
  while (i < night.deliveries.length) {
    const d = night.deliveries[i];
    if (d.wave === "ooo") {
      const group = night.deliveries.filter((x, k) => k >= i && x.wave === "ooo");
      const order = night.waves.find((w) => w.kind === "ooo").order;
      rows.push(...(await Promise.all(order.map((s, k) => send(bySeq[s], Math.min(100, 50 * k))))));
      i += group.length;
    } else {
      rows.push(await send(d));
      i += 1;
    }
  }
  return { sid, rows, tally };
}
