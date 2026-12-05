import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { motion } from "motion/react";
import { CircleAlert, CircleCheck, Download, FileSpreadsheet, ScanSearch, UploadCloud } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { cn } from "@/lib/format";
import { STAFF_INVALIDATE, useAction } from "@/lib/queries";
import { Badge, Button, EASE, Field, Input, Segmented, Select, Sheet } from "@/ui/core";
import { Dialog } from "@/ui/overlay";

interface ImportConfig { branches: string[]; official_email_domain: string; sources: { id: string; display: string }[] }
interface SheetRow { source: string; display: string; file: string; sheet: string; rows: number; valid_prn: number; with_mentor: number; with_official_email: number }
interface Unmatched { spelling: string; students: number; branches: string; status: string; suggested_email: string; suggested_name: string; similarity: string; notes: string }
interface Detection { file: string; sheet: string; detected: boolean; first_row?: number; columns?: Record<string, string[]>; unmapped?: string[]; warnings?: string[] }
interface ImportResponse {
  dry_run: boolean;
  stats: Record<string, number>;
  sheets: SheetRow[];
  unmatched_sheets: string[];
  detection: Detection[];
  graduated_skipped: Record<string, number>;
  error_count: number;
  error_reasons: Record<string, number>;
  unmatched_mentors: Unmatched[];
  mentors: { email: string; name: string; department: string; students: number; existing: boolean }[];
  errors_csv: string;
  review_csv: string;
  load: Record<string, number> | null;
}

const REASON_LABEL: Record<string, string> = {
  mentor_unresolved: "Mentor name not matched to an email",
  mentor_name_matches_several_emails: "Mentor name matches several emails",
  missing_or_invalid_prn: "Missing or invalid PRN",
  missing_student_name: "Missing student name",
  missing_or_invalid_cohort: "Missing or invalid cohort",
  prn_in_multiple_branches_or_years: "PRN in two branches or years",
  duplicate_prn_in_sheet_with_different_details: "Same PRN twice in a sheet, with different details",
  outside_your_department: "Outside your department",
  official_email_shared_by_several_students: "Official email shared by several students",
  official_email_belongs_to_another_account: "Official email belongs to another account",
};

function saveText(text: string, name: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
  const a = Object.assign(document.createElement("a"), { href: url, download: name });
  a.click();
  URL.revokeObjectURL(url);
}

const n = (v: number | undefined) => (v ?? 0).toLocaleString();

export function AllocationImport() {
  const [files, setFiles] = useState<File[]>([]);
  const [drag, setDrag] = useState(false);
  const [alumni, setAlumni] = useState<"skip" | "import">("skip");
  const [needsLayout, setNeedsLayout] = useState(false);
  const [branch, setBranch] = useState("");
  const [cohort, setCohort] = useState("");
  const [entry, setEntry] = useState<"regular" | "lateral">("regular");
  const [approvals, setApprovals] = useState<Record<string, string>>({});
  const [result, setResult] = useState<ImportResponse | null>(null);
  const [confirm, setConfirm] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const config = useQuery({ queryKey: ["allocation-import-config"], queryFn: () => api.get<ImportConfig>("/admin/allocation-import/config"), staleTime: Infinity });

  const form = () => {
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f));
    fd.append("alumni", alumni);
    if (needsLayout) { fd.append("branch", branch); fd.append("cohort", cohort); fd.append("entry", entry); }
    const ok = Object.fromEntries(Object.entries(approvals).filter(([, e]) => e.includes("@")));
    if (Object.keys(ok).length) fd.append("approvals", JSON.stringify(ok));
    return fd;
  };
  const preview = useAction(async () => {
    try {
      return await api.post<ImportResponse>("/admin/allocation-import/preview", form());
    } catch (e) {
      if (e instanceof ApiError && e.code === "needs_branch_cohort") setNeedsLayout(true);
      throw e;
    }
  }, { onSuccess: (r) => setResult(r) });
  const commit = useAction(() => api.post<ImportResponse>("/admin/allocation-import/commit", form()), {
    success: (r) => `Imported ${n(r.stats.students)} students and ${n(r.stats.allocations)} allocations`,
    invalidate: [...STAFF_INVALIDATE, ["imports"], ["institution"], ["batches"]],
    onSuccess: (r) => { setResult(r); setConfirm(false); },
  });

  const pick = (list: FileList | null) => { if (list?.length) { setFiles(Array.from(list)); setResult(null); setApprovals({}); setNeedsLayout(false); } };
  const s = result?.stats ?? {};
  const committed = result && !result.dry_run;

  return (
    <Sheet label="Import" title="Mentor allocation sheets">
      <p className="text-sm text-graphite">
        Upload the branch Excel files as they are (.xlsx, .xls or .csv). Known layouts are read from the import configuration; new ones are
        detected from their headers. Nothing is written until you confirm the preview.
      </p>
      <label onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={() => setDrag(false)} onDrop={(e) => { e.preventDefault(); setDrag(false); pick(e.dataTransfer.files); }}
        className={cn("mt-4 flex cursor-pointer flex-col items-center justify-center rounded-lg border-2 border-dashed px-6 py-8 text-center transition-colors", drag ? "border-pen bg-pen-wash/40" : "border-rule-strong hover:border-ink/30")}>
        <input ref={input} type="file" multiple accept=".xlsx,.xls,.csv" className="hidden" onChange={(e) => pick(e.target.files)} />
        {files.length ? <FileSpreadsheet className="text-pen" /> : <UploadCloud className="text-graphite" />}
        <span className="mt-2 font-medium">{files.length ? files.map((f) => f.name).join(", ") : "Drop the allocation files here or click to choose"}</span>
        <span className="text-xs text-graphite">Several files at once is fine: the same student in two files is merged. Up to 8 MB in total.</span>
      </label>

      <div className="mt-4 flex flex-wrap items-end gap-4">
        <Field label="Graduated cohorts">
          <Segmented layoutId="alumni-mode" value={alumni} onChange={(v) => { setAlumni(v); setResult(null); }}
            options={[{ value: "skip", label: "Skip" }, { value: "import", label: "Import as graduated" }]} />
        </Field>
        {needsLayout && (
          <>
            <Field label="Branch"><Select value={branch} onChange={(e) => setBranch(e.target.value)}><option value="">Choose…</option>{config.data?.branches.map((b) => <option key={b}>{b}</option>)}</Select></Field>
            <Field label="Intake cohort"><Input placeholder="2025-26" value={cohort} onChange={(e) => setCohort(e.target.value)} className="w-28" /></Field>
            <Field label="Entry"><Select value={entry} onChange={(e) => setEntry(e.target.value as "regular" | "lateral")}><option value="regular">Regular</option><option value="lateral">Lateral (diploma)</option></Select></Field>
          </>
        )}
      </div>
      {needsLayout && <p className="mt-2 text-xs text-watch">These files don't match a configured layout. Choose the branch and cohort; columns will be detected from the headers.</p>}

      <div className="mt-4 flex flex-wrap gap-2">
        <Button variant="ink" icon={<ScanSearch size={15} />} disabled={!files.length || (needsLayout && (!branch || !cohort))} loading={preview.isPending} onClick={() => preview.mutate(undefined)}>
          {result?.dry_run ? "Preview again" : "Preview import"}
        </Button>
        {result?.dry_run && (
          <Button icon={<UploadCloud size={15} />} disabled={!s.students} onClick={() => setConfirm(true)}>Import {n(s.students)} students…</Button>
        )}
      </div>

      {result && (
        <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.5, ease: EASE }} className="mt-5 space-y-4">
          <div className="flex flex-wrap items-center gap-3 rounded-lg bg-paper-deep/60 p-4 hairline">
            {committed ? <CircleCheck className="text-thrive" size={18} /> : <CircleAlert className="text-pen" size={18} />}
            <span className="font-medium">{committed ? "Imported" : "Preview: nothing written yet"}</span>
            <Badge tone="thrive">{n(s.students)} students</Badge>
            <Badge tone="pen">{n(s.students_with_official_email)} with sign-in email</Badge>
            <Badge>{n(s.mentors)} mentors</Badge>
            <Badge>{n(s.allocations)} allocations</Badge>
            {!!s.allocations_needing_review && <Badge tone="watch">{n(s.allocations_needing_review)} flagged for review</Badge>}
            {!!result.error_count && <Badge tone="critical">{n(result.error_count)} rows to send back</Badge>}
          </div>

          {committed && result.load && (
            <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
              {Object.entries(result.load).filter(([k]) => !k.endsWith("_id")).map(([k, v]) => (
                <div key={k} className="rounded-md bg-sheet px-3 py-2 hairline"><div className="readout !text-[9px]">{k.replace(/_/g, " ")}</div><div className="tnum font-medium">{n(v)}</div></div>
              ))}
            </div>
          )}

          <div className="max-h-64 overflow-y-auto rounded-md bg-sheet hairline">
            <table className="w-full text-xs">
              <thead><tr className="border-b border-rule/10">{["Sheet", "Rows", "Valid PRN", "With mentor", "Official email"].map((h) => <th key={h} className="readout px-3 py-2 text-left font-normal">{h}</th>)}</tr></thead>
              <tbody>
                {result.sheets.map((sh) => (
                  <tr key={sh.source} className="border-b border-rule/[0.06]">
                    <td className="px-3 py-1.5">{sh.display} <span className="text-graphite">· {sh.sheet}</span></td>
                    <td className="tnum px-3">{sh.rows}</td><td className="tnum px-3">{sh.valid_prn}</td><td className="tnum px-3">{sh.with_mentor}</td><td className="tnum px-3">{sh.with_official_email}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!!Object.keys(result.graduated_skipped).length && (
            <p className="text-xs text-graphite">Graduated cohorts skipped: {Object.entries(result.graduated_skipped).map(([k, v]) => `${k} (${v})`).join(", ")}</p>
          )}
          {!!result.unmatched_sheets.length && <p className="text-xs text-watch">Not imported (no layout configured): {result.unmatched_sheets.join(", ")}</p>}
          {result.detection.map((d) => (
            <div key={d.file + d.sheet} className="rounded-md bg-sheet p-3 text-xs hairline">
              <div className="font-medium">{d.file} · {d.sheet} {d.detected ? <span className="text-graphite">· data from row {d.first_row}</span> : <span className="text-critical">· not recognised</span>}</div>
              {d.columns && <div className="mt-1 flex flex-wrap gap-1">{Object.entries(d.columns).map(([f, h]) => <code key={f} className="rounded bg-ink/[0.05] px-1.5 py-0.5 font-mono text-[10px]">{f} ← {h.join(" + ")}</code>)}</div>}
              {d.warnings?.map((w) => <div key={w} className="mt-1 text-watch">{w}</div>)}
            </div>
          ))}

          {!!result.error_count && (
            <div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="readout">Rows that were not loaded</div>
                <Button size="sm" variant="ghost" icon={<Download size={14} />} onClick={() => saveText(result.errors_csv, "allocation_import_errors.csv")}>Errors CSV for coordinators</Button>
              </div>
              <ul className="mt-2 space-y-1 text-xs">
                {Object.entries(result.error_reasons).sort((a, b) => b[1] - a[1]).map(([k, v]) => (
                  <li key={k} className="flex justify-between gap-3"><span>{REASON_LABEL[k] ?? k}</span><span className="tnum">{v}</span></li>
                ))}
              </ul>
            </div>
          )}

          {!!result.unmatched_mentors.length && (
            <div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="readout">Mentor spellings without an email</div>
                <Button size="sm" variant="ghost" icon={<Download size={14} />} onClick={() => saveText(result.review_csv, "mentors_review.csv")}>Full mentor review CSV</Button>
              </div>
              <p className="mt-1 text-xs text-graphite">
                The mentor email decides who gets mentor access on first sign-in, so spellings are never matched automatically. Accept a suggestion or type the
                mentor's {config.data?.official_email_domain ?? "institutional"} email, then preview again. Approved spellings are remembered for future imports.
              </p>
              <div className="mt-2 max-h-72 overflow-y-auto rounded-md bg-sheet hairline">
                <table className="w-full text-xs">
                  <thead><tr className="border-b border-rule/10">{["Spelling in sheet", "Students", "Suggestion", "Mentor email"].map((h) => <th key={h} className="readout px-3 py-2 text-left font-normal">{h}</th>)}</tr></thead>
                  <tbody>
                    {result.unmatched_mentors.map((m) => (
                      <tr key={m.spelling} className="border-b border-rule/[0.06] align-top">
                        <td className="px-3 py-1.5">{m.spelling}<div className="text-graphite">{m.branches}{m.notes && ` · ${m.notes}`}</div></td>
                        <td className="tnum px-3 py-1.5">{m.students}</td>
                        <td className="px-3 py-1.5">
                          {m.suggested_email ? (
                            <button className="text-left text-pen-deep hover:underline" onClick={() => setApprovals((a) => ({ ...a, [m.spelling]: m.suggested_email }))}>
                              {m.suggested_name} <span className="text-graphite">({m.similarity})</span>
                            </button>
                          ) : <span className="text-graphite">none</span>}
                        </td>
                        <td className="px-3 py-1">
                          <Input className="h-8 min-w-[14rem] text-xs" placeholder="name@college.edu" value={approvals[m.spelling] ?? ""}
                            onChange={(e) => setApprovals((a) => ({ ...a, [m.spelling]: e.target.value.trim().toLowerCase() }))} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </motion.div>
      )}

      <Dialog open={confirm} onOpenChange={setConfirm} title="Import mentor allocations"
        description={`Creates or updates ${n(s.students)} students, ${n(s.mentors)} mentors and ${n(s.allocations)} allocations. Mentors and students with an institutional email get sign-in access with their role. Re-running the same files changes nothing.`}
        footer={<><Button variant="ghost" onClick={() => setConfirm(false)}>Cancel</Button><Button variant="ink" loading={commit.isPending} onClick={() => commit.mutate(undefined)}>Import</Button></>}>
        <p className="text-sm text-graphite">{n(result?.error_count)} rows will not be loaded; download the errors CSV first if you have not.</p>
      </Dialog>
    </Sheet>
  );
}
