"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import {
  api,
  API_BASE,
  getCachedUser,
  getToken,
  pageFor,
  setCachedUser,
  setToken,
  type StaffUser,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input, Label } from "@/components/ui/input";

function roleMatches(userRole: string, asRole: string): boolean {
  if (asRole === "admin") return userRole === "admin";
  if (asRole === "manager") return userRole === "manager" || userRole === "admin";
  if (asRole === "employee") return userRole === "employee";
  return true;
}

type GoogleConfig = { enabled: boolean; client_id: string; domains: string[] };

// Minimal types for Google's sign-in script (loaded from accounts.google.com).
type GoogleIdApi = {
  initialize: (options: {
    client_id: string;
    callback: (response: { credential?: string }) => void;
    hd?: string;
    use_fedcm_for_prompt?: boolean;
  }) => void;
  renderButton: (element: HTMLElement, options: Record<string, string | number>) => void;
};

declare global {
  interface Window {
    google?: { accounts: { id: GoogleIdApi } };
  }
}

const GOOGLE_SCRIPT = "https://accounts.google.com/gsi/client";

export default function LoginPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [signedIn, setSignedIn] = useState<StaffUser | null>(null);
  const [asRole, setAsRole] = useState("");
  const [google, setGoogle] = useState<GoogleConfig | null>(null);
  const googleButton = useRef<HTMLDivElement>(null);

  // Same steps after any kind of sign-in: check the page's role, remember the user, go to their page.
  const finishLogin = useCallback(
    async (res: { token: string; user: StaffUser }, wanted: string) => {
      if (wanted && !roleMatches(res.user.role, wanted)) {
        await api("/api/staff/logout", { method: "POST" });
        setError(
          wanted === "admin"
            ? "This account is not the developer admin. Sign in with the admin email."
            : wanted === "manager"
              ? "This account is not a finance manager. Sign in with the manager email."
              : "This account cannot open that page."
        );
        return;
      }
      setToken(res.token);
      setCachedUser(res.user);
      router.replace(pageFor(wanted, res.user));
    },
    [router]
  );

  useEffect(() => {
    api<GoogleConfig>("/api/staff/google-config")
      .then((cfg) => setGoogle(cfg.enabled ? cfg : null))
      .catch(() => setGoogle(null));
  }, []);

  useEffect(() => {
    if (!google) return;
    const config = google;
    function draw() {
      const id = window.google?.accounts.id;
      if (!id || !googleButton.current) return;
      id.initialize({
        client_id: config.client_id,
        // Google can hint only one domain; with several, let the person pick any account.
        hd: config.domains.length === 1 ? config.domains[0] : undefined,
        callback: async (response) => {
          if (!response.credential) return;
          setError("");
          setLoading(true);
          try {
            const res = await api<{ token: string; user: StaffUser }>("/api/staff/google-login", {
              method: "POST",
              body: JSON.stringify({ credential: response.credential }),
            });
            await finishLogin(res, new URLSearchParams(window.location.search).get("as") || "");
          } catch (err) {
            setError(err instanceof Error ? err.message : "Google sign-in failed");
          } finally {
            setLoading(false);
          }
        },
      });
      googleButton.current.innerHTML = "";
      id.renderButton(googleButton.current, {
        theme: "outline",
        size: "large",
        text: "signin_with",
        shape: "rectangular",
        width: 320,
      });
    }
    if (window.google?.accounts?.id) {
      draw();
      return;
    }
    let script = document.querySelector<HTMLScriptElement>(`script[src="${GOOGLE_SCRIPT}"]`);
    if (!script) {
      script = document.createElement("script");
      script.src = GOOGLE_SCRIPT;
      script.async = true;
      document.head.appendChild(script);
    }
    script.addEventListener("load", draw);
    return () => script?.removeEventListener("load", draw);
  }, [google, finishLogin]);

  useEffect(() => {
    const as = new URLSearchParams(window.location.search).get("as") || "";
    setAsRole(as);
    const cached = getToken() ? getCachedUser() : null;
    setSignedIn(cached);
  }, []);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const res = await api<{ token: string; user: StaffUser }>("/api/staff/login", {
        method: "POST",
        body: JSON.stringify({ email: email.trim(), password }),
      });
      await finishLogin(res, asRole);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Login failed";
      console.error("[Finance login]", { api: API_BASE, email, error: message });
      setError(message);
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="relative flex min-h-screen items-center justify-center px-4">
      <div className="absolute inset-0 bg-[radial-gradient(circle_at_20%_20%,_#ccfbf1_0%,_transparent_40%),radial-gradient(circle_at_80%_0%,_#fef3c7_0%,_transparent_35%),linear-gradient(180deg,_#fafaf9,_#f5f5f4)]" />
      <Card className="relative z-10 w-full max-w-md border-stone-200/80 shadow-lg">
        <CardHeader>
          <p className="font-serif text-3xl text-teal-950">Finance</p>
          <CardTitle className="text-lg">Sign in</CardTitle>
          <CardDescription>
            {asRole === "admin"
              ? "Sign in with the developer admin account."
              : asRole === "manager"
                ? "Sign in with the finance manager account."
                : "Employees collect cash. Managers review transactions and deposits. Admins control people and settings."}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {google ? (
            <div className="mb-5 space-y-3">
              <div ref={googleButton} className="flex min-h-[44px] justify-center" />
              <p className="text-center text-xs text-stone-500">
                For people with {google.domains.length ? google.domains.map((d) => `@${d}`).join(" or ") : "a"} Google
                account that the admin has added.
              </p>
              <div className="flex items-center gap-3 text-xs text-stone-400">
                <span className="h-px flex-1 bg-stone-200" />
                or sign in with email and password
                <span className="h-px flex-1 bg-stone-200" />
              </div>
            </div>
          ) : null}
          {signedIn && (!asRole || roleMatches(signedIn.role, asRole)) ? (
            <div className="mb-4 rounded-lg border border-stone-200 bg-stone-50 px-3 py-3 text-sm text-stone-700">
              <p>
                This browser is signed in as <span className="font-medium">{signedIn.name}</span> (
                {signedIn.role}). Open a page for a different role only after you sign in with that
                account below.
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="mt-3"
                onClick={() => router.push(pageFor(asRole, signedIn))}
              >
                Continue as {signedIn.name}
              </Button>
            </div>
          ) : null}
          <form className="space-y-4" onSubmit={onSubmit}>
            <div className="space-y-2">
              <Label htmlFor="email">Email</Label>
              <Input
                id="email"
                type="email"
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="password">Password</Label>
              <Input
                id="password"
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
            </div>
            {error ? <p className="text-sm text-red-700">{error}</p> : null}
            <Button className="w-full" type="submit" disabled={loading}>
              {loading ? "Signing in…" : "Sign in"}
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
