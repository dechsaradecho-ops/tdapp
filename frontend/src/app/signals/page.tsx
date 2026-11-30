"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import AiAdvicePanel from "@/components/AiAdvicePanel";
import FeedStatusBanner from "@/components/FeedStatusBanner";
import GlassSelect from "@/components/GlassSelect";
import Icon from "@/components/Icon";
import LoadingGraphic from "@/components/LoadingGraphic";
import SignalCard from "@/components/SignalCard";
import SignalLogsPanel from "@/components/SignalLogsPanel";
import SignalQueuePanel from "@/components/SignalQueuePanel";
import { api } from "@/lib/api";
import { AppSettings, SessionStatus, SignalProposal } from "@/lib/types";

// ความถี่รีเฟรชเลือกได้จาก UI — จำค่าใน DB (trading_settings.signals_refresh_sec)
// ตามทุกเครื่อง ไม่ใช่แค่เบราว์เซอร์นี้ (display batch มี TTL 2s — เคาะ 2s ได้ราคาสดจริง)
const REFRESH_OPTIONS = [
  { label: "ปิด", value: 0 },
  { label: "2 วิ", value: 2 },
  { label: "10 วิ", value: 10 },
  { label: "30 วิ", value: 30 },
  { label: "1 นาที", value: 60 },
  { label: "5 นาที", value: 300 },
];

export default function SignalsPage() {
  const [signals, setSignals] = useState<SignalProposal[]>([]);
  const [settings, setSettings] = useState<AppSettings | null>(null);
  const [session, setSession] = useState<SessionStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  // ค่าเริ่มต้น 2 วิ — เดี๋ยว sync จาก settings (DB) หลังโหลดครั้งแรก
  const [intervalSec, setIntervalSec] = useState<number>(2);
  const inFlight = useRef(false);
  // Non-overlapping polling guards (polling hotfix 2026-11-25).
  // Coalesce policy: refresh() while one runs JOINS the current run (returns
  // its promise) instead of starting a second fetch. Generation guard: only
  // the latest started refresh may write state; stale late responses dropped.
  const genRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const intervalSecRef = useRef(intervalSec);
  intervalSecRef.current = intervalSec;
  const currentRunRef = useRef<Promise<void> | null>(null);
  // แท็บ: "signals" (ค่าเริ่มต้น) | "queue" (ลำดับคะแนน) | "logs"
  // static export ไม่มี server — อ่าน query จาก window.location.search ใน effect
  // (useSearchParams ต้องมี Suspense boundary ทั้งหน้า)
  const [tab, setTab] = useState<"signals" | "queue" | "logs">("signals");

  useEffect(() => {
    const requested = new URLSearchParams(window.location.search).get("tab");
    if (requested === "queue" || requested === "logs") setTab(requested);
  }, []);

  const refresh = useCallback(async () => {
    // Coalesce into the running refresh — never two fetches at once.
    if (inFlight.current) return currentRunRef.current ?? undefined;
    inFlight.current = true;
    const gen = ++genRef.current;
    const run = (async () => {
      setLoading(true);
      try {
        // settings อาจล้มเหลวได้ (auth/expiry) — หน้ายังแสดง signals ได้ปกติ
        const [data, st, sess] = await Promise.all([
          api.latestSignals(),
          api.getSettings().catch(() => null),
          api.tradingSession().catch(() => null),
        ]);
        // Stale guard: drop results if a newer refresh has started since.
        if (gen !== genRef.current) return;
        setSignals(data);
        if (st) setSettings(st);
        if (sess) setSession(sess);
        setError(null);
        setLastUpdated(new Date());
      } catch (e) {
        if (gen !== genRef.current) return;
        setError(String(e));
      } finally {
        if (gen === genRef.current) setLoading(false);
      }
    })();
    currentRunRef.current = run;
    try {
      await run;
    } finally {
      currentRunRef.current = null;
      inFlight.current = false;
    }
  }, []);

  // โหลดครั้งแรกเมื่อเข้าหน้า + sync ค่า interval จาก settings (DB)
  useEffect(() => {
    refresh();
    api.getSettings()
      .then((s) => {
        const saved = Number(s.signals_refresh_sec);
        if (REFRESH_OPTIONS.some((o) => o.value === saved)) setIntervalSec(saved);
      })
      .catch(() => { /* settings ล้มเหลว — ใช้ค่าเริ่มต้น */ });
  }, [refresh]);

  // รีเฟรชอัตโนมัติแบบไม่ซ้อนกัน (0 = ปิด): เคาะรอบถัดไปหลังรอบก่อน settle
  // (recursive setTimeout — ไม่ใช้ setInterval รอบช้าจะได้ไม่ทับกัน).
  // Effect แรกข้างบนโหลดครั้งแรกแล้ว ที่นี่จึงเริ่มจากตั้ง timer รอบถัดไป.
  // Effect re-run เมื่อ interval เปลี่ยน: timer เก่าถูก clear ก่อนเสมอ.
  useEffect(() => {
    if (intervalSec <= 0) return; // ปิดรีเฟรชอัตโนมัติ — ไม่ตั้ง timer
    let cancelled = false;
    const tick = async () => {
      if (cancelled) return;
      await refresh();
      if (cancelled || intervalSecRef.current <= 0) return;
      timerRef.current = setTimeout(tick, intervalSecRef.current * 1000);
    };
    timerRef.current = setTimeout(tick, intervalSec * 1000);
    return () => {
      cancelled = true;
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = null;
    };
  }, [intervalSec, refresh]);

  // Unmount → invalidate any in-flight run so late responses never set state.
  useEffect(() => () => { genRef.current++; }, []);

  const changeInterval = async (v: number) => {
    setIntervalSec(v);
    try {
      await api.saveSettings({ signals_refresh_sec: v }); // จำลง DB — ตามทุกเครื่อง
    } catch {
      /* save ล้มเหลว — ค่ายังใช้ได้ในหน้านี้จนกว่าจะปิด */
    }
  };

  // หัวข้อ + ป้ายตามโหมดจริงจาก settings — หน้าเคยเขียนตายตัวว่า SEMI-AUTO
  // ทั้งที่ order_mode=auto (auto trader ยิงเองใน ~1 นาที)
  const mode = settings?.order_mode ?? "semi_auto";
  const isAuto = mode === "auto";
  const heading = isAuto
    ? "AUTO — ระบบยิงออเดอร์เองเมื่อสัญญาณผ่านทุก gate"
    : mode === "manual"
      ? "MANUAL — ทุกไม้ต้องกดอนุมัติเองก่อนยิง"
      : "SEMI-AUTO — ข้อเสนอการเทรด (รอการอนุมัติ)";
  const pending = signals.filter((s) => s.approval !== "approved");
  const approved = signals.filter((s) => s.approval === "approved");
  // เรียงใหม่ → เก่า (ผู้ใช้ขอ 2026-09-04): approved ใหม่ล่าสุดก่อน แล้วตามด้วย
  // pending ใหม่ล่าสุดก่อน — การ์ดใหม่ล่าสุดอยู่บนสุดของแต่ละหมวด
  const byTimeDesc = (a: SignalProposal, b: SignalProposal) =>
    String(b.approved_at ?? b.created_at ?? "")
      .localeCompare(String(a.approved_at ?? a.created_at ?? ""));
  approved.sort(byTimeDesc);
  pending.sort(byTimeDesc);

  return (
    <div className="space-y-4">
      {/* ---------- แท็บ: สัญญาณ | คิว | บันทึกสัญญาณ ---------- */}
      <div className="flex gap-2">
        <button
          onClick={() => setTab("signals")}
          aria-pressed={tab === "signals"}
          className={`px-4 py-2 min-h-[40px] rounded-xl text-sm border font-semibold ${tab === "signals" ? "border-accent text-accent bg-accent/10" : "border-white/15 bg-white/[0.04] text-slate-400 active:bg-white/10"}`}
        >
          <span className="inline-flex items-center gap-1.5"><Icon n="bolt" size={15} /> สัญญาณ</span>
        </button>
        <button
          onClick={() => setTab("queue")}
          aria-pressed={tab === "queue"}
          className={`px-4 py-2 min-h-[40px] rounded-xl text-sm border font-semibold ${tab === "queue" ? "border-accent text-accent bg-accent/10" : "border-white/15 bg-white/[0.04] text-slate-400 active:bg-white/10"}`}
        >
          <span className="inline-flex items-center gap-1.5"><Icon n="arrowsH" size={15} /> คิวสัญญาณ</span>
        </button>
        <button
          onClick={() => setTab("logs")}
          aria-pressed={tab === "logs"}
          className={`px-4 py-2 min-h-[40px] rounded-xl text-sm border font-semibold ${tab === "logs" ? "border-accent text-accent bg-accent/10" : "border-white/15 bg-white/[0.04] text-slate-400 active:bg-white/10"}`}
        >
          <span className="inline-flex items-center gap-1.5"><Icon n="archive" size={15} /> บันทึกสัญญาณ</span>
        </button>
      </div>

      {tab === "queue" && <SignalQueuePanel intervalSec={intervalSec} />}
      {tab === "logs" && <SignalLogsPanel />}

      {tab === "signals" && (
      <>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="panel-title">{heading}</h2>

        <div className="flex items-center gap-2 text-sm">
          {lastUpdated && (
            <span className="text-xs text-slate-500">
              อัปเดตล่าสุด {lastUpdated.toLocaleTimeString("th-TH")}
            </span>
          )}

          <GlassSelect
            value={String(intervalSec)}
            onChange={(v) => changeInterval(Number(v))}
            className="text-xs"
            ariaLabel="ตั้งเวลารีเฟรชอัตโนมัติ"
            options={REFRESH_OPTIONS.map((o) => ({
              value: String(o.value), label: `รีเฟรชอัตโนมัติ: ${o.label}`,
            }))}
          />

          <button
            onClick={refresh}
            disabled={loading}
            aria-busy={loading} aria-live="polite"
            title={loading ? "กำลังโหลดข้อมูล..." : "รีเฟรชข้อมูลตอนนี้"}
            className="border border-slate-700 bg-white/[0.05] text-slate-200 rounded px-3 py-2 text-xs min-h-[40px] font-semibold active:bg-white/10 disabled:opacity-50"
          >
            <span className="inline-flex items-center gap-1.5">
              {loading && <Icon n="spinner" size={14} className="animate-spin" />}
              รีเฟรช
            </span>
          </button>
        </div>
      </div>

      {error && <p className="text-loss text-sm">{error}</p>}
      {/* ตลาดปิด (สุดสัปดาห์) — สแกนเนอร์หยุดสร้างสัญญาณ ราคาบนการ์ดเก่าคือราคาปิดวันศุกร์ */}
      {session?.market_closed && (
        <div className="border border-amber-500/40 bg-amber-500/10 rounded p-3 text-sm text-amber-300">
          <b className="inline-flex items-center gap-1.5"><Icon n="lock" size={14} /> ตลาดปิดอยู่</b> — ตลาด FX/ทองคำปิดสุดสัปดาห์ (ศุกร์ 21:00 UTC → อาทิตย์ 21:00 UTC)
          ระบบงดสร้างสัญญาณใหม่จนกว่าตลาดจะเปิด
          {session.next_open_utc &&
            ` — เปิดอีกครั้ง ${new Date(session.next_open_utc).toLocaleString("th-TH", { timeZone: "Asia/Bangkok" })} (เวลาไทย)`}
        </div>
      )}
      {/* สถานะฟีดราคา — ทุกการ์ดแชร์ probe เดียวกันต่อ request */}
      <FeedStatusBanner feed={signals[0]?.feed_status} />
      {/* คำแนะนำจาก AI — สรุปสัญญาณที่แสดงตอนนี้เป็นภาษาคน (stream จาก /api/chat/stream) */}
      <AiAdvicePanel signals={[...pending, ...approved]} />
      {loading && !signals.length && !error && (
        <LoadingGraphic message="กำลังโหลดสัญญาณ — API บน Render อาจใช้เวลาเริ่มต้นสักครู่" />
      )}
      {!signals.length && !error && !loading && (
        <p className="text-slate-500 text-sm">
          {session?.market_closed
            ? "ตลาดปิด — ไม่มีสัญญาณใหม่ในช่วงนี้"
            : "ยังไม่มีสัญญาณ — รอ Market Scanner"}
        </p>
      )}
      {/* รอดำเนินการ — action queue ด้านบน (auto = ระบบยิงเอง, semi/manual = รอกด)
          กลุ่มพับ/กางได้ (ค่าเริ่มต้น: กาง) — defaultExpanded กัน hydration mismatch */}
      {pending.length > 0 && (
        <SignalGroup
          title={isAuto
            ? `ระบบกำลังดำเนินการ (${pending.length}) — การ์ดไหนพร้อมยิง ระบบจะเปิดออเดอร์ให้ภายใน ~1 นาที`
            : `รอการอนุมัติ (${pending.length})`}
          count={pending.length}
          defaultExpanded
        >
          <div className="grid md:grid-cols-2 xl:grid-cols-3 gap-4">
            {pending.map((s) => (
              <SignalCard key={`${s.asset}-${s.approval ?? "pending"}`} signal={s} orderMode={mode} />
            ))}
          </div>
        </SignalGroup>
      )}
      {/* อนุมัติ/ยิงแล้ว — แสดงด้านล่างพร้อมสแตมป์เวลา */}
      {approved.length > 0 && (
        <SignalGroup
          title={isAuto ? `ยิงออเดอร์แล้ว (${approved.length})` : `อนุมัติแล้ว (${approved.length})`}
          count={approved.length}
          defaultExpanded={false}
        >
          <div className="grid md:grid-cols-2 xl:grid-cols-3 gap-4">
            {approved.map((s) => (
              <SignalCard key={`${s.asset}-${s.approved_at ?? "approved"}`} signal={s} orderMode={mode} />
            ))}
          </div>
        </SignalGroup>
      )}
      </>
      )}
    </div>
  );
}

/** หัวข้อกลุ่มที่กดพับ/กางได้ — chevron หมุนตามสถานะ */
function SignalGroup({ title, count, defaultExpanded, children }: {
  title: string;
  count: number;
  defaultExpanded: boolean;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultExpanded);
  return (
    <div>
      <button
        onClick={() => setOpen(!open)}
        className="w-full flex items-center justify-between rounded-xl bg-white/[0.05] border border-white/10 px-3 py-2.5 min-h-[44px] active:bg-white/10 transition"
        aria-expanded={open}
      >
        <span className={`text-sm font-semibold ${title.includes("ยิง") || title.includes("อนุมัติ") ? "text-profit" : "text-slate-300"}`}>
          {title}
        </span>
        <span className="flex items-center gap-2 text-xs text-slate-500">
          <span>{count} รายการ</span>
          <svg
            className={`w-4 h-4 transition-transform duration-200 ${open ? "rotate-180" : ""}`}
            fill="none" stroke="currentColor" strokeWidth="2" viewBox="0 0 24 24" aria-hidden
          >
            <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
          </svg>
        </span>
      </button>
      {open && <div className="mt-3">{children}</div>}
    </div>
  );
}
