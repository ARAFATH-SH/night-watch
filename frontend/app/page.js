"use client";

import { useEffect, useState } from "react";
import { EVENT_TYPES, template, pretty } from "../lib/events";
import { decide, health, replayNight0 } from "../lib/api";

const newSession = () => `S-web-${Math.random().toString(36).slice(2, 7)}`;

function Status({ code }) {
  const cls = code === 200 ? "ok" : code >= 400 && code < 500 ? "warn" : "bad";
  return <span className={`pill ${cls}`}>{code === 0 ? "network error" : code}</span>;
}

function Composer() {
  const [sid, setSid] = useState("S-web");
  const [seq, setSeq] = useState(1);
  const [type, setType] = useState("SESSION_START");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [history, setHistory] = useState([]);
  const [shown, setShown] = useState(null);

  useEffect(() => { const s = newSession(); setSid(s); setBody(pretty(template("SESSION_START", s, 1))); }, []);

  const fill = (t, s = sid, q = seq) => setBody(pretty(template(t, s, q)));

  async function send(raw = body) {
    setBusy(true);
    const res = await decide(raw);
    let sent = null;
    try { sent = JSON.parse(raw); } catch {}
    const entry = { ...res, raw, label: sent ? `#${sent.seq} ${sent.type}` : "(malformed)" };
    setHistory((h) => [entry, ...h]);
    setShown(entry);
    setBusy(false);
    if (res.status === 200 || res.status === 422) {  // the seq took its turn: prepare the next event
      const next = (sent?.seq ?? seq) + 1;
      setSeq(next);
      fill(type === "SESSION_START" ? "LOGIN" : type, sid, next);
      if (type === "SESSION_START") setType("LOGIN");
    }
  }

  function freshSession() {
    const s = newSession();
    setSid(s); setSeq(1); setType("SESSION_START"); fill("SESSION_START", s, 1);
  }

  return (
    <div className="grid">
      <div className="panel">
        <h2>Compose event</h2>
        <div className="row">
          <div><label>session_id</label><input value={sid} onChange={(e) => { setSid(e.target.value); fill(type, e.target.value, seq); }} /></div>
          <div><label>seq</label><input type="number" value={seq} onChange={(e) => { const q = Number(e.target.value); setSeq(q); fill(type, sid, q); }} /></div>
          <div><label>type</label>
            <select value={type} onChange={(e) => { setType(e.target.value); fill(e.target.value); }}>
              {EVENT_TYPES.map((t) => <option key={t}>{t}</option>)}
            </select></div>
        </div>
        <label>request body (raw JSON, editable: break it on purpose to test validation)</label>
        <textarea value={body} onChange={(e) => setBody(e.target.value)} spellCheck={false} />
        <div className="actions">
          <button className="btn" disabled={busy} onClick={() => send()}>{busy ? "Waiting..." : "Send"}</button>
          <button className="btn ghost" disabled={busy} onClick={() => send(body)}>Send again (duplicate)</button>
          <button className="btn ghost" onClick={() => fill(type)}>Reset template</button>
          <button className="btn ghost" onClick={freshSession}>New session</button>
        </div>
        <p className="muted">Send in seq order, or skip a seq to see the 1.5 s gap wait. Re-sending the same body tests duplicate replay;
          changing a field tests PAYLOAD_MISMATCH.</p>
      </div>
      <div className="panel">
        <h2>Response</h2>
        {shown ? (
          <>
            <Status code={shown.status} /> <span className="muted">{shown.ms.toFixed(0)} ms - {shown.label}</span>
            <pre>{typeof shown.body === "string" ? shown.body : pretty(shown.body)}</pre>
          </>
        ) : <p className="muted">Nothing sent yet.</p>}
        <h2 style={{ marginTop: 16 }}>History</h2>
        <div className="hist">
          {history.map((h, i) => (
            <div key={i} onClick={() => setShown(h)}>
              <Status code={h.status} /><span>{h.label}</span>
              <span className="muted">{h.body?.decision ?? h.body?.error ?? ""}</span>
              <span className="muted" style={{ marginLeft: "auto" }}>{h.ms.toFixed(0)} ms</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

function Replay() {
  const [rows, setRows] = useState([]);
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);

  async function run() {
    setBusy(true); setRows([]); setResult(null);
    const r = await replayNight0((row) => setRows((x) => [...x, row]));
    setResult(r); setBusy(false);
  }

  return (
    <div className="grid">
      <div className="panel">
        <h2>Replay Night 0</h2>
        <p className="muted">Sends the 7 deliveries of docs/Night_Watch_Night_0.json (the out-of-order wave 4, 3 concurrently, staggered)
          under a fresh session id, and compares every field with the expected answer. The backend needs the Night 0 rules
          compiled (an LLM key in .env, or a seeded cache: <code>scripts/replay_night0.py --seed-cache</code>).</p>
        <div className="actions"><button className="btn" disabled={busy} onClick={run}>{busy ? "Running..." : "Run Night 0"}</button></div>
        <table style={{ marginTop: 12 }}>
          <thead><tr><th>seq</th><th>type</th><th>result</th><th>ms</th></tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.seq}>
                <td>{r.seq}</td><td>{r.type}</td>
                <td>{r.lines.length ? <span className="pill bad">DIFF</span> : <span className="pill ok">OK</span>}
                  {r.lines.map((l, i) => <div className="diff" key={i}>{l}</div>)}</td>
                <td>{r.ms.toFixed(0)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="panel">
        <h2>Checks per dimension</h2>
        {result ? (
          <>
            <p className="muted">session {result.sid}</p>
            <table><tbody>
              {Object.entries(result.tally).map(([dim, [ok, total]]) => (
                <tr key={dim}><td>{dim}</td><td><span className={`pill ${ok === total ? "ok" : "bad"}`}>{ok}/{total}</span></td></tr>
              ))}
            </tbody></table>
          </>
        ) : <p className="muted">Run the replay to see the tally.</p>}
      </div>
    </div>
  );
}

export default function Page() {
  const [tab, setTab] = useState("compose");
  const [h, setH] = useState(null);
  const check = async () => setH(await health());
  useEffect(() => { check(); }, []);

  return (
    <>
      <header>
        <h1>Night Watch - test console</h1>
        <span className="muted">backend via /backend (BACKEND_URL)</span>
        <span style={{ marginLeft: "auto" }}>
          {h ? <span className={`pill ${h.ok ? "ok" : "bad"}`}>{h.ok ? `backend up (${h.ms.toFixed(0)} ms)` : "backend down"}</span> : "..."}
          {" "}<button className="btn ghost" onClick={check}>Check /health</button>
        </span>
      </header>
      <main>
        <div className="tabs">
          <button className={tab === "compose" ? "on" : ""} onClick={() => setTab("compose")}>Send events</button>
          <button className={tab === "replay" ? "on" : ""} onClick={() => setTab("replay")}>Replay Night 0</button>
        </div>
        {tab === "compose" ? <Composer /> : <Replay />}
      </main>
    </>
  );
}
