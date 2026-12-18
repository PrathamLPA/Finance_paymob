"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { api } from "@/lib/api";
import { RequireAuth } from "@/components/require-auth";
import { PageHeader } from "@/components/page-header";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";

type Channel = { channel: string; label: string; enabled: boolean };

type Overview = {
  finance_manager_verification: boolean;
  verification_channels: Channel[];
  pending_verifications: number;
  data_mode: "test" | "live";
};

function SettingsPage() {
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    const overview = await api<Overview>("/api/staff/admin/overview");
    setData(overview);
  }, []);

  useEffect(() => {
    refresh().catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, [refresh]);

  async function setVerification(enabled: boolean) {
    setBusy(true);
    setError("");
    // Flip the switch at once; put it back if the server says no.
    setData((d) => (d ? { ...d, finance_manager_verification: enabled } : d));
    try {
      await api("/api/staff/admin/verification", {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      });
      void refresh().catch(() => undefined);
    } catch (err) {
      setData((d) => (d ? { ...d, finance_manager_verification: !enabled } : d));
      setError(err instanceof Error ? err.message : "Could not update the switch");
    } finally {
      setBusy(false);
    }
  }

  const channels = data?.verification_channels ?? [];
  const allOn = channels.length > 0 && channels.every((c) => c.enabled);
  const someOn = channels.some((c) => c.enabled);
  const on = allOn;

  async function setChannel(channel: string, enabled: boolean) {
    setBusy(true);
    setError("");
    // Flip it at once; put it back if the server says no.
    const flip = (value: boolean) =>
      setData((d) =>
        d
          ? {
              ...d,
              verification_channels: d.verification_channels.map((c) =>
                c.channel === channel ? { ...c, enabled: value } : c
              ),
            }
          : d
      );
    flip(enabled);
    try {
      await api(`/api/staff/admin/verification/channels/${channel}`, {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      });
      void refresh().catch(() => undefined);
    } catch (err) {
      flip(!enabled);
      setError(err instanceof Error ? err.message : "Could not update the switch");
    } finally {
      setBusy(false);
    }
  }

  const live = data?.data_mode === "live";
  const [confirmText, setConfirmText] = useState("");
  const [cleared, setCleared] = useState("");
  const phrase = live ? "DELETE LIVE DATA" : "CLEAR TEST DATA";

  async function setMode(next: "test" | "live") {
    const message =
      next === "live"
        ? "Switch to PRODUCTION data? Screens will start from zero and show only real payments. Test data is kept and comes back when you switch to test."
        : "Switch to TEST data? Screens will show only test payments. Production data is kept.";
    if (!window.confirm(message)) return;
    setBusy(true);
    setError("");
    setCleared("");
    const previous = data?.data_mode ?? "test";
    setData((d) => (d ? { ...d, data_mode: next } : d));
    try {
      await api("/api/staff/admin/data-mode", {
        method: "PUT",
        body: JSON.stringify({ mode: next }),
      });
      void refresh().catch(() => undefined);
    } catch (err) {
      setData((d) => (d ? { ...d, data_mode: previous } : d));
      setError(err instanceof Error ? err.message : "Could not switch the data mode");
    } finally {
      setBusy(false);
    }
  }

  async function clearData() {
    setBusy(true);
    setError("");
    setCleared("");
    try {
      const res = await api<{ deleted: Record<string, number> }>("/api/staff/admin/clear-data", {
        method: "POST",
        body: JSON.stringify({ confirm: confirmText }),
      });
      const total = Object.values(res.deleted).reduce((a, b) => a + b, 0);
      setCleared(`Cleared ${total} record${total === 1 ? "" : "s"} of ${live ? "production" : "test"} data.`);
      setConfirmText("");
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not clear the data");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-8">
      <PageHeader
        title="Settings"
        description="Choose which payment types wait for a finance manager before the invoice is sent. Turn a type off when its payments should continue on their own."
      />
      {error ? <p className="text-sm text-red-700">{error}</p> : null}

      <Card>
        <CardHeader>
          <CardTitle>Only after manager confirmation</CardTitle>
          <CardDescription>
            When this is on, a recorded payment does not send the invoice, update Bitrix, or fire the
            follow-up trigger until a finance manager confirms it. When it is off, those steps run as
            soon as the payment is recorded.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex items-center justify-between gap-4">
          <div>
            <p className="text-sm font-medium text-stone-900">
              All payment types: {allOn ? "On" : someOn ? "On for some" : "Off"}
            </p>
            <p className="text-sm text-stone-600">
              {data
                ? `${data.pending_verifications} payment${data.pending_verifications === 1 ? "" : "s"} waiting`
                : "Loading…"}
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={on}
            aria-label="Only after manager confirmation"
            disabled={busy || data === null}
            onClick={() => setVerification(!on)}
            className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
              on ? "bg-teal-800" : "bg-stone-300"
            }`}
          >
            <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${on ? "translate-x-5" : "translate-x-0"}`} />
          </button>
        </CardContent>
        <CardContent className="border-t border-stone-200 pt-4">
          <p className="text-sm font-medium text-stone-900">Or choose it for each payment type</p>
          <p className="mb-3 text-sm text-stone-600">
            Only the types switched on wait for a finance manager. The others send the invoice and
            update Bitrix as soon as the payment is recorded.
          </p>
          <ul className="divide-y divide-stone-200 rounded-lg border border-stone-200">
            {channels.map((c) => (
              <li key={c.channel} className="flex items-center justify-between gap-4 px-3 py-2.5">
                <div>
                  <p className="text-sm font-medium text-stone-900">{c.label}</p>
                  <p className="text-xs text-stone-500">
                    {c.enabled ? "Waits for a finance manager" : "Goes through on its own"}
                  </p>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={c.enabled}
                  aria-label={`Finance check for ${c.label}`}
                  disabled={busy || data === null}
                  onClick={() => setChannel(c.channel, !c.enabled)}
                  className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
                    c.enabled ? "bg-teal-800" : "bg-stone-300"
                  }`}
                >
                  <span
                    className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${
                      c.enabled ? "translate-x-5" : "translate-x-0"
                    }`}
                  />
                </button>
              </li>
            ))}
          </ul>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Production data</CardTitle>
          <CardDescription>
            Off: every payment, cash collection, bank transfer and email you create is test data. On:
            they are production data and the screens start from zero. The two sets are kept apart, so
            switching back and forth never mixes them. Bitrix, Zoho and Paymob are not switched: a test
            payment still reaches the real systems, so use test leads while this is off.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex items-center justify-between gap-4">
          <div>
            <p className="text-sm font-medium text-stone-900">
              {data ? (live ? "On - production data" : "Off - test data") : "Loading..."}
            </p>
            <p className="text-sm text-stone-600">
              Do not switch while a customer is in the middle of paying.
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={live}
            aria-label="Production data"
            disabled={busy || data === null}
            onClick={() => setMode(live ? "test" : "live")}
            className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
              live ? "bg-teal-800" : "bg-stone-300"
            }`}
          >
            <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${live ? "translate-x-5" : "translate-x-0"}`} />
          </button>
        </CardContent>
      </Card>

      <AdmissionsCard />

      <CrossSellCard />

      <PosVerificationCard />

      <AmUpdatesCard />

      <ApprovalNotifyCard />

      <Card>
        <CardHeader>
          <CardTitle>Clear {live ? "production" : "test"} payment data</CardTitle>
          <CardDescription>
            Permanently deletes every payment, cash collection, deposit, bank transfer, finance check and
            email of the {live ? "PRODUCTION" : "test"} data set, so collected goes back to 0. The other
            data set is not touched. Bitrix, Zoho and Google Drive are not changed.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-sm text-stone-600">
            Type <span className="font-mono font-semibold">{phrase}</span> to enable the button.
          </p>
          <div className="flex flex-wrap items-center gap-3">
            <input
              value={confirmText}
              onChange={(e) => setConfirmText(e.target.value)}
              placeholder={phrase}
              className="h-9 w-64 rounded-md border border-stone-300 px-3 text-sm"
            />
            <Button variant="outline" disabled={busy || confirmText.trim() !== phrase} onClick={clearData}>
              Clear {live ? "production" : "test"} data
            </Button>
          </div>
          {cleared ? <p className="text-sm text-emerald-800">{cleared}</p> : null}
        </CardContent>
      </Card>

      <div className="flex flex-wrap items-center gap-3 text-sm text-stone-600">
        <span>Confirm or reject waiting payments on Finance check.</span>
        <Button asChild variant="outline" size="sm">
          <Link href="/admin/verification">Open finance check</Link>
        </Button>
      </div>
    </div>
  );
}

type Admissions = {
  enabled: boolean;
  popup_enabled: boolean;
  pilot_user_ids: number[];
  hold_deal_won: boolean;
  status_field: string;
  app_token_known: boolean;
  agents_listening: number;
  leads_with_details: number;
  leads_waiting: number;
  waiting: { lead_id: number; held_at: string | null }[];
};

function AdmissionsCard() {
  const [info, setInfo] = useState<Admissions | null>(null);
  const [pilot, setPilot] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    const res = await api<Admissions>("/api/staff/admin/admissions");
    setInfo(res);
    setPilot(res.pilot_user_ids.join(", "));
  }, []);

  useEffect(() => {
    load().catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, [load]);

  async function save(body: { popup_enabled?: boolean; pilot_user_ids?: number[] }) {
    setBusy(true);
    setError("");
    setNote("");
    try {
      const res = await api<Admissions>("/api/staff/admin/admissions", {
        method: "PUT",
        body: JSON.stringify(body),
      });
      setInfo((d) => (d ? { ...d, ...res } : d));
      setPilot(res.pilot_user_ids.join(", "));
      setNote("Saved.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save");
    } finally {
      setBusy(false);
    }
  }

  const popup = Boolean(info?.popup_enabled);
  const ids = pilot
    .split(/[\s,;]+/)
    .filter((x) => /^\d+$/.test(x))
    .map(Number);

  return (
    <Card>
      <CardHeader>
        <CardTitle>Admission details (Bitrix)</CardTitle>
        <CardDescription>
          Sales agents fill start date, mode, timing and costs for each course on a lead, in the
          lead&apos;s Admissions tab or the popup that opens after they save products. Deal Won waits
          until every course is filled, and each course&apos;s B2C Ops card gets its own details.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error ? <p className="text-sm text-red-700">{error}</p> : null}
        {info && !info.enabled ? (
          <p className="rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-900">
            Switched off on the server. Set ADMISSIONS_ENABLED=true on Railway to turn it on.
          </p>
        ) : null}
        <div className="flex items-center justify-between gap-4">
          <div>
            <p className="text-sm font-medium text-stone-900">
              Popup after saving products: {info ? (popup ? "On" : "Off") : "Loading..."}
            </p>
            <p className="text-sm text-stone-600">
              Off stops the popup for everyone at once. The tab and the Deal Won check keep working.
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={popup}
            aria-label="Popup after saving products"
            disabled={busy || !info || !info.enabled}
            onClick={() => save({ popup_enabled: !popup })}
            className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
              popup ? "bg-teal-800" : "bg-stone-300"
            }`}
          >
            <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${popup ? "translate-x-5" : "translate-x-0"}`} />
          </button>
        </div>
        <div className="space-y-2">
          <label htmlFor="pilot" className="text-sm font-medium text-stone-900">
            Pilot: Bitrix user IDs who get the popup (empty = everyone)
          </label>
          <div className="flex flex-wrap items-center gap-3">
            <input
              id="pilot"
              value={pilot}
              onChange={(e) => setPilot(e.target.value)}
              placeholder="e.g. 161836, 2241"
              className="h-9 w-72 max-w-full rounded-md border border-stone-300 px-3 text-sm"
            />
            <Button variant="outline" size="sm" disabled={busy || !info} onClick={() => save({ pilot_user_ids: ids })}>
              Save pilot list
            </Button>
          </div>
          {note ? <p className="text-sm text-emerald-800">{note}</p> : null}
        </div>
        {info ? (
          <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
            <div>
              <dt className="text-stone-500">Agents listening now</dt>
              <dd className="font-medium text-stone-900">{info.agents_listening}</dd>
            </div>
            <div>
              <dt className="text-stone-500">Leads with details</dt>
              <dd className="font-medium text-stone-900">{info.leads_with_details}</dd>
            </div>
            <div>
              <dt className="text-stone-500">Paid, waiting for details</dt>
              <dd className="font-medium text-stone-900">{info.leads_waiting}</dd>
            </div>
            <div>
              <dt className="text-stone-500">Bitrix app linked</dt>
              <dd className="font-medium text-stone-900">{info.app_token_known ? "Yes" : "Not yet"}</dd>
            </div>
          </dl>
        ) : null}
        {info && info.waiting.length ? (
          <p className="text-sm text-stone-600">
            Waiting leads: {info.waiting.map((w) => w.lead_id).join(", ")}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

type CourseCards = {
  enabled: boolean;
  missing_setup: string[];
  leads_with_cards: number;
  cards_made: number;
  portal: string;
  recent: {
    lead_id: number;
    cards: { kind: string; course: string | null; deal_id: number | null; amount: string | null }[];
  }[];
};

const CARD_LABELS: Record<string, string> = {
  sales: "Sales",
  ops: "B2C Ops",
  finance: "Finance",
  balance_due: "Balance Due",
  current_revenue: "Current Revenue",
  general: "General",
  am: "AM card",
};

// Retired: split orders use the cross-sell split + the robots (see COURSE_CARDS_SETUP.md).
// eslint-disable-next-line @typescript-eslint/no-unused-vars
function CourseCardsCard() {
  const [info, setInfo] = useState<CourseCards | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setInfo(await api<CourseCards>("/api/staff/admin/course-cards"));
  }, []);

  useEffect(() => {
    load().catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, [load]);

  async function toggle(next: boolean) {
    const message = next
      ? "Turn ON one card per course? From the next paid lead with 2 or more courses, the app makes the Sales, Ops, Finance, Balance Due, Current Revenue and General cards itself. The Bitrix robots must have the 'skip when marked' condition first."
      : "Turn OFF one card per course? Leads go back to the Bitrix robots. Cards already made stay as they are.";
    if (!window.confirm(message)) return;
    setBusy(true);
    setError("");
    try {
      const res = await api<CourseCards>("/api/staff/admin/course-cards", {
        method: "PUT",
        body: JSON.stringify({ enabled: next }),
      });
      setInfo((d) => (d ? { ...d, ...res } : d));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not switch");
    } finally {
      setBusy(false);
    }
  }

  const on = Boolean(info?.enabled);
  const blocked = Boolean(info && info.missing_setup.length && !on);

  return (
    <Card>
      <CardHeader>
        <CardTitle>One card per course (leads with 2+ courses)</CardTitle>
        <CardDescription>
          When a paid lead has several courses, the app makes one Sales card and one B2C Ops card per
          course, plus one Finance, Balance Due, Current Revenue and General card for the whole order.
          Every card gets all the lead&apos;s details and sits on the same contact. A new student also gets
          their one AM card (contact only, as bitrix-cleanup makes it). Later payments update every card
          with its own share. Leads with one course are not affected.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error ? <p className="text-sm text-red-700">{error}</p> : null}
        {blocked ? (
          <div className="rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-900">
            <p className="font-medium">Set up before turning on:</p>
            <ul className="mt-1 list-disc pl-5">
              {info?.missing_setup.map((m) => <li key={m}>{m}</li>)}
            </ul>
          </div>
        ) : null}
        <div className="flex items-center justify-between gap-4">
          <div>
            <p className="text-sm font-medium text-stone-900">{info ? (on ? "On" : "Off") : "Loading..."}</p>
            <p className="text-sm text-stone-600">
              {info
                ? `${info.cards_made} card${info.cards_made === 1 ? "" : "s"} made for ${info.leads_with_cards} lead${info.leads_with_cards === 1 ? "" : "s"}`
                : ""}
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={on}
            aria-label="One card per course"
            disabled={busy || !info || blocked}
            onClick={() => toggle(!on)}
            className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
              on ? "bg-teal-800" : "bg-stone-300"
            }`}
          >
            <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${on ? "translate-x-5" : "translate-x-0"}`} />
          </button>
        </div>
        {info && info.recent.length ? (
          <div className="space-y-2">
            <p className="text-sm font-medium text-stone-900">Recent leads</p>
            {info.recent.map((lead) => (
              <div key={lead.lead_id} className="rounded-md border border-stone-200 px-3 py-2 text-sm">
                <p className="font-medium text-stone-900">Lead {lead.lead_id}</p>
                <div className="mt-1 flex flex-wrap gap-2">
                  {lead.cards.map((c, i) =>
                    c.deal_id && info.portal ? (
                      <a
                        key={i}
                        href={`https://${info.portal}/crm/deal/details/${c.deal_id}/`}
                        target="_blank"
                        rel="noreferrer"
                        className="rounded bg-stone-100 px-2 py-0.5 text-xs text-teal-900 hover:bg-stone-200"
                      >
                        {CARD_LABELS[c.kind] ?? c.kind}
                        {c.course ? ` · ${c.course}` : ""}
                      </a>
                    ) : (
                      <span key={i} className="rounded bg-amber-50 px-2 py-0.5 text-xs text-amber-900">
                        {CARD_LABELS[c.kind] ?? c.kind} (not made yet)
                      </span>
                    )
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

type CrossSell = {
  enabled: boolean;
  missing_setup: string[];
  portal: string;
  recent: { parent_lead_id: number; leads: { course: string; lead_id: number | null; triggered: boolean }[] }[];
};

function CrossSellCard() {
  const [info, setInfo] = useState<CrossSell | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    api<CrossSell>("/api/staff/admin/crosssell")
      .then(setInfo)
      .catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, []);

  async function toggle(next: boolean) {
    const message = next
      ? "Turn ON the cross-sell split? From the next paid lead with 2 or more courses, the lead keeps its first course and every other course becomes a 'Cross-sell' lead (with all its data, payment share, files and timeline), triggered like the parent."
      : "Turn OFF the cross-sell split? Paid leads keep all their courses again. Leads already split stay as they are.";
    if (!window.confirm(message)) return;
    setBusy(true);
    setError("");
    try {
      const res = await api<CrossSell>("/api/staff/admin/crosssell", {
        method: "PUT",
        body: JSON.stringify({ enabled: next }),
      });
      setInfo((d) => (d ? { ...d, ...res } : d));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not switch");
    } finally {
      setBusy(false);
    }
  }

  const on = Boolean(info?.enabled);
  const blocked = Boolean(info && info.missing_setup.length && !on);
  const link = (id: number) =>
    info?.portal ? `https://${info.portal}/crm/lead/details/${id}/` : undefined;

  return (
    <Card>
      <CardHeader>
        <CardTitle>Cross-sell split (leads with 2+ courses)</CardTitle>
        <CardDescription>
          When a paid lead has several courses and every course has its admission details, the lead keeps
          its first course and every other course becomes a new &quot;Cross-sell&quot; lead. Each new lead gets
          all the lead&apos;s data and files, its course&apos;s share of the payment, its admission details and a
          copy of the timeline comments, then goes through the same trigger as the parent.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error ? <p className="text-sm text-red-700">{error}</p> : null}
        {blocked ? (
          <div className="rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-900">
            <p className="font-medium">Set up before turning on:</p>
            <ul className="mt-1 list-disc pl-5">
              {info?.missing_setup.map((m) => <li key={m}>{m}</li>)}
            </ul>
          </div>
        ) : null}
        <div className="flex items-center justify-between gap-4">
          <p className="text-sm font-medium text-stone-900">{info ? (on ? "On" : "Off") : "Loading..."}</p>
          <button
            type="button"
            role="switch"
            aria-checked={on}
            aria-label="Cross-sell split"
            disabled={busy || !info || blocked}
            onClick={() => toggle(!on)}
            className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
              on ? "bg-teal-800" : "bg-stone-300"
            }`}
          >
            <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${on ? "translate-x-5" : "translate-x-0"}`} />
          </button>
        </div>
        {info && info.recent.length ? (
          <div className="space-y-2">
            <p className="text-sm font-medium text-stone-900">Recent splits</p>
            {info.recent.map((p) => (
              <div key={p.parent_lead_id} className="rounded-md border border-stone-200 px-3 py-2 text-sm">
                <a href={link(p.parent_lead_id)} target="_blank" rel="noreferrer" className="font-medium text-teal-900">
                  Lead {p.parent_lead_id}
                </a>
                <div className="mt-1 flex flex-wrap gap-2">
                  {p.leads.map((l, i) =>
                    l.lead_id ? (
                      <a key={i} href={link(l.lead_id)} target="_blank" rel="noreferrer"
                        className="rounded bg-stone-100 px-2 py-0.5 text-xs text-teal-900 hover:bg-stone-200">
                        Cross-sell · {l.course}{l.triggered ? "" : " (not triggered yet)"}
                      </a>
                    ) : (
                      <span key={i} className="rounded bg-amber-50 px-2 py-0.5 text-xs text-amber-900">
                        {l.course} (not made yet)
                      </span>
                    )
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

type AmUpdates = { timeline_note: boolean; todo: boolean };

const POS_MODES = [
  { value: "off", label: "Off", help: "No check. The desk employee only uploads the slip." },
  { value: "warn", label: "Warn only", help: "Paymob is checked and the result is shown and saved, but the employee can always confirm." },
  { value: "block", label: "Block", help: "The employee can confirm only when Paymob confirms the payment was received." },
];

function PosVerificationCard() {
  const [mode, setMode] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    api<{ pos_verification_mode: string }>("/api/staff/admin/overview")
      .then((d) => setMode(d.pos_verification_mode))
      .catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, []);

  async function choose(next: string) {
    if (next === mode) return;
    setBusy(true);
    setError("");
    try {
      const res = await api<{ pos_verification_mode: string }>("/api/staff/admin/pos-verification", {
        method: "PUT",
        body: JSON.stringify({ mode: next }),
      });
      setMode(res.pos_verification_mode);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not change");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>POS payment check (Paymob)</CardTitle>
        <CardDescription>
          At the cash desk, an employee who takes a card-machine payment types the transaction number from
          the slip. The system asks Paymob if that payment was received, for the right amount, and not
          used before. Start with &quot;Warn only&quot;, look at real results for a few days, then decide if you want
          &quot;Block&quot;.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {error ? <p className="text-sm text-red-700">{error}</p> : null}
        <div className="flex flex-wrap gap-2">
          {POS_MODES.map((m) => (
            <Button
              key={m.value}
              size="sm"
              disabled={busy || mode === null}
              variant={mode === m.value ? "default" : "outline"}
              onClick={() => choose(m.value)}
            >
              {m.label}
            </Button>
          ))}
        </div>
        <p className="text-sm text-stone-600">
          {POS_MODES.find((m) => m.value === mode)?.help ?? "Loading..."}
        </p>
      </CardContent>
    </Card>
  );
}

function AmUpdatesCard() {
  const [info, setInfo] = useState<AmUpdates | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    api<AmUpdates>("/api/staff/admin/am-updates")
      .then(setInfo)
      .catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, []);

  async function save(change: Partial<AmUpdates>) {
    setBusy(true);
    setError("");
    const previous = info;
    setInfo((d) => (d ? { ...d, ...change } : d));
    try {
      setInfo(
        await api<AmUpdates>("/api/staff/admin/am-updates", {
          method: "PUT",
          body: JSON.stringify(change),
        })
      );
    } catch (err) {
      setInfo(previous);
      setError(err instanceof Error ? err.message : "Could not save");
    } finally {
      setBusy(false);
    }
  }

  const rows: { key: keyof AmUpdates; title: string; text: string }[] = [
    {
      key: "timeline_note",
      title: "Timeline note on the AM card",
      text: "A 'New purchase' entry with the courses, amount paid of the total, and links to the lead and its Sales cards.",
    },
    {
      key: "todo",
      title: "To-do for the account manager",
      text: "A follow-up task, due the next day, for the AM card's owner.",
    },
  ];

  return (
    <Card>
      <CardHeader>
        <CardTitle>AM card when a student buys again</CardTitle>
        <CardDescription>
          After a paid sale reaches Deal Won, if the student already had an AM card, the app adds these
          to that card. New students are skipped (their AM card is made by the sale itself).
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error ? <p className="text-sm text-red-700">{error}</p> : null}
        {rows.map((row) => {
          const on = Boolean(info?.[row.key]);
          return (
            <div key={row.key} className="flex items-center justify-between gap-4">
              <div>
                <p className="text-sm font-medium text-stone-900">
                  {row.title}: {info ? (on ? "On" : "Off") : "Loading..."}
                </p>
                <p className="text-sm text-stone-600">{row.text}</p>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={on}
                aria-label={row.title}
                disabled={busy || !info}
                onClick={() => save({ [row.key]: !on })}
                className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
                  on ? "bg-teal-800" : "bg-stone-300"
                }`}
              >
                <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${on ? "translate-x-5" : "translate-x-0"}`} />
              </button>
            </div>
          );
        })}
      </CardContent>
    </Card>
  );
}

function ApprovalNotifyCard() {
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    api<{ enabled: boolean }>("/api/staff/admin/approval-notify")
      .then((res) => setEnabled(res.enabled))
      .catch((err) => setError(err instanceof Error ? err.message : "Could not load"));
  }, []);

  async function toggle(next: boolean) {
    setBusy(true);
    setError("");
    const previous = enabled;
    setEnabled(next);
    try {
      const res = await api<{ enabled: boolean }>("/api/staff/admin/approval-notify", {
        method: "PUT",
        body: JSON.stringify({ enabled: next }),
      });
      setEnabled(res.enabled);
    } catch (err) {
      setEnabled(previous);
      setError(err instanceof Error ? err.message : "Could not save");
    } finally {
      setBusy(false);
    }
  }

  const on = Boolean(enabled);

  return (
    <Card>
      <CardHeader>
        <CardTitle>Tell the sales agent when the manager approves</CardTitle>
        <CardDescription>
          When a manager approves a price or instalment request, the lead&apos;s responsible person
          gets a Bitrix notification and an email with the lead and the approved total.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error ? <p className="text-sm text-red-700">{error}</p> : null}
        <div className="flex items-center justify-between gap-4">
          <p className="text-sm font-medium text-stone-900">
            Approval notice: {enabled === null ? "Loading..." : on ? "On" : "Off"}
          </p>
          <button
            type="button"
            role="switch"
            aria-checked={on}
            aria-label="Tell the sales agent when the manager approves"
            disabled={busy || enabled === null}
            onClick={() => toggle(!on)}
            className={`inline-flex h-6 w-11 shrink-0 items-center rounded-full p-0.5 transition-colors duration-200 disabled:opacity-50 ${
              on ? "bg-teal-800" : "bg-stone-300"
            }`}
          >
            <span className={`block h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200 ${on ? "translate-x-5" : "translate-x-0"}`} />
          </button>
        </div>
      </CardContent>
    </Card>
  );
}

export default function AdminSettingsPage() {
  return <RequireAuth role="admin">{() => <SettingsPage />}</RequireAuth>;
}
