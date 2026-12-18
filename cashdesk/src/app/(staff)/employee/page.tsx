"use client";

import { useCallback, useEffect, useId, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { CheckCircle2, HandCoins, PiggyBank, Wallet, X } from "lucide-react";
import { api } from "@/lib/api";
import { SkeletonBlock } from "@/components/skeleton";
import { useToast } from "@/components/toast";
import { useProof } from "@/lib/use-proof";
import { money } from "@/lib/utils";
import { RequireAuth } from "@/components/require-auth";
import { PageHeader } from "@/components/page-header";
import { StatCard } from "@/components/stat-card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CollectorsTable, type CollectorRow } from "@/components/collectors-table";

type Collection = {
  id: number;
  bitrix_lead_id: number;
  installment_number: number;
  course_title: string | null;
  customer_name: string | null;
  customer_email: string | null;
  customer_phone: string | null;
  due_amount: string;
  collected_amount?: string;
  currency: string;
  status: string;
  claimed_by_id: number | null;
  collected_at?: string | null;
  course_total: string;
  amount_paid: string;
  remaining_balance: string;
  has_proof?: boolean;
  proof_url?: string | null;
  proof_original_name?: string | null;
  proof_content_type?: string | null;
  details_ready?: boolean;
  details_ready_at?: string | null;
  collect_method?: "cash" | "pos" | string | null;
  pos_transaction_id?: string | null;
  pos_check_status?: string | null;
  pos_check_note?: string | null;
};

type PosCheck = { mode: string; status: string; ok: boolean; message: string; amount: string | null };

type CollectMethod = "cash" | "pos";

type Summary = {
  on_hand: string;
  deposited: string;
  left_to_deposit: string;
  collected: string;
  pos_collected?: string;
  cash_count?: number;
  pos_count?: number;
  currency: string;
};

type TabKey = "open" | "claimed" | "collected";

function DetailRow({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="grid grid-cols-[5.75rem_minmax(0,1fr)] gap-x-3 gap-y-1 border-b border-stone-200/70 py-2 last:border-b-0 sm:grid-cols-[7.5rem_minmax(0,1fr)]">
      <dt className="text-[11px] font-medium uppercase tracking-wide text-stone-500">{label}</dt>
      <dd className="min-w-0 break-words text-sm text-stone-900">{value || "-"}</dd>
    </div>
  );
}

function CollectionDetailModal({
  row,
  busy,
  error,
  proofFile,
  collectMethod,
  posId,
  onPosIdChange,
  onCollectMethodChange,
  onProofChange,
  onClose,
  onClaim,
  onCollect,
}: {
  row: Collection;
  busy: boolean;
  error: string;
  proofFile: File | null;
  collectMethod: CollectMethod;
  posId: string;
  onPosIdChange: (value: string) => void;
  onCollectMethodChange: (method: CollectMethod) => void;
  onProofChange: (file: File | null) => void;
  onClose: () => void;
  onClaim: () => void;
  onCollect: () => void;
}) {
  const titleId = useId();
  const [mounted, setMounted] = useState(false);
  const [posCheck, setPosCheck] = useState<PosCheck | null>(null);
  const [checking, setChecking] = useState(false);
  const isCollected = row.status === "collected";
  const savedProof = useProof(
    isCollected && row.has_proof ? row.proof_url : null,
    row.proof_content_type
  );

  useEffect(() => {
    setMounted(true);
    const prevOverflow = document.body.style.overflow;
    const prevPadding = document.body.style.paddingRight;
    const scrollbar = window.innerWidth - document.documentElement.clientWidth;
    document.body.style.overflow = "hidden";
    if (scrollbar > 0) document.body.style.paddingRight = `${scrollbar}px`;

    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = prevOverflow;
      document.body.style.paddingRight = prevPadding;
      document.removeEventListener("keydown", onKey);
    };
  }, [onClose]);

  async function verifyPos() {
    setChecking(true);
    setPosCheck(null);
    try {
      setPosCheck(
        await api<PosCheck>(`/api/staff/cash/${row.id}/verify-pos`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ transaction_id: posId.trim() }),
        })
      );
    } catch (err) {
      setPosCheck({
        mode: "warn",
        status: "unavailable",
        ok: false,
        message: err instanceof Error ? err.message : "Could not check right now.",
        amount: null,
      });
    } finally {
      setChecking(false);
    }
  }

  if (!mounted) return null;

  const isOpen = row.status === "open";
  const isClaimed = row.status === "claimed";
  const detailsReady = Boolean(row.details_ready);
  const recordedMethod = (row.collect_method || "cash") as CollectMethod;
  const activeMethod = isCollected ? recordedMethod : collectMethod;
  const isPos = activeMethod === "pos";

  return createPortal(
    <div className="txn-modal" role="presentation">
      <button
        type="button"
        className="txn-modal-backdrop"
        aria-label="Close details"
        onClick={onClose}
      />
      <div
        className="txn-modal-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(event) => event.stopPropagation()}
      >
        <header className="txn-modal-header">
          <div className="min-w-0 pr-2">
            <p className="text-xs font-medium uppercase tracking-[0.14em] text-teal-800/70">
              Cash collection
            </p>
            <h2
              id={titleId}
              className="mt-1 truncate text-xl font-semibold tracking-tight text-stone-900"
            >
              {row.customer_name || "Customer"}
            </h2>
            <p className="mt-1 text-sm text-stone-500">
              Lead #{row.bitrix_lead_id} · {row.course_title || "No course title"}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="shrink-0 rounded-lg border border-stone-200 bg-white/80 p-2 text-stone-600 transition hover:bg-white hover:text-stone-900"
            aria-label="Close"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="txn-modal-body">
          <section className="txn-modal-panel">
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <Badge
                variant={
                  isCollected ? "success" : isClaimed ? "warning" : "muted"
                }
              >
                {row.status}
              </Badge>
              {isCollected ? (
                <Badge variant={recordedMethod === "pos" ? "online" : "cash"}>
                  {recordedMethod === "pos" ? "POS machine" : "Cash"}
                </Badge>
              ) : null}
              {detailsReady ? (
                <Badge variant="success">Form fill complete</Badge>
              ) : (
                <Badge variant="warning">Form fill incomplete</Badge>
              )}
              {row.has_proof ? <Badge variant="cash">Photo on file</Badge> : null}
            </div>
            {!detailsReady && !isCollected ? (
              <p className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900">
                Form fill incomplete — required on the first cash payment only. The
                customer must open the email link, enter name / email / phone, and accept
                Terms. Later installments reuse those details automatically.
              </p>
            ) : null}
            <dl>
              <DetailRow
                label="Form fill"
                value={
                  detailsReady ? (
                    <span className="font-medium text-emerald-800">Completed</span>
                  ) : (
                    <span className="font-medium text-amber-800">Incomplete</span>
                  )
                }
              />
              <DetailRow label="Installment" value={`I${row.installment_number}`} />
              <DetailRow
                label={isCollected ? "Collected" : "Due"}
                value={money(
                  isCollected ? row.collected_amount || row.due_amount : row.due_amount,
                  row.currency
                )}
              />
              <DetailRow label="Course total" value={money(row.course_total, row.currency)} />
              <DetailRow label="Amount paid" value={money(row.amount_paid, row.currency)} />
              <DetailRow label="Remaining" value={money(row.remaining_balance, row.currency)} />
              <DetailRow label="Phone" value={row.customer_phone || "-"} />
              <DetailRow label="Email" value={row.customer_email || "-"} />
              {isCollected ? (
                <DetailRow
                  label="Collected at"
                  value={
                    row.collected_at ? new Date(row.collected_at).toLocaleString() : " - "
                  }
                />
              ) : null}
            </dl>
          </section>

          {isClaimed && detailsReady ? (
            <section className="txn-modal-panel">
              <h3 className="text-sm font-semibold text-stone-900">Payment method</h3>
              <p className="mt-1 text-sm leading-relaxed text-stone-600">
                Choose how the customer is paying at the desk. Cash adds to your on-hand
                balance. POS does not — only upload the machine slip.
              </p>
              <div className="mt-3 grid gap-2 sm:grid-cols-2">
                <button
                  type="button"
                  onClick={() => onCollectMethodChange("cash")}
                  className={`rounded-lg border px-3 py-3 text-left transition ${
                    collectMethod === "cash"
                      ? "border-teal-700 bg-teal-50 ring-2 ring-teal-700/30"
                      : "border-stone-200 bg-white hover:border-stone-300"
                  }`}
                >
                  <p className="text-sm font-semibold text-stone-900">Cash</p>
                  <p className="mt-1 text-xs leading-relaxed text-stone-600">
                    Collect notes/coins and add them to your cash in hand.
                  </p>
                </button>
                <button
                  type="button"
                  onClick={() => onCollectMethodChange("pos")}
                  className={`rounded-lg border px-3 py-3 text-left transition ${
                    collectMethod === "pos"
                      ? "border-teal-700 bg-teal-50 ring-2 ring-teal-700/30"
                      : "border-stone-200 bg-white hover:border-stone-300"
                  }`}
                >
                  <p className="text-sm font-semibold text-stone-900">POS machine</p>
                  <p className="mt-1 text-xs leading-relaxed text-stone-600">
                    Card/terminal payment — does not add to cash in hand.
                  </p>
                </button>
              </div>
            </section>
          ) : null}

          {isClaimed && detailsReady ? (
            <section className="txn-modal-panel">
              <h3 className="text-sm font-semibold text-stone-900">
                {isPos ? "POS payment proof" : "Cash collection photo"}
              </h3>
              <p className="mt-1 text-sm leading-relaxed text-stone-600">
                {isPos
                  ? "Upload a clear photo or screenshot of the POS slip / successful payment screen."
                  : "Upload a handover screenshot or photo before confirming cash received."}
              </p>
              <label className="mt-3 block space-y-1.5">
                <span className="sr-only">
                  {isPos ? "POS payment proof" : "Collection photo"}
                </span>
                <input
                  type="file"
                  accept="image/jpeg,image/png,image/webp,application/pdf"
                  className="block w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-sm file:mr-3 file:rounded-md file:border-0 file:bg-teal-800 file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-white"
                  onChange={(e) => onProofChange(e.target.files?.[0] || null)}
                />
                <span className="text-xs text-stone-500">
                  {proofFile
                    ? proofFile.name
                    : "JPG, PNG, WEBP, or PDF - max 8MB. Required before confirming."}
                </span>
              </label>
            </section>
          ) : null}

          {isClaimed && detailsReady && isPos ? (
            <section className="txn-modal-panel">
              <h3 className="text-sm font-semibold text-stone-900">POS transaction number</h3>
              <p className="mt-1 text-sm leading-relaxed text-stone-600">
                Type the transaction number printed on the POS slip. We ask Paymob whether this
                payment was really received.
              </p>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <input
                  inputMode="numeric"
                  value={posId}
                  onChange={(e) => {
                    onPosIdChange(e.target.value.replace(/[^0-9]/g, ""));
                    setPosCheck(null);
                  }}
                  placeholder="Transaction number"
                  className="h-10 w-56 rounded-lg border border-stone-300 bg-white px-3 text-sm"
                />
                <Button
                  variant="outline"
                  loading={checking}
                  disabled={!posId.trim()}
                  onClick={verifyPos}
                >
                  Check with Paymob
                </Button>
              </div>
              {posCheck && posCheck.status !== "off" ? (
                <p
                  className={`mt-3 rounded-lg border px-3 py-2 text-sm ${
                    posCheck.ok
                      ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                      : "border-amber-200 bg-amber-50 text-amber-900"
                  }`}
                  role="status"
                >
                  {posCheck.ok ? "Received. " : "Not confirmed. "}
                  {posCheck.message}
                  {!posCheck.ok && posCheck.mode === "block"
                    ? " You cannot confirm this payment until it is confirmed."
                    : null}
                </p>
              ) : null}
            </section>
          ) : null}

          {isCollected && recordedMethod === "pos" && row.pos_transaction_id ? (
            <section className="txn-modal-panel">
              <h3 className="text-sm font-semibold text-stone-900">POS transaction</h3>
              <dl>
                <DetailRow label="Number" value={row.pos_transaction_id} />
                <DetailRow
                  label="Paymob"
                  value={
                    row.pos_check_status === "verified" ? (
                      <span className="font-medium text-emerald-800">Confirmed received</span>
                    ) : (
                      <span className="font-medium text-amber-800">
                        {row.pos_check_note || "Not confirmed"}
                      </span>
                    )
                  }
                />
              </dl>
            </section>
          ) : null}

          {isCollected && row.has_proof ? (
            <section className="txn-modal-panel">
              <h3 className="text-sm font-semibold text-stone-900">Proof on file</h3>
              <p className="mt-1 text-xs text-stone-500">
                {row.proof_original_name || "Attached photo"}
              </p>
              {savedProof.loading ? (
                <p className="mt-3 text-sm text-stone-500">Loading photo…</p>
              ) : savedProof.error ? (
                <p className="mt-3 text-sm text-red-700">{savedProof.error}</p>
              ) : savedProof.url && savedProof.isPdf ? (
                <a
                  className="mt-3 inline-block text-sm font-medium text-teal-800 underline"
                  href={savedProof.url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Open proof file
                </a>
              ) : savedProof.url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img
                  src={savedProof.url}
                  alt="Collection proof"
                  className="mt-3 max-h-56 w-full rounded-lg border border-stone-200 object-contain bg-stone-50"
                />
              ) : null}
            </section>
          ) : null}
        </div>

        <footer className="txn-modal-footer">
          {error ? (
            <p className="w-full text-sm text-red-700" role="alert">
              {error}
            </p>
          ) : null}
          <Button variant="outline" onClick={onClose} className="min-w-[6.5rem]">
            Close
          </Button>
          {isOpen ? (
            <Button
              loading={busy}
              disabled={!detailsReady}
              onClick={onClaim}
              className="min-w-[10rem]"
            >
              {busy
                ? "Claiming..."
                : detailsReady
                  ? "Claim this collection"
                  : "Form fill incomplete"}
            </Button>
          ) : null}
          {isClaimed ? (
            <Button
              loading={busy}
              disabled={!proofFile || !detailsReady}
              onClick={onCollect}
              className="min-w-[10rem]"
            >
              {busy
                ? "Uploading proof..."
                : !detailsReady
                  ? "Form fill incomplete"
                  : isPos
                    ? "Confirm POS payment"
                    : "Confirm cash received"}
            </Button>
          ) : null}
        </footer>
      </div>
    </div>,
    document.body
  );
}

function CollectionCard({
  row,
  accent,
  onOpen,
}: {
  row: Collection;
  accent?: "amber" | "teal";
  onOpen: () => void;
}) {
  return (
    <Card
      className={`cursor-pointer transition hover:border-teal-300/80 hover:shadow-sm ${
        accent === "amber"
          ? "border-amber-200/80 bg-amber-50/30"
          : accent === "teal"
            ? "border-teal-200/80 bg-teal-50/20"
            : ""
      }`}
      onClick={onOpen}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onOpen();
        }
      }}
    >
      <CardHeader>
        <div className="flex items-start justify-between gap-3">
          <div>
            <CardTitle className="text-lg">{row.customer_name || "Customer"}</CardTitle>
            <CardDescription>
              Lead #{row.bitrix_lead_id} · {row.course_title || "Course"}
            </CardDescription>
          </div>
          <div className="flex flex-col items-end gap-1">
            <Badge
              variant={
                row.status === "collected"
                  ? "success"
                  : row.status === "claimed"
                    ? "warning"
                    : "muted"
              }
            >
              {row.status}
            </Badge>
            {row.status === "collected" ? (
              <Badge variant={row.collect_method === "pos" ? "online" : "cash"}>
                {row.collect_method === "pos" ? "POS" : "Cash"}
              </Badge>
            ) : null}
          </div>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {row.status !== "collected" ? (
          <div
            className={`rounded-lg border px-3 py-2 text-sm ${
              row.details_ready
                ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                : "border-amber-200 bg-amber-50 text-amber-950"
            }`}
          >
            <p className="text-[11px] font-medium uppercase tracking-wide opacity-80">
              Form fill
            </p>
            <p className="mt-0.5 font-semibold">
              {row.details_ready ? "Completed" : "Incomplete"}
            </p>
            {!row.details_ready ? (
              <p className="mt-1 text-xs leading-relaxed opacity-90">
                Customer has not finished the details link yet. Claim and collect stay
                locked until they fill name, email, phone and accept Terms.
              </p>
            ) : null}
          </div>
        ) : null}
        <div className="grid grid-cols-2 gap-3 text-sm">
          <div>
            <p className="text-stone-500">Installment</p>
            <p className="font-medium">I{row.installment_number}</p>
          </div>
          <div>
            <p className="text-stone-500">
              {row.status === "collected" ? "Collected" : "Amount due"}
            </p>
            <p className="font-semibold text-teal-900">
              {money(
                row.status === "collected"
                  ? row.collected_amount || row.due_amount
                  : row.due_amount,
                row.currency
              )}
            </p>
          </div>
        </div>
        <p className="text-xs text-stone-500">Tap to open details</p>
      </CardContent>
    </Card>
  );
}

function EmployeeDesk({ userId }: { userId: number }) {
  const [items, setItems] = useState<Collection[]>([]);
  const [collectedItems, setCollectedItems] = useState<Collection[]>([]);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [tab, setTab] = useState<TabKey>("open");
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [selected, setSelected] = useState<Collection | null>(null);
  const [proofFile, setProofFile] = useState<File | null>(null);
  const [collectMethod, setCollectMethod] = useState<CollectMethod>("cash");
  const [posId, setPosId] = useState("");
  const [loading, setLoading] = useState(true);
  const [collectors, setCollectors] = useState<CollectorRow[]>([]);

  const refresh = useCallback(async () => {
    try {
      const [queue, collected, bal, who] = await Promise.all([
        api<{ items: Collection[] }>("/api/staff/cash/queue"),
        api<{ items: Collection[] }>("/api/staff/cash/collected?limit=50"),
        api<Summary>("/api/staff/cash/my-summary"),
        api<{ items: CollectorRow[] }>("/api/staff/cash/collectors"),
      ]);
      setItems(queue.items);
      setCollectedItems(collected.items);
      setSummary(bal);
      setCollectors(who.items);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh().catch((err) => setError(err.message));
  }, [refresh]);

  // Keep the open modal in sync with the latest list (status, proof, amounts).
  useEffect(() => {
    setSelected((current) => {
      if (!current) return current;
      const fresh =
        items.find((i) => i.id === current.id) ||
        collectedItems.find((i) => i.id === current.id);
      return fresh && fresh !== current ? fresh : current;
    });
  }, [items, collectedItems]);

  function openRow(row: Collection) {
    setSelected(row);
    setProofFile(null);
    setCollectMethod("cash");
    setPosId("");
    setError("");
    setSuccess("");
  }

  const toast = useToast();

  async function claim(id: number) {
    setBusyId(id);
    setError("");
    setSuccess("");
    try {
      // The claim reply already carries the updated row; no second queue fetch needed.
      const updated = await api<Collection>(`/api/staff/cash/${id}/claim`, { method: "POST" });
      setSuccess("Case claimed. Choose Cash or POS, upload proof, then confirm.");
      setSelected(updated);
      setCollectMethod("cash");
      setTab("claimed");
      // Show the claim at once; the lists catch up in the background.
      setItems((list) => list.map((item) => (item.id === id ? { ...item, ...updated } : item)));
      void refresh().catch(() => undefined);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Claim failed");
    } finally {
      setBusyId(null);
    }
  }

  async function collect(id: number) {
    if (!proofFile) {
      setError(
        collectMethod === "pos"
          ? "Please attach the POS slip or payment screenshot before confirming."
          : "Please attach a photo or screenshot before confirming cash received."
      );
      return;
    }
    setBusyId(id);
    setError("");
    setSuccess("");
    try {
      const body = new FormData();
      body.append("proof", proofFile);
      body.append("collect_method", collectMethod);
      if (collectMethod === "pos") body.append("pos_transaction_id", posId.trim());
      const res = await api<{ job?: string | null }>(`/api/staff/cash/${id}/collect`, {
        method: "POST",
        body,
      });
      const posPayment = collectMethod === "pos";
      setProofFile(null);
      setCollectMethod("cash");
      setPosId("");
      setSelected(null);
      setTab("collected");
      // Take it off the open list immediately, then let the lists catch up.
      setItems((list) => list.filter((item) => item.id !== id));
      void refresh().catch(() => undefined);
      toast.trackJob(res.job, {
        runningTitle: posPayment
          ? "POS payment saved. Sending the invoice and updating Bitrix..."
          : "Cash saved. Sending the invoice and updating Bitrix...",
        runningDetail: "You can keep working. This takes a few seconds.",
        doneTitle: posPayment
          ? "POS payment recorded. Invoice sent and Bitrix updated."
          : "Cash recorded. Invoice sent and Bitrix updated.",
        onFinished: () => void refresh().catch(() => undefined),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Collect failed");
    } finally {
      setBusyId(null);
    }
  }

  const open = items.filter((i) => i.status === "open");
  const mine = items.filter((i) => i.status === "claimed" && i.claimed_by_id === userId);

  const tabs: { key: TabKey; label: string; count: number }[] = [
    { key: "open", label: "Open", count: open.length },
    { key: "claimed", label: "Claimed", count: mine.length },
    { key: "collected", label: "Collected", count: collectedItems.length },
  ];

  const list =
    tab === "open" ? open : tab === "claimed" ? mine : collectedItems;

  return (
    <div className="flex flex-col gap-8">
      <PageHeader
        title="Collections"
        description="Cases appear when Bitrix is cash. At the desk choose Cash (adds to on hand) or POS machine (proof only, no on hand)."
      />

      {/* On a phone the cases come first; the totals sit below them. */}
      <div className="order-3 grid grid-cols-2 gap-3 sm:gap-4 md:order-none xl:grid-cols-3">
        <StatCard
          label="Cash you collected"
          value={money(summary?.collected, summary?.currency)}
          hint={`${summary?.cash_count ?? 0} cash cases`}
          icon={HandCoins}
          accent="teal"
        />
        <StatCard
          label="POS you collected"
          value={money(summary?.pos_collected, summary?.currency)}
          hint={`${summary?.pos_count ?? 0} card-machine cases`}
          icon={PiggyBank}
          accent="sky"
        />
        <StatCard label="Cash in hand" value={money(summary?.on_hand, summary?.currency)} hint="Cash not yet deposited" icon={Wallet} accent="amber" />
        <StatCard label="Deposited" value={money(summary?.deposited, summary?.currency)} icon={PiggyBank} accent="stone" />
        <StatCard label="Left to deposit" value={money(summary?.left_to_deposit, summary?.currency)} icon={Wallet} accent="stone" />
      </div>

      <div className="order-4 md:order-none">
        <CollectorsTable rows={collectors} highlightId={userId} />
      </div>

      {error ? <p className="order-1 text-sm text-red-700 md:order-none">{error}</p> : null}
      {success ? (
        <p className="order-1 flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
          <CheckCircle2 className="h-4 w-4 shrink-0" />
          {success}
        </p>
      ) : null}

      <div className="order-2 flex flex-wrap gap-2 md:order-none">
        {tabs.map((t) => (
          <button
            key={t.key}
            type="button"
            onClick={() => setTab(t.key)}
            className={`rounded-full px-4 py-1.5 text-sm font-medium transition ${
              tab === t.key
                ? "bg-teal-900 text-white"
                : "bg-stone-100 text-stone-600 hover:bg-stone-200"
            }`}
          >
            {t.label}
            <span className="ml-1.5 opacity-70">{t.count}</span>
          </button>
        ))}
      </div>

      <section className="order-2 space-y-3 md:order-none">
        {list.length === 0 ? (
          <Card>
            <CardContent className="py-10 text-center text-stone-500">
              {loading ? (
                <SkeletonBlock lines={4} />
              ) : tab === "open" ? (
                "No open cash cases right now"
              ) : tab === "claimed" ? (
                "No claimed cases - claim one from Open"
              ) : (
                "No collected cases yet"
              )}
            </CardContent>
          </Card>
        ) : (
          <div className="grid gap-4 lg:grid-cols-2">
            {list.map((row) => (
              <CollectionCard
                key={row.id}
                row={row}
                accent={
                  row.status === "claimed"
                    ? "amber"
                    : row.status === "collected"
                      ? "teal"
                      : undefined
                }
                onOpen={() => openRow(row)}
              />
            ))}
          </div>
        )}
      </section>

      {selected ? (
        <CollectionDetailModal
          row={selected}
          busy={busyId === selected.id}
          error={error}
          proofFile={proofFile}
          collectMethod={collectMethod}
          posId={posId}
          onPosIdChange={setPosId}
          onCollectMethodChange={setCollectMethod}
          onProofChange={setProofFile}
          onClose={() => {
            setSelected(null);
            setProofFile(null);
            setCollectMethod("cash");
          }}
          onClaim={() => claim(selected.id)}
          onCollect={() => collect(selected.id)}
        />
      ) : null}
    </div>
  );
}

export default function EmployeePage() {
  return (
    <RequireAuth>
      {(user) => <EmployeeDesk userId={user.id} />}
    </RequireAuth>
  );
}
