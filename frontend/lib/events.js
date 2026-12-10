// Sample events for every type (PS section 7). All use account A-113 / customer C-113 of the example night.
export const EVENT_TYPES = [
  "SESSION_START", "SESSION_END", "RULES_UPDATE", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY",
  "SALARY_CREDIT", "REMITTANCE_IN", "LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET",
  "BENEFICIARY_ADD", "ANALYST_VERDICT",
];

const BASE = Date.UTC(2026, 11, 10, 22, 0, 0); // 2026-12-10 22:00 Dhaka (+06:00 -> UTC 16:00)

/** Dhaka timestamp "YYYY-MM-DDTHH:MM:SS+06:00" `minutes` after the night starts (ts must grow with seq). */
export function stamp(minutes) {
  const d = new Date(BASE + minutes * 60000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())}T${p(d.getUTCHours())}:${p(d.getUTCMinutes())}:${p(d.getUTCSeconds())}+06:00`;
}

export const CUSTOMER = {
  id: "C-113", segment: "SALARIED", age_band: "26-35", account_age_days: 1460,
  last_active_days: 1, avg_monthly_out: 30000, home_geo: "Rajshahi",
};

export const SAMPLE_RULES = {
  version: "R-1",
  default: { decision: "APPROVE", reason: "NONE" },
  rules: [
    {
      id: "R-ATO-02", priority: 10, enabled: true,
      text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
    },
  ],
};

// Night 0's RULES_UPDATE (R-2): R-ATO-02 re-said, plus R-ATO-03 (2+ failed logins in 45 min and a SIM swap -> HOLD).
export const SAMPLE_RULES_2 = {
  version: "R-2",
  default: { decision: "APPROVE", reason: "NONE" },
  rules: [
    {
      id: "R-ATO-02", priority: 10, enabled: true,
      text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules.",
    },
    {
      id: "R-ATO-03", priority: 20, enabled: true,
      text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
    },
  ],
};

export function template(type, sessionId, seq) {
  const ts = stamp(seq);
  const env = { session_id: sessionId, seq, type, ts, received_at: ts };
  const money = { customer: CUSTOMER, account_id: "A-113" };
  switch (type) {
    case "SESSION_START":
      return { ...env, config: {
        night_start: stamp(0), night_end: "2026-12-11T06:00:00+06:00", hold_capacity_per_hour: 2, gap_timeout_ms: 1500,
        accounts: [{ account_id: "A-113", customer_id: "C-113", balance: 80000 }, { account_id: "A-114", customer_id: "C-114", balance: 20000 }],
        rules: SAMPLE_RULES } };
    case "SESSION_END": return env;
    case "RULES_UPDATE": return { ...env, rules: SAMPLE_RULES_2 };
    case "TRANSFER":
      return { ...env, ...money, amount: 15000, rail: "NPSB", device_id: "D-ff02", geo: "Dhaka",
        counterparty: { account_id: "X-771", bank: "Eastern Bank", name: "Rakib Traders", first_seen: null }, memo: "invest bonus" };
    case "MFS_CASHOUT": return { ...env, ...money, amount: 5000, agent_id: "AG-7", geo: "Dhaka" };
    case "CARD_TXN":
      return { ...env, ...money, amount: 900, card_id: "K-1", entry_mode: "ONLINE",
        merchant: { id: "M-1", category: "GROCERY", country: "BD" } };
    case "BILL_PAY": return { ...env, ...money, amount: 1200, biller_category: "ELECTRICITY" };
    case "SALARY_CREDIT": return { ...env, ...money, amount: 40000, source: "ACME Ltd" };
    case "REMITTANCE_IN": return { ...env, ...money, amount: 25000, source_country: "AE" };
    case "LOGIN": return { ...env, customer: CUSTOMER, device_id: "D-ff02", geo: "Dhaka", success: false };
    case "DEVICE_CHANGE": return { ...env, customer: CUSTOMER, old_device_id: "D-ff02", new_device_id: "D-9a1c" };
    case "SIM_SWAP": return { ...env, customer: CUSTOMER };
    case "PASSWORD_RESET": return { ...env, customer: CUSTOMER, device_id: "D-ff02", method: "SMS_OTP" };
    case "BENEFICIARY_ADD":
      return { ...env, customer: CUSTOMER, beneficiary: { account_id: "X-771", bank: "Eastern Bank", name: "Rakib Traders" } };
    case "ANALYST_VERDICT": return { ...env, ref_seq: Math.max(1, seq - 1), verdict: "FRAUD" };
    default: return env;
  }
}

export function pretty(obj) {
  return JSON.stringify(obj, null, 2);
}
