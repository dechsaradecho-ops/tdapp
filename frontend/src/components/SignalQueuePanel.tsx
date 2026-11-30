"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Icon from "@/components/Icon";
import LoadingGraphic from "@/components/LoadingGraphic";
import { api } from "@/lib/api";
import { fmtNum } from "@/lib/format";
import type { SignalQueueResponse, SignalQueueRow } from "@/lib/types";

const EXCLUSION_LABELS: Record<string, string> = {
  invalid_timestamp: "เวลาไม่ถูกต้อง",
  asset_not_allowed: "นอก allowed_assets",
  below_score_floor: "คะแนนต่ำกว่า floor",
  duplicate_asset: "มีไม้เปิดอยู่แล้ว",
  non_pending: "ไม่ใช่ pending",
};

function fmtTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : date.toLocaleString("th-TH", { hour12: false });
}

function selectionLabel(row: SignalQueueRow): string {
  if (row.selection_reason === "preempted") return "แซงหน้าด้วย margin";
  if (row.selection_reason === "incumbent") return "incumbent";
  return "รอคิว";
}

export default function SignalQueuePanel({ intervalSec = 0 }: {
  intervalSec?: number;
}) {
  const [data, setData] = useState<SignalQueueResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [rejectingId, setRejectingId] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const inFlight = useRef(false);
  const generation = useRef(0);

  const load = useCallback(async (force = false) => {
    if (inFlight.current && !force) return;
    inFlight.current = true;
    const gen = ++generation.current;
    setLoading(true);
    try {
      const response = await api.signalQueue(100);
      if (gen !== generation.current) return;
      if (!response.ok) throw new Error("Queue API returned ok=false");
      setData(response);
      setError(null);
    } catch (e) {
      if (gen === generation.current) {
        setError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (gen === generation.current) {
        setLoading(false);
        inFlight.current = false;
      }
    }
  }, []);

  useEffect(() => {
    load();
    return () => {
      generation.current += 1;
      // StrictMode runs setup→cleanup→setup in development. Let the second
      // setup start a fresh request instead of joining a discarded first one.
      inFlight.current = false;
    };
  }, [load]);

  useEffect(() => {
    if (intervalSec <= 0) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const tick = async () => {
      await load();
      if (!cancelled) timer = setTimeout(tick, intervalSec * 1000);
    };
    timer = setTimeout(tick, intervalSec * 1000);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [intervalSec, load]);

  const rejectSignal = async (row: SignalQueueRow) => {
    const confirmed = window.confirm(
      `ปฏิเสธสัญญาณ ${row.asset} ${row.direction}?\n` +
      "ระบบจะบันทึกเหตุผลใน Signal Logs และนำสัญญาณนี้ออกจากคิว",
    );
    if (!confirmed) return;
    setRejectingId(row.signal_id);
    setActionError(null);
    try {
      await api.decideSignal(row.signal_id, false);
      await load(true);
    } catch (e) {
      setActionError(e instanceof Error ? e.message : String(e));
    } finally {
      setRejectingId(null);
    }
  };

  const rows = data?.rows ?? [];

  return (
    <section className="space-y-4" aria-labelledby="signal-queue-title">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 id="signal-queue-title" className="text-xl font-bold flex items-center gap-2">
            <Icon n="arrowsH" size={19} /> Signal Queue — ลำดับความสำคัญ
          </h2>
          <p className="text-xs text-slate-400 mt-1">
            คะแนนลดลงตามเวลาแบบ linear; สัญญาณใหม่แซงหน้าเฉพาะเมื่อดีกว่า incumbent ≥ 10 คะแนน
          </p>
          {data && (
            <p className="text-xs text-slate-400 mt-1">
              ประเมินล่าสุด {fmtTime(data.evaluated_at)} · policy v{data.policy_version} · TTL {fmtNum(data.ttl_minutes)} นาที
            </p>
          )}
        </div>
        <button
          type="button"
          onClick={() => load(true)}
          disabled={loading}
          aria-busy={loading}
          className="btn-secondary disabled:opacity-50 min-h-[40px]"
        >
          <span className="inline-flex items-center gap-1.5">
            {loading && <Icon n="spinner" size={14} className="animate-spin" />}
            รีเฟรชคิว
          </span>
        </button>
      </div>

      {error && (
        <p role="alert" className="rounded-xl border border-loss/40 bg-loss/10 p-3 text-sm text-loss">
          โหลดคิวไม่สำเร็จ: {error}
        </p>
      )}
      {actionError && (
        <p role="alert" className="rounded-xl border border-loss/40 bg-loss/10 p-3 text-sm text-loss">
          ปฏิเสธสัญญาณไม่สำเร็จ: {actionError}
        </p>
      )}
      {data?.scan_truncated && (
        <p role="status" className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-sm text-amber-300">
          คิวใหญ่เกินขอบเขตสแกน 1,000 แถว — รายการที่แสดงมาจากหน้าต่างที่สแกนได้ในรอบนี้
        </p>
      )}

      {data && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-xs">
          <div className="panel py-3"><span className="text-slate-400">ในคิว</span><b className="block text-lg text-slate-100">{data.total}</b></div>
          <div className="panel py-3"><span className="text-slate-400">แสดง</span><b className="block text-lg text-slate-100">{rows.length}</b></div>
          <div className="panel py-3"><span className="text-slate-400">ถูกกรอง</span><b className="block text-lg text-amber-400">{data.excluded_count}</b></div>
          <div className="panel py-3"><span className="text-slate-400">Floor</span><b className="block text-lg text-accent">10</b></div>
        </div>
      )}

      {data && data.excluded_count > 0 && (
        <div className="flex flex-wrap gap-2 text-xs text-slate-300" aria-label="สาเหตุที่กรองสัญญาณ">
          {Object.entries(data.excluded_by_reason).map(([reason, count]) => (
            <span key={reason} className="rounded-full border border-white/10 bg-white/[0.04] px-3 py-1">
              {EXCLUSION_LABELS[reason] ?? reason}: {count}
            </span>
          ))}
        </div>
      )}

      {loading && !data && <LoadingGraphic message="กำลังโหลด Signal Queue..." compact />}
      {!loading && !error && data && rows.length === 0 && (
        <div className="panel text-center text-sm text-slate-300">
          <p>ไม่มีสัญญาณ pending ที่ผ่านเงื่อนไขเบื้องต้นในตอนนี้</p>
          <p className="text-xs text-slate-400 mt-1">รอ Market Scanner สร้างสัญญาณใหม่ หรือกดรีเฟรชคิว</p>
        </div>
      )}

      {rows.length > 0 && (
        <div className="panel min-w-0">
          <div className="overflow-x-auto scroll-x-thin">
            <table className="w-full min-w-[1050px] text-xs">
              <caption className="sr-only">ลำดับสัญญาณ pending พร้อมคะแนนที่ลดลงตามเวลา</caption>
              <thead>
                <tr className="text-left text-slate-400 border-b border-white/10">
                  <th scope="col" className="py-2 pr-3">#</th>
                  <th scope="col" className="py-2 pr-3">สัญญาณ</th>
                  <th scope="col" className="py-2 pr-3">Entry / SL / TP</th>
                  <th scope="col" className="py-2 pr-3">คะแนน</th>
                  <th scope="col" className="py-2 pr-3">การเสื่อมอายุ</th>
                  <th scope="col" className="py-2 pr-3">ลำดับ</th>
                  <th scope="col" className="py-2 pr-3">Gate</th>
                  <th scope="col" className="py-2 pr-3">ประเมินล่าสุด</th>
                  <th scope="col" className="py-2">จัดการ</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const detailId = `queue-score-${row.rank}`;
                  const expanded = expandedId === row.signal_id;
                  return (
                    <FragmentRow
                      key={row.signal_id}
                      row={row}
                      detailId={detailId}
                      expanded={expanded}
                      rejecting={rejectingId === row.signal_id}
                      onToggle={() => setExpandedId(expanded ? null : row.signal_id)}
                      onReject={() => rejectSignal(row)}
                    />
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  );
}

function FragmentRow({ row, detailId, expanded, rejecting, onToggle, onReject }: {
  row: SignalQueueRow;
  detailId: string;
  expanded: boolean;
  rejecting: boolean;
  onToggle: () => void;
  onReject: () => void;
}) {
  return (
    <>
      <tr className="border-b border-white/[0.07] align-top hover:bg-white/[0.03]">
        <td className="py-3 pr-3 font-bold text-slate-300">{row.rank}</td>
        <td className="py-3 pr-3 whitespace-nowrap">
          <div className="flex items-center gap-2">
            <b className="text-sm text-slate-100">{row.asset}</b>
            <span className={`rounded px-2 py-0.5 font-bold ${row.direction === "BUY" ? "bg-profit/20 text-profit" : "bg-loss/20 text-loss"}`}>
              {row.direction}
            </span>
          </div>
          <div className="text-slate-400 mt-1">สร้าง {fmtTime(row.created_at)}</div>
        </td>
        <td className="py-3 pr-3 font-mono whitespace-nowrap">
          <div>Entry <b>{fmtNum(row.entry, 5)}</b></div>
          <div className="text-loss">SL {fmtNum(row.stop_loss, 5)}</div>
          <div className="text-profit">TP {fmtNum(row.take_profit, 5)}</div>
        </td>
        <td className="py-3 pr-3 whitespace-nowrap">
          <div className="text-slate-400">Raw {row.raw_score.toFixed(2)} <span className="text-slate-500">({row.raw_score_source})</span></div>
          <div className="font-bold text-accent">Effective {row.effective_score.toFixed(2)}</div>
        </td>
        <td className="py-3 pr-3 whitespace-nowrap">
          <div>อายุ {row.age_minutes.toFixed(1)} นาที</div>
          <div className="text-slate-400">TTL {fmtNum(row.ttl_minutes)} นาที</div>
          <div>เหลือ {(row.remaining_factor * 100).toFixed(1)}%</div>
        </td>
        <td className="py-3 pr-3 whitespace-nowrap">
          <div className="flex flex-wrap gap-1">
            {row.is_incumbent && <span className="rounded-full bg-accent/20 text-accent px-2 py-0.5">Incumbent</span>}
            {row.selected && <span className="rounded-full bg-profit/20 text-profit px-2 py-0.5">จะถูกเลือก</span>}
          </div>
          <div className="text-slate-400 mt-1">{selectionLabel(row)}</div>
          <div className={row.margin >= 10 ? "text-profit font-semibold" : "text-slate-400"}>
            margin {row.margin >= 0 ? "+" : ""}{row.margin.toFixed(2)}
          </div>
        </td>
        <td className="py-3 pr-3 max-w-[220px]">
          <span className="rounded-full bg-amber-500/15 text-amber-300 px-2 py-0.5 whitespace-nowrap">
            {row.execution_gate_status}
          </span>
          <p className="text-slate-400 mt-1 leading-relaxed">{row.execution_gate_reason}</p>
        </td>
        <td className="py-3 pr-3 whitespace-nowrap text-slate-400">{fmtTime(row.evaluated_at)}</td>
        <td className="py-3">
          <div className="flex flex-col gap-2">
            <button
              type="button"
              onClick={onToggle}
              aria-expanded={expanded}
              aria-controls={detailId}
              className="min-h-[40px] rounded-lg border border-white/15 bg-white/[0.04] px-2 py-1 text-slate-200 hover:bg-white/[0.08] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            >
              ทำไมคะแนน?
            </button>
            <button
              type="button"
              onClick={onReject}
              disabled={rejecting}
              className="min-h-[40px] rounded-lg border border-loss/40 bg-loss/10 px-2 py-1 text-loss hover:bg-loss/20 disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-loss/60"
            >
              {rejecting ? "กำลังปฏิเสธ..." : "ปฏิเสธ"}
            </button>
          </div>
        </td>
      </tr>
      {expanded && (
        <tr id={detailId} className="border-b border-white/10 bg-black/20">
          <td colSpan={9} className="px-3 py-3 text-xs text-slate-300">
            <div className="grid md:grid-cols-2 gap-3">
              <div>
                <b className="text-slate-100">สูตรคะแนนที่ server คำนวณ</b>
                <p className="font-mono mt-1">effective = raw × max(0, 1 − age / TTL)</p>
                <p className="mt-1">
                  {row.raw_score.toFixed(4)} × max(0, 1 − {row.age_minutes.toFixed(4)} / {row.ttl_minutes.toFixed(4)})
                  {" = "}<b className="text-accent">{row.effective_score.toFixed(4)}</b>
                </p>
              </div>
              <div>
                <b className="text-slate-100">เงื่อนไขลำดับ</b>
                <p className="mt-1">Floor {row.minimum_effective_score} · incumbent {row.incumbent_id} ({row.incumbent_effective_score.toFixed(2)})</p>
                <p>Margin {row.margin >= 0 ? "+" : ""}{row.margin.toFixed(4)} · ต้อง ≥ 10 จึงแซงหน้าได้</p>
                <p>Policy v{row.policy_version} · ประเมิน {fmtTime(row.evaluated_at)}</p>
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}
