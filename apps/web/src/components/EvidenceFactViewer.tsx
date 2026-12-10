"use client";

import React, { useCallback, useEffect, useState } from "react";
import { API_BASE, apiFetch } from "@/lib/api";

type Box = { x: number; y: number; w: number; h: number; page_width: number; page_height: number } | null;
type Change = {
  id: string;
  action: string;
  previous_value: string | null;
  new_value: string | null;
  previous_state: string;
  new_state: string;
  reason: string;
  actor_id: string;
  actor_role: string;
  at: string;
  evidence_sha256: string;
  ocr_engine: string | null;
  ocr_engine_version: string | null;
};
type Fact = {
  id: string;
  field_name: string;
  extracted_value: string;
  verified_value: string | null;
  effective_value: string;
  confidence: number;
  page_number: number;
  bbox: Box;
  value_state: string;
  source: string | null;
  needs_review: boolean;
  review_reason: string | null;
  history: Change[];
};
type Detail = {
  evidence: {
    id: string;
    filename: string;
    sha256: string;
    ocr_engine: string | null;
    ocr_engine_version: string | null;
    ocr_text_sha256: string | null;
    page_count: number;
    pages: Array<{ number: number; width: number; height: number; source: string }>;
    review: { required: boolean; reasons: string[]; guidance: string[] } | null;
  };
  facts: Fact[];
};

const STATE_LABEL: Record<string, string> = {
  ocr_extracted: "Read by OCR, not checked",
  cross_checked: "Agrees with the claim record",
  user_corrected: "Corrected by a person",
  verified: "Verified by a second person",
};

/** Source page with the evidence box highlighted, the state of each value, and its full correction history. */
export function EvidenceFactViewer(props: { claimId: string; evidenceId: string; token: string; onChanged?: () => void }) {
  const { claimId, evidenceId, token, onChanged } = props;
  const [detail, setDetail] = useState<Detail | null>(null);
  const [selected, setSelected] = useState<Fact | null>(null);
  const [pageUrl, setPageUrl] = useState<string | null>(null);
  const [value, setValue] = useState("");
  const [reason, setReason] = useState("");
  const [err, setErr] = useState<string | null>(null);

  const base = `/api/v1/claims/${claimId}/evidence/${evidenceId}`;

  const load = useCallback(async () => {
    try {
      const d = await apiFetch<Detail>(`${base}/facts`, {}, token);
      setDetail(d);
      setSelected((cur) => d.facts.find((f) => f.id === cur?.id) ?? d.facts[0] ?? null);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Could not load the extracted facts");
    }
  }, [base, token]);

  useEffect(() => {
    void load();
  }, [load]);

  const page = selected?.page_number ?? 1;
  useEffect(() => {
    let url: string | null = null;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}${base}/pages/${page}`, { headers: { Authorization: `Bearer ${token}` } });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        url = URL.createObjectURL(await res.blob());
        if (!cancelled) setPageUrl(url);
      } catch {
        if (!cancelled) setPageUrl(null);
      }
    })();
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [base, page, token]);

  useEffect(() => {
    if (selected) setValue(selected.effective_value);
    setReason("");
  }, [selected]);

  const act = async (action: "correct" | "verify") => {
    if (!selected) return;
    setErr(null);
    try {
      await apiFetch(
        `${base}/facts/${selected.id}`,
        { method: "PATCH", body: JSON.stringify({ verified_value: value, action, reason }) },
        token
      );
      await load();
      onChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "The change was not saved");
    }
  };

  if (!detail) return <div className="text-xs text-slate-500">{err ?? "Loading extracted facts…"}</div>;
  const { evidence } = detail;
  const box = selected?.bbox ?? null;
  const unchanged = selected ? value.trim() === selected.effective_value : true;

  return (
    <div className="space-y-3 text-xs">
      <div className="text-slate-600">
        {evidence.filename} · {evidence.page_count} page(s) · engine {evidence.ocr_engine ?? "n/a"} {evidence.ocr_engine_version ?? ""} · file {evidence.sha256.slice(0, 12)}… · text {evidence.ocr_text_sha256?.slice(0, 12) ?? "n/a"}…
      </div>
      {evidence.review?.required && (
        <div className="p-2 rounded border border-amber-300 bg-amber-50 text-amber-950">
          <strong>A person must check this document.</strong> {evidence.review.reasons.join(", ")}
          {evidence.review.guidance.map((g) => (
            <div key={g}>{g}</div>
          ))}
        </div>
      )}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <div className="relative border border-slate-200 rounded overflow-hidden bg-slate-50 min-h-[200px]">
          {pageUrl ? (
            <>
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={pageUrl} alt={`Page ${page} of ${evidence.filename}`} className="block w-full h-auto" />
              {box && (
                <div
                  data-testid="evidence-highlight"
                  className="absolute border-2 border-amber-500 bg-amber-300/30 pointer-events-none"
                  style={{
                    left: `${(box.x / box.page_width) * 100}%`,
                    top: `${(box.y / box.page_height) * 100}%`,
                    width: `${(box.w / box.page_width) * 100}%`,
                    height: `${(box.h / box.page_height) * 100}%`,
                  }}
                />
              )}
            </>
          ) : (
            <div className="p-4 text-slate-500">No page image for this document (plain text or photo without OCR pages).</div>
          )}
          <div className="absolute top-1 right-1 bg-white/90 px-1.5 py-0.5 rounded text-[10px]">Page {page} of {evidence.page_count}</div>
        </div>
        <div className="space-y-2">
          {detail.facts.map((f) => (
            <button
              key={f.id}
              type="button"
              onClick={() => setSelected(f)}
              className={`w-full text-left p-2 rounded border ${selected?.id === f.id ? "border-slate-900" : "border-slate-200"}`}
            >
              <div className="flex justify-between">
                <span className="font-bold">{f.field_name}</span>
                <span>p.{f.page_number} · conf {f.confidence.toFixed(2)}</span>
              </div>
              <div>
                <code className="bg-slate-100 px-1 rounded">{f.effective_value}</code> <span className="text-slate-600">{STATE_LABEL[f.value_state] ?? f.value_state}</span>
              </div>
              {f.needs_review && <div className="text-amber-800 font-semibold">Needs a person: {f.review_reason}</div>}
            </button>
          ))}
        </div>
      </div>

      {selected && (
        <div className="p-2 border border-slate-200 rounded space-y-2">
          <div className="font-bold">{selected.field_name}: change history</div>
          {selected.history.length === 0 && <div className="text-slate-500">No one has changed this value. It is as the reader produced it ({selected.source ?? "unknown source"}).</div>}
          {selected.history.map((h) => (
            <div key={h.id} className="border-l-2 border-slate-300 pl-2">
              <div>
                <strong>{h.action}</strong> by {h.actor_role} · {new Date(h.at).toLocaleString()} · {STATE_LABEL[h.previous_state] ?? h.previous_state} → {STATE_LABEL[h.new_state] ?? h.new_state}
              </div>
              <div>
                {h.previous_value} → {h.new_value} {h.reason && <em>({h.reason})</em>}
              </div>
              <div className="text-slate-500">file {h.evidence_sha256.slice(0, 12)}… · {h.ocr_engine ?? "n/a"}</div>
            </div>
          ))}
          <div className="flex flex-wrap gap-2">
            <input value={value} onChange={(e) => setValue(e.target.value)} aria-label="Value" className="flex-1 min-w-[160px] px-2 py-1 border border-slate-300 rounded" />
            <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="What did you check it against?" aria-label="Reason" className="flex-1 min-w-[160px] px-2 py-1 border border-slate-300 rounded" />
            <button type="button" disabled={unchanged} onClick={() => act("correct")} className="px-3 py-1 bg-slate-900 text-white rounded font-semibold disabled:opacity-40">
              Correct
            </button>
            <button type="button" disabled={!unchanged || !reason.trim()} onClick={() => act("verify")} className="px-3 py-1 bg-emerald-800 text-white rounded font-semibold disabled:opacity-40">
              Verify (second person)
            </button>
          </div>
          {err && <div className="text-red-700">{err}</div>}
        </div>
      )}
    </div>
  );
}
