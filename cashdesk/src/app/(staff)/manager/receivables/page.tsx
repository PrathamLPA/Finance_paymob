"use client";

import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, CalendarClock, CheckCircle2, Coins } from "lucide-react";
import { api } from "@/lib/api";
import { SkeletonBlock } from "@/components/skeleton";
import { rangeForPeriod, toDateInputValue, type DatePeriod } from "@/lib/date-range";
import { downloadExcelSheet } from "@/lib/excel-export";
import { useDebounced } from "@/lib/use-debounced";
import { money } from "@/lib/utils";
import { RequireAuth } from "@/components/require-auth";
import { PageHeader } from "@/components/page-header";
import { ListFilterBar } from "@/components/list-filter-bar";
import { StatCard } from "@/components/stat-card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";

type Status = "all" | "overdue" | "due_soon" | "on_track" | "unscheduled" | "paid";

type Installment = { number: number; amount: string; due_date: string; left: string; state: string };

type Row = {
  workflow_id: number;
  bitrix_lead_id: number;
  customer_name: string;
  customer_email: string;
  customer_phone: string;
  course_title: string;
  currency: string;
  total: string;
  paid: string;
  left: string;
  status: Exclude<Status, "all">;
  next_due_date: string | null;
  next_due_amount: string | null;
  days_overdue: number;
  overdue_amount: string;
  installments: Installment[];
  payments: { transaction_id: string; amount: string; channel: string; paid_at: string | null }[];
};

type Result = {
  summary: {
    currency: string;
    total_left: string;
    overdue_amount: string;
    overdue_count: number;
    due_soon_count: number;
    due_soon_amount: string;
    paid_count: number;
    open_count: number;
  };
  counts: Record<Status, number>;
  items: Row[];
  as_of: string;
};

const STATUS_BUTTONS: { value: Status; label: string }[] = [
  { value: "all", label: "All" },
  { value: "overdue", label: "Overdue" },
  { value: "due_soon", label: "Due soon" },
  { value: "on_track", label: "On track" },
  { value: "paid", label: "Fully paid" },
  { value: "unscheduled", label: "No plan" },
];

const STATUS_LABEL: Record<string, string> = {
  overdue: "Overdue",
  due_soon: "Due soon",
  on_track: "On track",
  paid: "Fully paid",
  unscheduled: "No plan",
};

const SORT_OPTIONS = [
  { value: "days_overdue", label: "Days overdue" },
  { value: "left", label: "Amount left" },
  { value: "next_due", label: "Next due date" },
  { value: "total", label: "Order total" },
  { value: "customer_name", label: "Customer" },
];

function statusBadge(status: string) {
  const variant =
    status === "overdue" ? "danger" : status === "due_soon" ? "warning" : status === "paid" ? "success" : "muted";
  return <Badge variant={variant}>{STATUS_LABEL[status] || status}</Badge>;
}

function shortDate(value: string | null) {
  if (!value) return "-";
  return new Date(`${value}T00:00:00`).toLocaleDateString(undefined, {
    day: "2-digit",
    month: "short",
    year: "numeric",
  });
}

function ReceivablesPage() {
  const [data, setData] = useState<Result | null>(null);
  const [status, setStatus] = useState<Status>("all");
  const [q, setQ] = useState("");
  const [period, setPeriod] = useState<DatePeriod>("all");
  const [dateFrom, setDateFrom] = useState(() => toDateInputValue(new Date()));
  const [dateTo, setDateTo] = useState(() => toDateInputValue(new Date()));
  const [sortBy, setSortBy] = useState("days_overdue");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");
  const [openId, setOpenId] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const debouncedQ = useDebounced(q.trim(), 350);
  const requestSeq = useRef(0);

  // The dates filter the NEXT DUE date, not the day a payment was made.
  const activeRange = useMemo(
    () => rangeForPeriod(period, { dateFrom, dateTo }),
    [period, dateFrom, dateTo]
  );

  const refresh = useCallback(async () => {
    const seq = ++requestSeq.current;
    const params = new URLSearchParams({ status, sort_by: sortBy, sort_dir: sortDir });
    if (debouncedQ) params.set("q", debouncedQ);
    if (activeRange?.dateFrom) params.set("date_from", activeRange.dateFrom);
    if (activeRange?.dateTo) params.set("date_to", activeRange.dateTo);
    setLoading(true);
    try {
      const res = await api<Result>(`/api/staff/receivables?${params}`);
      if (seq !== requestSeq.current) return;
      setData(res);
      setError("");
    } catch (err) {
      if (seq !== requestSeq.current) return;
      setError(err instanceof Error ? err.message : "Could not load receivables");
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }, [status, debouncedQ, activeRange, sortBy, sortDir]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  function handlePeriodChange(next: DatePeriod) {
    setPeriod(next);
    if (next === "custom" && (!dateFrom || !dateTo)) {
      const today = toDateInputValue(new Date());
      setDateFrom(today);
      setDateTo(today);
    }
  }

  const items = data?.items ?? [];
  const s = data?.summary;
  const cur = s?.currency || "AED";

  function exportExcel() {
    downloadExcelSheet({
      filename: `receivables-${data?.as_of || "today"}`,
      sheetName: "Receivables",
      headers: [
        "Customer", "Email", "Phone", "Lead ID", "Course", "Status", "Order total", "Paid", "Left",
        "Overdue amount", "Days overdue", "Next due date", "Next due amount", "Installments", "Payments (transaction IDs)",
      ],
      rows: items.map((r) => [
        r.customer_name,
        r.customer_email,
        r.customer_phone,
        r.bitrix_lead_id,
        r.course_title,
        STATUS_LABEL[r.status] || r.status,
        r.total,
        r.paid,
        r.left,
        r.overdue_amount,
        r.days_overdue,
        r.next_due_date || "",
        r.next_due_amount || "",
        r.installments.map((i) => `I${i.number} ${i.amount} due ${i.due_date} (${i.state})`).join("; "),
        r.payments.map((p) => `${p.transaction_id} ${p.amount} ${p.channel}`).join("; "),
      ]),
    });
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Receivables"
        description="Who still owes money, who is overdue, and who has paid. One line per order. The dates filter the next due date."
      >
        <Input
          className="w-60"
          placeholder="Search name, email, course, transaction ID…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
      </PageHeader>

      <div className="grid grid-cols-2 gap-3 sm:gap-4 xl:grid-cols-4">
        <StatCard label="Still to collect" value={money(s?.total_left, cur)} hint={`${s?.open_count ?? 0} open orders`} icon={Coins} accent="stone" />
        <StatCard label="Overdue" value={money(s?.overdue_amount, cur)} hint={`${s?.overdue_count ?? 0} students`} icon={AlertTriangle} accent="amber" />
        <StatCard label="Due in 7 days" value={money(s?.due_soon_amount, cur)} hint={`${s?.due_soon_count ?? 0} students`} icon={CalendarClock} accent="sky" />
        <StatCard label="Fully paid" value={String(s?.paid_count ?? 0)} hint="orders with nothing left" icon={CheckCircle2} accent="teal" />
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[11px] font-medium uppercase tracking-wide text-stone-500">Status</span>
        {STATUS_BUTTONS.map((b) => (
          <Button
            key={b.value}
            size="sm"
            variant={status === b.value ? "default" : "outline"}
            onClick={() => setStatus(b.value)}
          >
            {b.label} ({data?.counts?.[b.value] ?? 0})
          </Button>
        ))}
      </div>

      <ListFilterBar
        period={period}
        onPeriodChange={handlePeriodChange}
        dateFrom={dateFrom}
        dateTo={dateTo}
        onDateFromChange={setDateFrom}
        onDateToChange={setDateTo}
        sortBy={sortBy}
        sortDir={sortDir}
        sortOptions={SORT_OPTIONS}
        onSortByChange={setSortBy}
        onSortDirChange={setSortDir}
        onExport={exportExcel}
        exportDisabled={items.length === 0}
        exportLabel={`Export Excel (${items.length})`}
      />

      {error ? <p className="text-sm text-red-700">{error}</p> : null}

      <Card>
        <CardContent className="px-0 pb-0 pt-0">
          {loading && !data ? (
            <div className="px-5">
              <SkeletonBlock lines={5} />
            </div>
          ) : (
            <Table>
              <THead>
                <TR>
                  <TH>Customer / course</TH>
                  <TH>Status</TH>
                  <TH>Total</TH>
                  <TH>Paid</TH>
                  <TH>Left</TH>
                  <TH>Next due</TH>
                </TR>
              </THead>
              <TBody>
                {items.length === 0 ? (
                  <TR>
                    <TD colSpan={6} className="py-8 text-center text-stone-500">
                      Nobody matches these filters
                    </TD>
                  </TR>
                ) : (
                  items.map((r) => (
                    <Fragment key={r.workflow_id}>
                      <TR
                        className="cursor-pointer hover:bg-stone-50"
                        onClick={() => setOpenId(openId === r.workflow_id ? null : r.workflow_id)}
                      >
                        <TD>
                          <div className="font-medium">{r.customer_name || `Lead ${r.bitrix_lead_id}`}</div>
                          <div className="text-xs text-stone-500">
                            {r.course_title || "No course title"} · Lead #{r.bitrix_lead_id}
                          </div>
                        </TD>
                        <TD>
                          <div className="flex flex-col items-start gap-1">
                            {statusBadge(r.status)}
                            {r.status === "overdue" ? (
                              <span className="text-xs text-red-700">
                                {r.days_overdue} day{r.days_overdue === 1 ? "" : "s"} late
                              </span>
                            ) : null}
                          </div>
                        </TD>
                        <TD>{money(r.total, r.currency)}</TD>
                        <TD>{money(r.paid, r.currency)}</TD>
                        <TD className="font-medium">{money(r.left, r.currency)}</TD>
                        <TD>
                          {r.next_due_date ? (
                            <>
                              <div>{shortDate(r.next_due_date)}</div>
                              <div className="text-xs text-stone-500">
                                {money(r.next_due_amount, r.currency)}
                              </div>
                            </>
                          ) : (
                            "-"
                          )}
                        </TD>
                      </TR>
                      {openId === r.workflow_id ? (
                        <TR>
                          <TD colSpan={6} className="bg-stone-50/70">
                            <div className="grid gap-4 py-2 sm:grid-cols-3">
                              <div className="space-y-1 text-sm">
                                <p className="text-[11px] font-medium uppercase tracking-wide text-stone-500">Contact</p>
                                <p>{r.customer_email || "-"}</p>
                                <p>{r.customer_phone || "-"}</p>
                              </div>
                              <div className="space-y-1 text-sm">
                                <p className="text-[11px] font-medium uppercase tracking-wide text-stone-500">Payments received</p>
                                {r.payments.length === 0 ? (
                                  <p className="text-stone-500">No payment yet.</p>
                                ) : (
                                  r.payments.map((p) => (
                                    <div key={p.transaction_id} className="flex flex-wrap items-center justify-between gap-2">
                                      <span className="font-mono text-xs">{p.transaction_id}</span>
                                      <span>
                                        {money(p.amount, r.currency)} · {p.channel === "pos" ? "POS" : p.channel}
                                        {p.paid_at ? ` · ${shortDate(p.paid_at.slice(0, 10))}` : ""}
                                      </span>
                                    </div>
                                  ))
                                )}
                              </div>
                              <div className="space-y-1 text-sm">
                                <p className="text-[11px] font-medium uppercase tracking-wide text-stone-500">Installments</p>
                                {r.installments.length === 0 ? (
                                  <p className="text-stone-500">No installment plan is saved for this order.</p>
                                ) : (
                                  r.installments.map((i) => (
                                    <div key={i.number} className="flex items-center justify-between gap-3">
                                      <span>
                                        I{i.number} · {money(i.amount, r.currency)} · due {shortDate(i.due_date)}
                                      </span>
                                      <Badge
                                        variant={
                                          i.state === "paid" ? "success" : i.state === "overdue" ? "danger" : i.state === "due_soon" ? "warning" : "muted"
                                        }
                                      >
                                        {i.state === "paid" ? "Paid" : i.state === "overdue" ? `Overdue · ${money(i.left, r.currency)} left` : i.state === "due_soon" ? "Due soon" : "Upcoming"}
                                      </Badge>
                                    </div>
                                  ))
                                )}
                              </div>
                            </div>
                          </TD>
                        </TR>
                      ) : null}
                    </Fragment>
                  ))
                )}
              </TBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

export default function ManagerReceivablesPage() {
  return <RequireAuth role="manager">{() => <ReceivablesPage />}</RequireAuth>;
}
