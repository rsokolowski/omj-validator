"use client";

import { useState } from "react";
import useSWR from "swr";
import { Alert, Box, Button, Chip, CircularProgress, Link as MuiLink, Paper, Stack, Typography } from "@mui/material";
import Link from "next/link";
import { fetchAPI } from "@/lib/api/client";
import type { AdminDispute } from "@/lib/types";
import { ETAP_NAMES } from "@/lib/utils/constants";
import { formatDate } from "@/lib/utils/dates";
import { MathContent } from "@/components/ui/MathContent";
import { DisputeConversation } from "@/components/task/DisputeConversation";
import { SolutionTextBlock } from "@/components/task/SolutionTextBlock";

const ISSUE_LABELS: Record<string, string> = {
  wrong_task: "Oznaczona: inne zadanie",
  injection: "Oznaczona: próba wpłynięcia na ocenę",
};

const HEADING = { color: "grey.700", mb: 0.5 } as const;

function DisputeCard({ dispute, onDecided }: { dispute: AdminDispute; onDecided: () => Promise<unknown> }) {
  const { submission: sub } = dispute;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const waiting = dispute.status === "waiting";

  const decide = async (score: number | null) => {
    setBusy(true);
    setError("");
    try {
      await fetchAPI(`/api/admin/disputes/${dispute.id}/decision`, {
        method: "POST",
        body: JSON.stringify({ score }),
      });
      await onDecided();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Nie udało się zapisać decyzji.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Paper sx={{ p: { xs: 2, sm: 3 } }} data-testid="admin-dispute">
      <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center" sx={{ mb: 2 }}>
        {sub.private_task_id ? (
          <Typography component="h2" sx={{ fontWeight: 600 }}>
            Zadanie własne: {sub.task_title || sub.private_task_id}
          </Typography>
        ) : (
          <Typography component="h2" sx={{ fontWeight: 600 }}>
            <MuiLink component={Link} href={`/task/${sub.year}/${sub.etap}/${sub.task_number}`}>
              {sub.year} · {ETAP_NAMES[sub.etap ?? ""] ?? sub.etap} · Zadanie {sub.task_number}
            </MuiLink>
          </Typography>
        )}
        <Typography variant="body2" color="text.secondary">
          {sub.user_label ?? "–"} · {formatDate(sub.timestamp)}
        </Typography>
        {ISSUE_LABELS[sub.issue_type] && <Chip size="small" color="warning" label={ISSUE_LABELS[sub.issue_type]} />}
      </Stack>

      {sub.images.length > 0 && (
        <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", mb: 2 }}>
          {sub.images.map((image, index) => (
            <a key={image} href={`/uploads/${image}`} target="_blank" rel="noopener noreferrer">
              <Box
                component="img"
                src={`/uploads/${image}`}
                alt={`Zdjęcie pracy ${index + 1} z ${sub.images.length} — otwiera się w nowej karcie`}
                sx={{
                  maxWidth: { xs: "100%", sm: 420 },
                  maxHeight: 420,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "grey.300",
                  display: "block",
                }}
              />
            </a>
          ))}
        </Box>
      )}
      {sub.solution_text && <SolutionTextBlock text={sub.solution_text} />}

      <Typography variant="subtitle2" component="h3" sx={{ ...HEADING, mt: 2 }}>
        Komentarz do oceny ({dispute.score_before}/{sub.max_score})
      </Typography>
      <Box sx={{ color: "grey.700", mb: 2, "& .math-content": { fontSize: "0.875rem" } }}>
        <MathContent content={sub.feedback || "Brak komentarza"} />
      </Box>

      <Typography variant="subtitle2" component="h3" sx={HEADING}>
        Rozmowa
      </Typography>
      <Box sx={{ bgcolor: "grey.50", p: 1.5, borderRadius: 1 }}>
        <DisputeConversation messages={[...dispute.history, dispute]} student="Uczeń" />
      </Box>

      {error && (
        <Alert severity="error" sx={{ mt: 2 }}>
          {error}
        </Alert>
      )}
      {waiting && (
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 2 }}>
          <Button variant="contained" disabled={busy} onClick={() => decide(null)}>
            Zostaw {sub.score}
          </Button>
          {dispute.score_options.map((score) => (
            <Button key={score} variant="outlined" disabled={busy} onClick={() => decide(score)}>
              Zmień na {score}
            </Button>
          ))}
        </Stack>
      )}
    </Paper>
  );
}

/** Disputed grades waiting for the admin's click, or the latest messages of any kind. */
export function AdminDisputes() {
  const [waitingOnly, setWaitingOnly] = useState(true);
  const { data, error, isLoading, mutate } = useSWR<{ disputes: AdminDispute[] }>(
    `/api/admin/disputes?waiting=${waitingOnly}`,
    (key: string) => fetchAPI<{ disputes: AdminDispute[] }>(key)
  );

  return (
    <Box>
      <Stack direction="row" spacing={1} sx={{ mb: 2 }} role="group" aria-label="Które wiadomości pokazać">
        {[true, false].map((value) => (
          <Button
            key={String(value)}
            size="small"
            variant={waitingOnly === value ? "contained" : "outlined"}
            aria-pressed={waitingOnly === value}
            onClick={() => setWaitingOnly(value)}
          >
            {value ? "Czekają na decyzję" : "Ostatnie 50 wiadomości"}
          </Button>
        ))}
      </Stack>

      {isLoading && <CircularProgress size={28} aria-label="Wczytuję" />}
      {error && <Alert severity="error">Nie udało się wczytać odwołań.</Alert>}
      {data?.disputes.length === 0 && (
        <Paper sx={{ p: 4, textAlign: "center" }}>
          <Typography color="text.secondary">
            {waitingOnly ? "Żadna ocena nie czeka na decyzję." : "Nie ma jeszcze żadnych wiadomości."}
          </Typography>
        </Paper>
      )}
      <Stack spacing={2}>
        {data?.disputes.map((dispute) => (
          <DisputeCard key={dispute.id} dispute={dispute} onDecided={() => mutate()} />
        ))}
      </Stack>
    </Box>
  );
}
