"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  ArrowLeftRight,
  Banknote,
  ClipboardList,
  FileText,
  Hourglass,
  LayoutDashboard,
  Link2,
  List,
  LogOut,
  Receipt,
  Settings,
  ShieldCheck,
  Users,
  Wallet,
} from "lucide-react";
import { api, setToken, type StaffUser } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

type NavItem = {
  href: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  /** Heading shown above this link on the desktop sidebar (until the next heading). */
  section?: string;
};

export function AppShell({
  user,
  children,
}: {
  user: StaffUser;
  children: React.ReactNode;
}) {
  const pathname = usePathname();
  const router = useRouter();
  const [dataMode, setDataMode] = useState<"test" | "live" | undefined>(user.data_mode);
  // Re-read on every page change so the banner follows the admin's switch.
  useEffect(() => {
    api<StaffUser>("/api/staff/me")
      .then((me) => setDataMode(me.data_mode))
      .catch(() => {
        /* the banner is informational */
      });
  }, [pathname]);
  const isAdmin = user.role === "admin";
  const isManager = user.role === "manager" || isAdmin;

  const adminLinks: NavItem[] = [
    { href: "/admin", label: "Control", icon: LayoutDashboard, section: "Overview" },
    { href: "/manager", label: "Manager", icon: ClipboardList },
    { href: "/employee", label: "Collections", icon: Banknote },
    { href: "/admin/verification", label: "Finance check", icon: ShieldCheck, section: "Money" },
    { href: "/admin/payment-links", label: "Payment links", icon: Link2 },
    { href: "/admin/transactions", label: "Transactions", icon: ArrowLeftRight },
    { href: "/manager/receivables", label: "Receivables", icon: Hourglass },
    { href: "/manager/cash-queue", label: "Cash queue", icon: Banknote },
    { href: "/collected", label: "Collected from", icon: List },
    { href: "/manager/bank-transfers", label: "Bank transfers", icon: Receipt },
    { href: "/manager/deposits", label: "Deposits", icon: Wallet },
    { href: "/admin/people", label: "People", icon: Users, section: "Developer" },
    { href: "/admin/terms", label: "Terms & policy", icon: FileText },
    { href: "/admin/settings", label: "Settings", icon: Settings },
  ];

  const managerLinks: NavItem[] = [
    { href: "/manager", label: "Overview", icon: LayoutDashboard },
    { href: "/manager/transactions", label: "Transactions", icon: ArrowLeftRight },
    { href: "/manager/receivables", label: "Receivables", icon: Hourglass },
    { href: "/manager/cash-queue", label: "Cash queue", icon: Banknote },
    { href: "/collected", label: "Collected from", icon: List },
    { href: "/manager/bank-transfers", label: "Bank transfers", icon: Receipt },
    { href: "/manager/deposits", label: "Deposits", icon: Wallet },
    { href: "/manager/employees", label: "Employees", icon: Users },
    { href: "/admin/verification", label: "Finance check", icon: ShieldCheck },
  ];

  const employeeLinks: NavItem[] = [
    { href: "/employee", label: "Collections", icon: Banknote },
    { href: "/collected", label: "Collected from", icon: List },
    { href: "/employee/deposits", label: "Deposits", icon: Receipt },
  ];

  const links = isAdmin ? adminLinks : isManager ? managerLinks : employeeLinks;

  // The app serves trailing-slash URLs ("/employee/"), so compare without the slash.
  const here = (pathname || "").replace(/\/+$/, "") || "/";

  function isActive(href: string) {
    if (href === "/manager" || href === "/employee" || href === "/admin") return here === href;
    return here === href || here.startsWith(`${href}/`);
  }

  useEffect(() => {
    // On a phone the menu scrolls sideways; keep the current page's tab visible.
    document
      .querySelector<HTMLElement>("[data-mobile-nav] [aria-current='page']")
      ?.scrollIntoView({ inline: "center", block: "nearest" });
  }, [here]);

  async function logout() {
    // Clear local state first so the UI never waits on the network.
    setToken(null);
    router.replace("/login");
    try {
      await api("/api/staff/logout", { method: "POST" });
    } catch {
      /* cookie cleanup is best effort */
    }
  }

  return (
    <div className="min-h-screen bg-[linear-gradient(180deg,#f0fdfa_0%,#fafaf9_28%,#f5f5f4_100%)]">
      <div className="flex min-h-screen">
        <aside className="sticky top-0 hidden h-screen w-64 shrink-0 overflow-hidden border-r border-stone-200/80 bg-white p-4 md:flex md:flex-col">
          <div className="mb-8 px-2">
            <p className="font-serif text-2xl text-teal-950">Finance</p>
            <p className="text-xs text-stone-500">Learners Point</p>
          </div>
          <nav className="flex min-h-0 flex-1 flex-col gap-1 overflow-y-auto pr-1">
            {links.map((link, index) => {
              const Icon = link.icon;
              const active = isActive(link.href);
              return (
                <div key={link.href} className="flex flex-col gap-1">
                  {link.section ? (
                    <p
                      className={cn(
                        "mb-0.5 px-3 text-[11px] font-semibold uppercase tracking-wider text-stone-400",
                        index > 0 && "mt-4"
                      )}
                    >
                      {link.section}
                    </p>
                  ) : null}
                  <Link
                    href={link.href}
                    aria-current={active ? "page" : undefined}
                    className={cn(
                      "cashdesk-nav-link flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium",
                      active
                        ? "bg-teal-900 text-white shadow-sm"
                        : "text-stone-600 hover:bg-stone-100 hover:text-stone-900"
                    )}
                  >
                    <Icon className="h-4 w-4 shrink-0" />
                    {link.label}
                  </Link>
                </div>
              );
            })}
          </nav>
          <div className="mt-4 border-t border-stone-200 pt-4">
            <p className="px-2 text-sm font-medium text-stone-900">{user.name}</p>
            <p className="px-2 text-xs capitalize text-stone-500">{user.role}</p>
            <Button variant="outline" size="sm" className="mt-3 w-full" onClick={logout}>
              <LogOut className="mr-2 h-4 w-4" />
              Logout
            </Button>
          </div>
        </aside>

        <div className="flex min-w-0 flex-1 flex-col">
          <header className="border-b border-stone-200/80 bg-white px-4 py-3 md:hidden">
            <div className="flex items-center justify-between gap-3">
              <div>
                <p className="font-serif text-lg text-teal-950">Finance</p>
                <p className="text-xs text-stone-500">{user.name}</p>
              </div>
              <Button variant="outline" size="sm" onClick={logout}>
                <LogOut className="h-4 w-4" />
              </Button>
            </div>
            <nav data-mobile-nav className="mt-3 flex gap-1 overflow-x-auto pb-1">
              {links.map((link) => {
                const active = isActive(link.href);
                return (
                  <Link
                    key={link.href}
                    href={link.href}
                    aria-current={active ? "page" : undefined}
                    className={cn(
                      "cashdesk-nav-link whitespace-nowrap rounded-md px-3 py-1.5 text-xs font-medium",
                      active ? "bg-teal-900 text-white" : "bg-stone-100 text-stone-600"
                    )}
                  >
                    {link.label}
                  </Link>
                );
              })}
            </nav>
          </header>
          {dataMode === "test" ? (
            <div className="bg-amber-100 px-4 py-1.5 text-center text-xs font-medium text-amber-900">
              Test data - nothing on this screen is production.{isAdmin ? " Switch to production in Settings." : ""}
            </div>
          ) : null}
          <main key={here} className="cashdesk-page flex-1 px-4 py-6 md:px-8 md:py-8">
            {/* Readable width on very wide screens, but the sidebar stays on the window edge. */}
            <div className="mx-auto w-full max-w-[1600px]">{children}</div>
          </main>
        </div>
      </div>
    </div>
  );
}
