import React, { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Bot, FileText, Send, Sparkles, Trash2, Wand2 } from "lucide-react";
import { api } from "@/lib/api";
import { useAuth } from "@/context/AuthContext";
import { STYLES } from "@/lib/resumeTemplates";
import { formatDate } from "@/lib/constants";
import { Badge, Button, Card, Chip, errMsg, Input, notify, PageHeader, Spinner } from "@/components/kit";
import { AiDisclaimer, areaCls, ConsentGate, UsagePill, useCareerUsage, useInvalidateUsage } from "@/components/career";
import { Page } from "@/components/Layout";
import { ResumePaper } from "@/pages/career/ResumeEditor";

function OptionCard({ Icon, title, desc, note, cta, onClick, testId, accent }) {
  return (
    <Card className={`flex flex-col gap-4 p-8 ${accent ? "border-2 border-brand/40 bg-brand-mist" : ""}`} data-testid={testId}>
      <span className={`flex h-14 w-14 items-center justify-center rounded-2xl ${accent ? "bg-brand" : "bg-brand-soft"}`}>
        <Icon className={`h-7 w-7 ${accent ? "text-white" : "text-brand"}`} />
      </span>
      <p className="text-xl font-extrabold text-gray-900">{title}</p>
      <p className="text-sm text-gray-600">{desc}</p>
      <p className="flex-1 text-xs text-gray-500">{note}</p>
      <Button size="lg" title={cta} onClick={onClick} data-testid={`${testId}-btn`} />
    </Card>
  );
}

// Landing page: two independent ways to build a resume.
export function ResumeOptions() {
  const navigate = useNavigate();
  return (
    <Page>
      <PageHeader title="Resume Builder" subtitle="Choose how you'd like to create your resume." />
      <div className="grid gap-6 md:grid-cols-2">
        <OptionCard Icon={FileText} title="Quick Resume Builder" testId="ro-quick" cta="Create Quick Resume"
          desc="Already have your information? Create a professionally formatted resume quickly."
          note="Fill in the forms or paste your existing resume, pick a template, then preview, edit and download."
          onClick={() => navigate("/career/resume-builder/quick")} />
        <OptionCard Icon={Wand2} title="AI Resume Writer" testId="ro-ai" cta="Create Resume with AI" accent
          desc="Describe your experience in simple language and let AI write your professional resume with you."
          note="Not sure how to write your resume? Our AI asks follow-up questions and writes your summary, roles, responsibilities and achievements. Takes a little longer."
          onClick={() => navigate("/career/ai-writer")} />
      </div>
    </Page>
  );
}

const STORY_HINT = "Example: I work at a travel agency in Delhi for 4 years. I handle customer calls, make flight and hotel bookings on Amadeus, sell holiday packages and solve complaints. I manage 2 juniors...";

function PastSessions() {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["ai-writer-sessions"], queryFn: () => api("/career/ai-writer/sessions") });
  const items = data?.sessions || [];
  if (!items.length) return null;
  const remove = async (id) => {
    if (!window.confirm("Delete this AI Resume Writer conversation? Saved resumes are not affected.")) return;
    try {
      await api(`/career/ai-writer/sessions/${id}`, { method: "DELETE" });
      qc.invalidateQueries({ queryKey: ["ai-writer-sessions"] });
    } catch (e) {
      notify(errMsg(e), "error");
    }
  };
  return (
    <div className="mt-10" data-testid="aiw-past">
      <p className="h-sec mb-3">Your AI Resume Writer conversations</p>
      <div className="space-y-2">
        {items.map((s) => (
          <Card key={s.session_id} className="flex flex-wrap items-center justify-between gap-3 py-3.5" data-testid={`aiw-past-${s.session_id}`}>
            <div className="min-w-0">
              <p className="truncate font-bold">{s.target_role || (s.resume_type === "fresher" ? "Fresher resume" : "Experienced resume")}</p>
              <p className="text-xs text-gray-500">Last updated {formatDate(s.updated_at)}</p>
            </div>
            <div className="flex items-center gap-2">
              <Badge label={s.status === "approved" ? "Approved" : "In progress"} color={s.status === "approved" ? "success" : "info"} />
              <Button size="sm" variant="outline" title="Continue" onClick={() => navigate(`/career/ai-writer/${s.session_id}`)} data-testid={`aiw-continue-${s.session_id}`} />
              <button onClick={() => remove(s.session_id)} className="p-2 text-gray-400 hover:text-red-600" aria-label="Delete" data-testid={`aiw-delete-${s.session_id}`}><Trash2 className="h-4 w-4" /></button>
            </div>
          </Card>
        ))}
      </div>
    </div>
  );
}

export function AiWriterStart() {
  const navigate = useNavigate();
  const { user } = useAuth();
  const { data: usage } = useCareerUsage();
  const invalidate = useInvalidateUsage();
  const [rtype, setRtype] = useState("experienced");
  const [role, setRole] = useState("");
  const [story, setStory] = useState("");
  const [busy, setBusy] = useState(false);
  const [personal, setPersonal] = useState({
    full_name: user?.full_name || "", email: user?.email || "", phone: user?.mobile || "", location: "", preferred_location: user?.preferred_location || "", linkedin: "",
  });
  const setP = (k) => (e) => setPersonal((p) => ({ ...p, [k]: e.target.value }));
  const tool = usage?.tools?.ai_resume_writer;
  const start = async () => {
    if (!personal.full_name.trim()) return notify("Please enter your full name", "error");
    if (story.trim().length < 40) return notify("Tell us a little more about your work", "error");
    setBusy(true);
    try {
      const res = await api("/career/ai-writer/sessions", { method: "POST", body: { resume_type: rtype, target_role: role, personal, story } });
      await invalidate();
      navigate(`/career/ai-writer/${res.session.session_id}`, { replace: true });
    } catch (e) {
      notify(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <Page>
      <PageHeader title="AI Resume Writer" subtitle="Not sure how to write your resume? Just describe your work in simple words. Our AI will help you create professional roles, responsibilities, achievements and a polished resume."
        right={<Button variant="ghost" size="sm" title="‹ Resume options" onClick={() => navigate("/career/resume-builder")} data-testid="aiw-back" />} />
      <ConsentGate>
        <div className="grid gap-6 lg:grid-cols-[1fr_360px]">
          <Card className="space-y-5">
            <div>
              <p className="label mb-2">I am a</p>
              <div className="flex flex-wrap gap-2">
                <Chip label="Experienced professional" selected={rtype === "experienced"} onClick={() => setRtype("experienced")} data-testid="aiw-type-experienced" />
                <Chip label="Fresher / student" selected={rtype === "fresher"} onClick={() => setRtype("fresher")} data-testid="aiw-type-fresher" />
              </div>
            </div>
            <Input label="Job you're aiming for (optional)" value={role} onChange={(e) => setRole(e.target.value)} placeholder="e.g. Senior Travel Consultant" data-testid="aiw-role" />
            <div>
              <p className="label mb-2">Describe your work in your own words</p>
              <textarea value={story} onChange={(e) => setStory(e.target.value)} maxLength={6000} className={`${areaCls} min-h-[220px]`} placeholder={rtype === "fresher" ? "Example: I finished B.Com in 2025 from Delhi University. I did a 2-month internship in accounts at a CA firm, used Tally and Excel..." : STORY_HINT} data-testid="aiw-story" />
              <p className="mt-1 text-xs text-gray-500">No need for perfect English. Write what you do day to day, tools you use, people you work with, and anything you're proud of.</p>
            </div>
            <UsagePill tool="ai_resume_writer" usage={usage} />
            <Button size="lg" title="Start with AI" icon={<Sparkles className="h-4 w-4" />} loading={busy} disabled={tool && !tool.accessible} onClick={start} data-testid="aiw-start" />
            {busy ? <p className="text-xs text-gray-500">Reading your story and writing your first draft… about 20–40 seconds.</p> : null}
          </Card>
          <Card className="h-fit space-y-3">
            <p className="font-extrabold">Your contact details</p>
            <p className="text-xs text-gray-500">Shown at the top of your resume. You can change them later.</p>
            <Input label="Full name" value={personal.full_name} onChange={setP("full_name")} data-testid="aiw-name" />
            <Input label="Email" value={personal.email} onChange={setP("email")} data-testid="aiw-email" />
            <Input label="Phone" value={personal.phone} onChange={setP("phone")} data-testid="aiw-phone" />
            <Input label="City" value={personal.location} onChange={setP("location")} data-testid="aiw-location" />
            <Input label="LinkedIn (optional)" value={personal.linkedin} onChange={setP("linkedin")} data-testid="aiw-linkedin" />
          </Card>
        </div>
        <PastSessions />
        <div className="mt-8"><AiDisclaimer text="The AI only uses what you tell it and never invents jobs, dates, numbers or qualifications. Please check every line before using your resume." /></div>
      </ConsentGate>
    </Page>
  );
}

function ChatBubble({ m, onPick, last }) {
  const ai = m.role === "ai";
  return (
    <div className={`flex gap-2 ${ai ? "" : "flex-row-reverse"}`}>
      {ai ? <span className="mt-1 flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-brand"><Bot className="h-4 w-4 text-white" /></span> : null}
      <div className={`max-w-[85%] rounded-2xl px-4 py-3 text-sm ${ai ? "bg-brand-mist text-gray-800" : "bg-brand text-white"}`}>
        <p className="whitespace-pre-line">{m.text}</p>
        {ai && m.questions?.length ? (
          <ol className="mt-2 space-y-1.5">
            {m.questions.map((q, i) => (
              <li key={i}>
                <button disabled={!last} onClick={() => onPick(q)} className={`text-left font-semibold ${last ? "text-brand hover:underline" : "text-gray-600"}`} data-testid={last ? `aiw-question-${i}` : undefined}>{i + 1}. {q}</button>
              </li>
            ))}
          </ol>
        ) : null}
      </div>
    </div>
  );
}

export function AiWriterSession() {
  const { id } = useParams();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { data, isLoading, isError } = useQuery({ queryKey: ["ai-writer", id], queryFn: () => api(`/career/ai-writer/sessions/${id}`) });
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [template, setTemplate] = useState(null);
  const [approving, setApproving] = useState(false);
  const endRef = useRef(null);
  const sess = data?.session;
  const tpl = template || sess?.template || "classic";
  useEffect(() => { endRef.current?.scrollIntoView({ block: "nearest" }); }, [sess?.messages?.length, sending]);
  if (isLoading) return <Page><Spinner /></Page>;
  if (isError || !sess) return <Page><Card data-testid="aiw-not-found">This conversation could not be found.</Card></Page>;
  const send = async () => {
    const t = text.trim();
    if (!t || sending) return;
    setSending(true);
    try {
      const res = await api(`/career/ai-writer/sessions/${id}/message`, { method: "POST", body: { text: t } });
      qc.setQueryData(["ai-writer", id], res);
      setText("");
    } catch (e) {
      notify(errMsg(e), "error");
    } finally {
      setSending(false);
    }
  };
  const approve = async () => {
    if (sess.resume_id && !window.confirm("This replaces your saved resume with the AI draft. Any edits you made in the resume editor will be lost. Continue?")) return;
    setApproving(true);
    try {
      const res = await api(`/career/ai-writer/sessions/${id}/approve`, { method: "POST", body: { template: tpl } });
      qc.invalidateQueries({ queryKey: ["ai-writer-sessions"] });
      notify("Resume approved and saved. You can edit and download it now.", "success");
      navigate(`/career/resume/${res.resume_id}`);
    } catch (e) {
      notify(errMsg(e), "error");
    } finally {
      setApproving(false);
    }
  };
  const msgs = sess.messages || [];
  const placeholders = [...new Set((sess.draft || []).flatMap((x) => (x.content || "").match(/\[[^\]\n]{2,40}\]/g) || []))];
  const lastAi = msgs.map((m) => m.role).lastIndexOf("ai");
  return (
    <Page>
      <PageHeader title="AI Resume Writer" subtitle="Chat with the AI to improve your resume. Ask for any change, like “make my summary shorter” or “add my Excel skills”."
        right={<Button variant="ghost" size="sm" title="‹ All conversations" onClick={() => navigate("/career/ai-writer")} data-testid="aiw-session-back" />} />
      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
        <Card className="flex h-fit flex-col gap-4 lg:sticky lg:top-24" data-testid="aiw-chat">
          <div className="max-h-[55vh] space-y-4 overflow-y-auto pr-1" data-testid="aiw-messages">
            {msgs.map((m, i) => <ChatBubble key={i} m={m} last={i === lastAi} onPick={(q) => setText((t) => (t ? `${t}\n` : "") + `${q} → `)} />)}
            {sending ? <p className="flex items-center gap-2 text-sm text-gray-500" data-testid="aiw-typing"><Bot className="h-4 w-4 text-brand" /> Writing… about 20–40 seconds</p> : null}
            <div ref={endRef} />
          </div>
          <div className="space-y-2">
            <textarea value={text} onChange={(e) => setText(e.target.value)} maxLength={3000} className="field min-h-[90px] resize-y text-sm"
              placeholder="Answer the questions or ask for changes…" data-testid="aiw-input"
              onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(); }} />
            <div className="flex items-center justify-between gap-3">
              <p className="text-xs text-gray-400">Ctrl + Enter to send</p>
              <Button title="Send" icon={<Send className="h-4 w-4" />} loading={sending} onClick={send} data-testid="aiw-send" />
            </div>
          </div>
        </Card>
        <div className="space-y-4">
          <Card className="space-y-3" data-testid="aiw-approve-card">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="font-extrabold">Resume preview</p>
              {sess.ready ? <Badge label="Ready to approve" color="success" /> : <Badge label="Answer the questions for a stronger resume" color="warning" />}
            </div>
            <div className="flex flex-wrap gap-2">
              {STYLES.map((s) => <Chip key={s.key} label={s.name} selected={tpl === s.key} onClick={() => setTemplate(s.key)} data-testid={`aiw-style-${s.key}`} />)}
            </div>
            {placeholders.length ? (
              <p className="rounded-xl bg-amber-50 p-3 text-xs font-semibold text-amber-800" data-testid="aiw-placeholders">
                Still to fill in: {placeholders.join(", ")}. Tell the AI in the chat, or edit them after approving.
              </p>
            ) : null}
            <Button full title={sess.resume_id ? "Approve & Update Saved Resume" : "Approve & Save Resume"} loading={approving} onClick={approve} data-testid="aiw-approve" />
            <p className="text-xs text-gray-500">After approving you can still edit every line and download it as PDF or Word.</p>
          </Card>
          <div data-testid="aiw-preview"><ResumePaper personal={sess.personal} sections={sess.draft} template={tpl} /></div>
        </div>
      </div>
    </Page>
  );
}
