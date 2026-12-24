import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { CheckCircle2, Circle, ExternalLink, FileUp, MapPin, Search, Sparkles, Unlock, UserCheck, UserPlus, X } from "lucide-react";
import { api } from "@/lib/api";
import { useAuth } from "@/context/AuthContext";
import { Button, Card, Chip, errMsg, Modal, notify, Switch } from "@/components/kit";

export const DISCOVER_TAGLINE = "Don't search through thousands of jobs. Discover the ones that match your profile.";
export const DISCOVER_TEXT = "Register on JobRadar, complete your profile and upload your resume to discover job opportunities matched to your skills, experience and preferred location.";

const HOW_STEPS = [
  { icon: UserPlus, title: "Register on JobRadar", desc: "Create your account to access published job opportunities and career tools." },
  { icon: Search, title: "Explore All Published Jobs", desc: "Browse available job opportunities and use filters to find jobs that interest you.", tag: "Open to every registered candidate" },
  { icon: UserCheck, title: "Complete Your Profile", desc: "Add your skills, experience, designation, industry, education and preferred job locations. Complete your profile to 100%." },
  { icon: FileUp, title: "Upload Your Latest Resume", desc: "Upload your resume so JobRadar can understand your professional background, skills and experience." },
  { icon: Unlock, title: "Unlock Find My Jobs", desc: "Once your profile reaches 100% and your resume is uploaded, access personalised job matching.", tag: "Personalised" },
  { icon: Sparkles, title: "Discover Relevant Opportunities", desc: "JobRadar identifies suitable opportunities based on your profile, resume, experience and preferred locations." },
  { icon: ExternalLink, title: "Apply for Jobs", desc: "Review job details and apply directly through the original employer or recruiter application link." },
];

export function HowItWorks({ className = "" }) {
  const navigate = useNavigate();
  const { user } = useAuth();
  return (
    <section className={className} data-testid="how-it-works">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h2 className="text-2xl font-extrabold text-gray-900">How JobRadar Works</h2>
          <p className="mt-1 text-sm text-gray-500">Steps 1–2 let you browse every job. Steps 3–5 unlock jobs matched to you.</p>
        </div>
        {!user ? <Button title="Register Now" onClick={() => navigate("/auth/register")} data-testid="how-register-btn" /> : null}
      </div>
      <ol className="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {HOW_STEPS.map((s, i) => (
          <li key={s.title} className={`fade-up rounded-2xl border p-5 ${i >= 2 && i <= 4 ? "border-brand/30 bg-brand-mist" : "border-gray-200 bg-white"}`}
            style={{ animationDelay: `${i * 60}ms` }} data-testid={`how-step-${i + 1}`}>
            <div className="flex items-center gap-3">
              <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-brand text-white"><s.icon className="h-5 w-5" /></span>
              <span className="text-xs font-bold uppercase tracking-wider text-brand">Step {i + 1}</span>
            </div>
            <p className="mt-3 font-extrabold text-gray-900">{s.title}</p>
            <p className="mt-1 text-sm text-gray-600">{s.desc}</p>
            {s.tag ? <span className="mt-3 inline-block rounded-full bg-brand-soft px-2.5 py-0.5 text-[11px] font-bold text-brand">{s.tag}</span> : null}
          </li>
        ))}
      </ol>
    </section>
  );
}

// Shown to logged-out visitors who try to look for jobs: discovery is personal, so they register first.
export function RegisterPrompt({ open, onClose }) {
  const navigate = useNavigate();
  return (
    <Modal open={open} onClose={onClose}>
      <div className="space-y-4" data-testid="register-prompt">
        <div className="flex items-start justify-between gap-3">
          <p className="h-sec">Find jobs that match your profile</p>
          <button onClick={onClose} className="text-gray-400 hover:text-gray-700" aria-label="Close"><X className="h-5 w-5" /></button>
        </div>
        <p className="text-sm text-gray-600">
          To discover job opportunities relevant to your profile, please register on JobRadar first. Complete your profile and upload your resume to unlock personalised job recommendations.
        </p>
        <Button full title="Register Now" onClick={() => { onClose?.(); navigate("/auth/register"); }} data-testid="register-prompt-btn" />
      </div>
    </Modal>
  );
}

// Full-page version for personalised pages (My Job Matches, Dashboard) opened by someone who isn't logged in.
export function RegisterGate({ title = "Find Jobs That Match Your Profile!" }) {
  const navigate = useNavigate();
  return (
    <div className="mx-auto max-w-2xl px-4 py-16 text-center" data-testid="register-gate">
      <h1 className="text-3xl font-extrabold">{title}</h1>
      <p className="mt-4 text-gray-600">
        To discover job opportunities relevant to your profile, please register on JobRadar first. Complete your profile and upload your resume to unlock personalised job recommendations.
      </p>
      <p className="mt-2 text-sm font-semibold text-brand">{DISCOVER_TAGLINE}</p>
      <div className="mt-8 flex flex-wrap justify-center gap-3">
        <Button title="Register Now" onClick={() => navigate("/auth/register")} data-testid="register-gate-btn" />
        <Button variant="outline" title="Already registered? Login" onClick={() => navigate("/auth/login")} />
      </div>
    </div>
  );
}

// The candidate's discovery state (profile essentials, CV, locations). Shares its cache with ProfileCompletion.
export function useDiscovery() {
  const { user } = useAuth();
  const { data } = useQuery({
    queryKey: ["profile-status", user?.user_id, user?.updated_at],
    queryFn: () => api("/smartmatch/profile-status"),
    enabled: user?.role === "candidate",
  });
  return data?.discovery;
}

export function useJobSearch() {
  const { user } = useAuth();
  return useQuery({
    queryKey: ["my-job-search", user?.user_id], queryFn: () => api("/me/job-search"), enabled: user?.role === "candidate",
    refetchInterval: (q) => (q.state.data?.status === "running" ? 10000 : false),
  });
}

const seenKey = (uid) => `jr_ready_seen_${uid}`;
const readSeen = (uid) => {
  try {
    return window.localStorage.getItem(seenKey(uid)) === "1";
  } catch {
    return false;
  }
};

const WELCOME_TITLE = "Welcome to JobRadar! Your account is ready.";
const WELCOME_TEXT = "Complete your profile and upload your latest resume to unlock personalised job recommendations based on your skills, experience and preferred locations.";
const WELCOME_DONE = "Your profile is complete! You're ready to discover opportunities matched to your experience and career preferences.";

export function DiscoveryChecklist({ discovery, compact, welcome }) {
  const navigate = useNavigate();
  const { user } = useAuth();
  const [seen, setSeen] = useState(() => readSeen(user?.user_id));
  if (!discovery) return null;
  const diffs = discovery.discrepancies || 0;
  const diffNote = diffs > 0 ? (
    <p className="rounded-xl bg-amber-50 p-3 text-sm text-amber-800" data-testid="discovery-discrepancies">
      Your CV and profile differ in {diffs} place{diffs === 1 ? "" : "s"} —{" "}
      <button className="font-bold underline" onClick={() => navigate("/profile")} data-testid="discovery-review-diffs">Review</button>
    </p>
  ) : null;
  if (discovery.ready) {
    if (seen) return diffNote ? <div data-testid="discovery-checklist">{diffNote}</div> : null;
    const dismiss = () => {
      try {
        window.localStorage.setItem(seenKey(user?.user_id), "1");
      } catch {
        /* storage unavailable: the message simply shows again next time */
      }
      setSeen(true);
    };
    return (
      <Card className="space-y-3 border-emerald-200 bg-emerald-50/60" data-testid="discovery-checklist">
        <div className="flex items-start justify-between gap-3">
          <p className="flex items-start gap-2 font-bold text-emerald-800" data-testid="discovery-ready-msg">
            <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0" />{welcome ? WELCOME_DONE : discovery.message}
          </p>
          <button onClick={dismiss} className="text-emerald-700 hover:text-emerald-900" aria-label="Dismiss" data-testid="discovery-ready-dismiss"><X className="h-4 w-4" /></button>
        </div>
        {diffNote}
      </Card>
    );
  }
  const steps = discovery.steps || [];
  return (
    <Card className="space-y-4" data-testid="discovery-checklist">
      <div className="flex items-center justify-between gap-4">
        <p className="h-sec" data-testid="discovery-title">{welcome ? WELCOME_TITLE : "Unlock personalised job discovery"}</p>
        <b className="text-2xl text-brand" data-testid="discovery-pct">{discovery.completion}%</b>
      </div>
      <div className="h-2.5 overflow-hidden rounded-full bg-brand-soft"><div className="h-full rounded-full bg-brand" style={{ width: `${discovery.completion}%` }} /></div>
      <p className="text-sm text-gray-600" data-testid="discovery-msg">{welcome ? WELCOME_TEXT : discovery.message}</p>
      <ul className={compact ? "flex flex-wrap gap-x-4 gap-y-1.5" : "space-y-2"} data-testid="discovery-steps">
        {steps.map((s) => (
          <li key={s.key} className={`flex items-center gap-2 text-sm ${s.done ? "text-emerald-700" : "text-gray-600"}`} data-testid={`discovery-step-${s.key}`}>
            {s.done ? <CheckCircle2 className="h-4 w-4 shrink-0" /> : <Circle className="h-4 w-4 shrink-0 text-gray-300" />}
            {s.label}
          </li>
        ))}
      </ul>
      {!compact && discovery.missing?.length ? (
        <p className="text-xs text-gray-500">Still needed: {discovery.missing.join(", ")}</p>
      ) : null}
      {diffNote}
      <Button size={compact ? "sm" : "md"} title="Complete My Profile" onClick={() => navigate("/profile")} data-testid="discovery-complete-btn" />
    </Card>
  );
}

export function useCities() {
  const { data } = useQuery({ queryKey: ["meta-locations"], queryFn: () => api("/meta/locations", { auth: false }), staleTime: Infinity });
  return data?.cities || [];
}

const norm = (v) => ({ cities: v?.cities || [], all_india: !!v?.all_india, remote: !!v?.remote });

export async function saveLocations(value) {
  const v = norm(value);
  return api("/auth/profile", {
    method: "PUT",
    body: { preferred_locations: v.cities, preferred_location: v.cities.join(", "), search_all_india: v.all_india, include_remote: v.remote },
  });
}

// Multi-select of cities plus "All India" / "Remote". With `inline` it reports every change through onChange
// and has no Save button of its own (used inside larger forms).
export function LocationPicker({ value, onSave, onChange, inline, saving, label = "Preferred job locations" }) {
  const known = useCities();
  const [v, setV] = useState(() => norm(value));
  const [other, setOther] = useState("");
  const [busy, setBusy] = useState(false);
  const update = (next) => {
    setV(next);
    if (inline) onChange?.(next);
  };
  const has = (c) => v.cities.some((x) => x.toLowerCase() === c.toLowerCase());
  const toggle = (c) => update({ ...v, cities: has(c) ? v.cities.filter((x) => x.toLowerCase() !== c.toLowerCase()) : [...v.cities, c] });
  const addOther = () => {
    const c = other.trim();
    if (!c) return;
    if (!has(c)) update({ ...v, cities: [...v.cities, c] });
    setOther("");
  };
  const extra = v.cities.filter((c) => !known.some((k) => k.toLowerCase() === c.toLowerCase()));
  const save = async () => {
    if (!v.cities.length && !v.all_india) return notify("Choose at least one city, or turn on All India", "error");
    setBusy(true);
    try {
      await onSave?.(v);
    } catch (e) {
      notify(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-4" data-testid="location-picker">
      <div>
        <span className="label">{label}</span>
        <div className="flex flex-wrap gap-2">
          {[...known, ...extra].map((c) => <Chip key={c} label={c} selected={has(c)} onClick={() => toggle(c)} data-testid={`loc-city-${c}`} />)}
        </div>
      </div>
      <div className="flex gap-2">
        <input className="field" placeholder="Add another city" value={other} onChange={(e) => setOther(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); addOther(); } }} data-testid="loc-other" />
        <Button variant="outline" title="Add" onClick={addOther} data-testid="loc-other-add" />
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="flex items-center justify-between gap-4 rounded-xl bg-brand-mist p-4 text-sm font-semibold">
          <span>All India<span className="block text-xs font-normal text-gray-500">Jobs anywhere in India</span></span>
          <Switch checked={v.all_india} onChange={(x) => update({ ...v, all_india: x })} data-testid="loc-all-india" />
        </label>
        <label className="flex items-center justify-between gap-4 rounded-xl bg-brand-mist p-4 text-sm font-semibold">
          <span>Remote jobs<span className="block text-xs font-normal text-gray-500">Also include remote roles</span></span>
          <Switch checked={v.remote} onChange={(x) => update({ ...v, remote: x })} data-testid="loc-remote" />
        </label>
      </div>
      {!inline ? <Button title="Save Locations" loading={busy || saving} onClick={save} data-testid="loc-save" /> : null}
    </div>
  );
}

// Compact summary of the candidate's chosen locations with an editor that opens in place.
export function LocationBar({ locations, onSave }) {
  const [open, setOpen] = useState(false);
  const loc = norm(locations);
  const parts = [...loc.cities, loc.all_india ? "All India" : null, loc.remote ? "Remote" : null].filter(Boolean);
  return (
    <div className="space-y-3" data-testid="location-bar">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <MapPin className="h-4 w-4 text-brand" />
        <span className="font-semibold text-gray-700">My locations:</span>
        <span className="text-gray-600" data-testid="location-bar-list">{parts.length ? parts.join(", ") : "None chosen"}</span>
        <button className="font-bold text-brand hover:underline" onClick={() => setOpen((o) => !o)} data-testid="location-bar-edit">{open ? "Close" : "Edit locations"}</button>
      </div>
      {open ? (
        <div className="rounded-xl border border-gray-200 p-4">
          <LocationPicker value={loc} onSave={async (v) => { await onSave(v); setOpen(false); }} />
        </div>
      ) : null}
    </div>
  );
}

const SOURCE_LABELS = {
  fantastic_jobs: "Employer ATS",
  apify_linkedin: "LinkedIn",
  apify_naukri: "Naukri",
  jooble: "Jooble",
  apify: "Job feed",
};

// "Find jobs for me": one live search a day, run in the background. The server allows only one search at a time
// per candidate, so repeated clicks just return the current status. Shown only once discovery is unlocked.
export function FindJobs({ search, onChange, onShow }) {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  if (!search || !search.enabled || !search.ready) return null;
  const running = search.status === "running";
  const done = search.status === "done";
  const start = async () => {
    setBusy(true);
    try {
      const res = await api("/me/job-search", { method: "POST" });
      if (res.mode === "database") notify(`You already have ${res.matches} good matches below — no new search needed today.`, "success");
      else if (res.status === "done") notify("New jobs added to 'Found for you'.", "success");
      else if (res.delivered_today) notify(`${res.delivered_today} jobs added to 'Found for you'. Checking more sources…`, "success");
      else notify("Searching for jobs for you. We'll notify you when they're ready.", "success");
      onChange?.();
    } catch (e) {
      notify(errMsg(e), "error");
      if (String(errMsg(e)).includes("CV") || String(errMsg(e)).toLowerCase().includes("profile")) navigate("/profile");
    } finally {
      setBusy(false);
    }
  };
  const reset = new Date(search.next_reset_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const found = search.jobs || [];
  const srcLabel = SOURCE_LABELS[search.searching_for?.source] || "";
  return (
    <Card className="mb-6 space-y-4" data-testid="find-jobs">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <p className="font-extrabold">Find new jobs for me</p>
          <p className="text-sm text-gray-500">
            {running && search.delivered_today ? `${search.delivered_today} verified job${search.delivered_today === 1 ? "" : "s"} found so far — checking more sources… this usually takes a few minutes.`
              : running ? `Searching${srcLabel ? ` ${srcLabel}` : ""}${search.searching_for ? ` for ${search.searching_for.title} in ${search.searching_for.city}` : ""}… this usually takes a minute.`
              : done ? `Today's search found ${search.delivered_today} matching job${search.delivered_today === 1 ? "" : "s"} for you. Next search after ${reset}.`
              : `We search direct employer career sites and LinkedIn using your profile & CV, verify live links, and rank the best matches — up to ${search.limit} new jobs a day${search.is_member ? "" : " (members get more)"}. Resets at ${reset}.`}
          </p>
        </div>
        <div className="flex gap-2">
          {found.length && onShow ? <Button variant="outline" title={`Found for you (${found.length})`} onClick={onShow} data-testid="find-jobs-show" /> : null}
          <Button title={running ? "Searching…" : done ? "Done for today" : "Find jobs for me"} icon={<Search className="h-4 w-4" />}
            loading={busy} disabled={running || done || busy} onClick={start} data-testid="find-jobs-btn" />
        </div>
      </div>
      {found.length ? (
        <div className="grid gap-2 border-t border-gray-100 pt-3 sm:grid-cols-2" data-testid="find-jobs-preview">
          {found.slice(0, 4).map((j) => (
            <div key={j.job_id} className="rounded-xl bg-brand-mist/70 p-3 text-sm" data-testid={`found-job-${j.job_id}`}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="font-bold text-gray-900">{j.title}</p>
                <div className="flex flex-wrap gap-1">
                  {j.source_provider ? (
                    <span className="rounded-full bg-white px-2 py-0.5 text-[11px] font-bold text-brand" data-testid="found-job-source">
                      {SOURCE_LABELS[j.source_provider] || j.source_provider}
                    </span>
                  ) : null}
                  {j.full_description === false ? (
                    <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-800">Summary only</span>
                  ) : null}
                </div>
              </div>
              <p className="text-xs text-gray-600">{j.company}{j.location ? ` · ${j.location}` : ""}{j.match_score != null ? ` · ${j.match_score}% match` : ""}</p>
              {j.match_reason ? <p className="mt-1 text-xs text-emerald-700" data-testid="found-job-reason">{j.match_reason}</p> : null}
            </div>
          ))}
        </div>
      ) : null}
    </Card>
  );
}
