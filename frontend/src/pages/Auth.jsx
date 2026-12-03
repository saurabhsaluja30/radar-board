import React, { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { CheckSquare, Square } from "lucide-react";
import { api } from "@/lib/api";
import { useAuth } from "@/context/AuthContext";
import { Button, Input, notify } from "@/components/kit";
import { BrandLogo } from "@/components/Layout";
import { OpportunityNotice } from "@/components/Membership";

const GoogleIcon = () => (
  <svg viewBox="0 0 24 24" className="h-4 w-4"><path fill="currentColor" d="M21.35 11.1H12v2.98h5.35c-.23 1.4-1.66 4.1-5.35 4.1-3.22 0-5.85-2.67-5.85-5.96S8.78 6.26 12 6.26c1.83 0 3.06.78 3.76 1.45l2.56-2.47C16.68 3.7 14.55 2.75 12 2.75 6.9 2.75 2.75 6.9 2.75 12s4.15 9.25 9.25 9.25c5.34 0 8.88-3.75 8.88-9.04 0-.6-.07-1.07-.15-1.53z" /></svg>
);

export function GoogleButton({ testId, accepted, comms, next, disabled }) {
  const { googleLogin } = useAuth();
  return <Button full variant="secondary" title="Continue with Google" icon={<GoogleIcon />} disabled={disabled}
    onClick={() => googleLogin(accepted ? { accepted, comms, next } : undefined)} data-testid={testId} />;
}

const Check = ({ checked, onChange, children, testId }) => (
  <div className="flex items-start gap-3 text-sm text-gray-600">
    <button type="button" onClick={() => onChange(!checked)} aria-pressed={checked} data-testid={testId}>
      {checked ? <CheckSquare className="h-5 w-5 text-brand" /> : <Square className="h-5 w-5 text-gray-400" />}
    </button>
    <span>{children}</span>
  </div>
);

const TermsText = () => (
  <>I accept the <a href="/legal/terms" target="_blank" rel="noreferrer" className="font-bold text-brand">Terms of Use</a> and{" "}
    <a href="/legal/privacy" target="_blank" rel="noreferrer" className="font-bold text-brand">Privacy Policy</a>. *</>
);
const MOBILE_OK = (m) => /^[\d\s+()-]+$/.test(m.trim()) && m.replace(/\D/g, "").length >= 10 && m.replace(/\D/g, "").length <= 15;
const COMMS_TEXT = "Optional: EvolveMinds may contact me about suitable future career opportunities. I can change this any time.";

// New Google users accept the Terms here before their account is created.
export function GoogleTermsGate() {
  const navigate = useNavigate();
  const { pendingGoogle, completeGoogle, cancelGoogle } = useAuth();
  const [terms, setTerms] = useState(false);
  const [comms, setComms] = useState(false);
  const [mobile, setMobile] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (pendingGoogle) { setTerms(!!pendingGoogle.accepted); setComms(!!pendingGoogle.comms); setMobile(""); }
  }, [pendingGoogle]);
  if (!pendingGoogle) return null;
  const go = async () => {
    if (!MOBILE_OK(mobile)) return notify("Please enter a valid mobile number", "error");
    if (!terms) return notify("Please accept the Terms of Use and Privacy Policy", "error");
    setBusy(true);
    try {
      await completeGoogle(comms, mobile.trim());
      notify("Welcome to JobRadar! Your account is ready.", "success");
      navigate("/dashboard");
    } catch (e) {
      notify(e.message || "Sign-up failed", "error");
      cancelGoogle();
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-4" data-testid="google-terms-gate">
      <div className="fade-up w-full max-w-md space-y-5 rounded-2xl bg-white p-7 shadow-xl">
        <div>
          <h2 className="text-xl font-extrabold">One last step</h2>
          <p className="muted mt-1">Create your JobRadar account for <b>{pendingGoogle.email}</b>.</p>
        </div>
        <Input label="Mobile Number *" type="tel" placeholder="e.g. 98765 43210" value={mobile} onChange={(e) => setMobile(e.target.value)} data-testid="gate-mobile" />
        <Check checked={terms} onChange={setTerms} testId="gate-terms"><TermsText /></Check>
        <Check checked={comms} onChange={setComms} testId="gate-comms">{COMMS_TEXT}</Check>
        <div className="flex gap-2">
          <Button variant="ghost" title="Cancel" onClick={cancelGoogle} data-testid="gate-cancel" />
          <Button full title="Create My Account" loading={busy} disabled={!terms} onClick={go} data-testid="gate-submit" />
        </div>
      </div>
    </div>
  );
}

export const OrLine = () => (
  <div className="my-5 flex items-center gap-3 text-xs font-semibold text-gray-400"><span className="h-px flex-1 bg-gray-200" />or<span className="h-px flex-1 bg-gray-200" /></div>
);

function AuthFrame({ children, side }) {
  return (
    <div className="grid min-h-[calc(100vh-72px)] lg:grid-cols-[1fr_1.1fr]">
      <div className="radar-grid hidden flex-col justify-between bg-brand-ink p-14 lg:flex">
        <BrandLogo dark />
        <div>
          <p className="text-4xl font-extrabold leading-tight text-white">Stop Searching.<br />Start Discovering.</p>
          <p className="mt-4 max-w-sm text-violet-200">{side}</p>
        </div>
        <p className="text-xs text-violet-300">Membership does not guarantee an interview, job offer or employment.</p>
      </div>
      <div className="flex justify-center overflow-y-auto px-6 py-14">
        <div className="fade-up w-full max-w-md">{children}</div>
      </div>
    </div>
  );
}

export function Login() {
  const navigate = useNavigate();
  const { login, requestCode, verifyCode } = useAuth();
  const [mode, setMode] = useState("code");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [sent, setSent] = useState(false);
  const [loading, setLoading] = useState(false);
  const run = async (fn) => {
    setLoading(true);
    try {
      await fn();
    } catch (e) {
      notify(e.message || "Login failed", "error");
    } finally {
      setLoading(false);
    }
  };
  const done = () => { notify("Welcome back!", "success"); navigate("/"); };
  const submit = (e) => {
    e.preventDefault();
    if (!email.trim()) return notify("Enter your email", "error");
    if (mode === "password") {
      if (!password) return notify("Enter your password", "error");
      return run(async () => { await login(email.trim(), password); done(); });
    }
    if (!sent) return run(async () => { await requestCode(email.trim()); setSent(true); notify("If an account exists, we've emailed you a 6-digit code", "success"); });
    if (!/^\d{6}$/.test(code.replace(/\s/g, ""))) return notify("Enter the 6-digit code from your email", "error");
    return run(async () => { await verifyCode(email.trim(), code.replace(/\s/g, "")); done(); });
  };
  const switchMode = (m) => { setMode(m); setSent(false); setCode(""); };
  return (
    <AuthFrame side="Log in to explore published jobs and your career tools.">
      <h1 className="h-page">Welcome back</h1>
      <p className="muted mt-2">{mode === "code" ? "We'll email you a 6-digit code — no password needed." : "Log in with your email and password."}</p>
      <form onSubmit={submit} className="mt-8 space-y-4">
        <Input label="Email" type="email" value={email} onChange={(e) => { setEmail(e.target.value); setSent(false); }} placeholder="you@example.com" data-testid="login-email" />
        {mode === "password" ? (
          <>
            <Input label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Your password" data-testid="login-password" />
            <div className="text-right"><Link to="/auth/forgot" className="text-sm font-bold text-brand hover:underline" data-testid="forgot-link">Forgot password?</Link></div>
          </>
        ) : sent ? (
          <>
            <Input label="Login code" inputMode="numeric" maxLength={7} value={code} onChange={(e) => setCode(e.target.value)} placeholder="6-digit code" data-testid="login-code" />
            <p className="text-xs text-gray-500">Check your inbox (and spam). The code expires in 10 minutes.{" "}
              <button type="button" className="font-bold text-brand" onClick={() => run(async () => { await requestCode(email.trim()); notify("New code sent", "success"); })} data-testid="login-code-resend">Resend code</button></p>
          </>
        ) : null}
        <Button full type="submit" title={mode === "password" ? "Login" : sent ? "Verify & Login" : "Email me a login code"} loading={loading} data-testid="login-submit" />
      </form>
      <button type="button" onClick={() => switchMode(mode === "code" ? "password" : "code")} className="mt-3 w-full text-center text-sm font-semibold text-brand hover:underline" data-testid="login-mode-toggle">
        {mode === "code" ? "Log in with a password instead" : "Email me a login code instead"}
      </button>
      <OrLine />
      <GoogleButton testId="login-google" />
      <p className="mt-6 text-center text-sm text-gray-500">
        New to JobRadar? <Link to="/auth/register" className="font-bold text-brand hover:underline" data-testid="go-register">Create an account</Link>
      </p>
    </AuthFrame>
  );
}

export function Register() {
  const navigate = useNavigate();
  const { registerQuick } = useAuth();
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [mobile, setMobile] = useState("");
  const [terms, setTerms] = useState(false);
  const [comms, setComms] = useState(false);
  const [loading, setLoading] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    if (name.trim().length < 2) return notify("Please enter your full name", "error");
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email.trim())) return notify("Please enter a valid email address", "error");
    if (!MOBILE_OK(mobile)) return notify("Please enter a valid mobile number", "error");
    if (!terms) return notify("Please accept the Terms of Use and Privacy Policy", "error");
    setLoading(true);
    try {
      await registerQuick({ full_name: name.trim(), email: email.trim(), mobile: mobile.trim(), accept_terms: true, recruitment_comms: comms });
      notify("Welcome to JobRadar! Your account is ready.", "success");
      navigate("/dashboard");
    } catch (e) {
      notify(e.message || "Registration failed", "error");
    } finally {
      setLoading(false);
    }
  };
  return (
    <AuthFrame side="Register in seconds. Discover more. Complete your profile to unlock personalised job matching.">
      <h1 className="h-page">Join JobRadar</h1>
      <p className="muted mt-2 mb-6">Register in seconds — just your name, email and mobile number. Complete your profile whenever you're ready.</p>
      <OpportunityNotice />
      <form onSubmit={submit} className="mt-6 space-y-4">
        <Input label="Full Name *" placeholder="Your name" value={name} onChange={(e) => setName(e.target.value)} data-testid="reg-name" />
        <Input label="Email Address *" type="email" placeholder="you@example.com" value={email} onChange={(e) => setEmail(e.target.value)} data-testid="reg-email" />
        <Input label="Mobile Number *" type="tel" placeholder="e.g. 98765 43210" value={mobile} onChange={(e) => setMobile(e.target.value)} data-testid="reg-mobile" />
        <Check checked={terms} onChange={setTerms} testId="reg-consent"><TermsText /></Check>
        <Check checked={comms} onChange={setComms} testId="reg-comms-consent">{COMMS_TEXT}</Check>
        <Button full size="lg" type="submit" title="Create My Account" loading={loading} data-testid="reg-submit" />
      </form>
      <OrLine />
      <GoogleButton testId="reg-google" accepted={terms} comms={comms} next="/dashboard" disabled={!terms} />
      {!terms ? <p className="mt-2 text-center text-xs text-gray-500" data-testid="reg-google-hint">Accept the Terms of Use and Privacy Policy above to continue with Google.</p> : null}
      <p className="mt-6 text-center text-sm text-gray-500">
        Already have an account? <Link to="/auth/login" className="font-bold text-brand hover:underline" data-testid="go-login">Login</Link>
      </p>
    </AuthFrame>
  );
}

export function Forgot() {
  const navigate = useNavigate();
  const [step, setStep] = useState(1);
  const [email, setEmail] = useState("");
  const [token, setToken] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const run = async (fn) => {
    setLoading(true);
    try {
      await fn();
    } catch (e) {
      notify(e.message || "Failed", "error");
    } finally {
      setLoading(false);
    }
  };
  const requestCode = () => {
    if (!email) return notify("Enter your email", "error");
    run(async () => {
      await api("/auth/forgot-password", { method: "POST", body: { email: email.trim() }, auth: false });
      notify("If the account exists, a reset code was sent", "success");
      setStep(2);
    });
  };
  const reset = () => {
    if (!token || !password) return notify("Enter code and new password", "error");
    run(async () => {
      await api("/auth/reset-password", { method: "POST", body: { email: email.trim(), token: token.trim().toUpperCase(), new_password: password }, auth: false });
      notify("Password reset! Please login", "success");
      navigate("/auth/login");
    });
  };
  return (
    <AuthFrame side="We'll email you a reset code to set a new password.">
      <h1 className="h-page">{step === 1 ? "Forgot your password?" : "Enter reset code"}</h1>
      <p className="muted mt-2">{step === 1 ? "We'll email you a reset code to set a new password." : "Check your email for the 8-character reset code."}</p>
      <div className="mt-8 space-y-4">
        {step === 1 ? (
          <>
            <Input label="Email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@example.com" data-testid="forgot-email" />
            <Button full title="Send Reset Code" loading={loading} onClick={requestCode} data-testid="forgot-send" />
          </>
        ) : (
          <>
            <Input label="Reset Code" value={token} onChange={(e) => setToken(e.target.value)} placeholder="8-character code" data-testid="reset-code" />
            <Input label="New Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Min 8 characters, letters and numbers" data-testid="reset-password" />
            <Button full title="Reset Password" loading={loading} onClick={reset} data-testid="reset-submit" />
          </>
        )}
      </div>
    </AuthFrame>
  );
}
