import { Chip } from "@mui/material";
import type { DisputeState } from "@/lib/types";

const STATES: Record<DisputeState, { label: string; bg: string; color: string; border: string }> = {
  waiting: { label: "Pracę sprawdzi człowiek", bg: "#eff6ff", color: "#1e40af", border: "#bfdbfe" },
  approved: { label: "Ocena zmieniona", bg: "#dcfce7", color: "#166534", border: "#86efac" },
  rejected: { label: "Pracę sprawdził człowiek", bg: "#f3f4f6", color: "#374151", border: "#d1d5db" },
};

/** What happened to a disputed grade, next to its score in the history lists. */
export function DisputeStateChip({ state }: { state?: DisputeState | null }) {
  if (!state) return null;
  const { label, bg, color, border } = STATES[state];
  return (
    <Chip label={label} size="small" sx={{ bgcolor: bg, color, border: `1px solid ${border}`, fontWeight: 600 }} />
  );
}
