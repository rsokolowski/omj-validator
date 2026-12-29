"use client";

import { useEffect, useId, useState } from "react";
import useSWR from "swr";
import { Alert, Box, Button, CircularProgress, TextField, Typography } from "@mui/material";
import { fetchAPI } from "@/lib/api/client";
import type { DisputeView } from "@/lib/types";
import { DISPUTE_MESSAGE_MAX } from "@/lib/utils/constants";
import { countChars } from "@/lib/utils/solutionText";
import { DisputeConversation } from "./DisputeConversation";

const POLL_MS = 2500;

const isChecking = (view?: DisputeView) => view?.messages.some((m) => m.status === "checking") ?? false;

/** "została 1 wiadomość", "zostały 2 wiadomości" */
function leftText(left: number): string {
  return left === 1 ? "Została 1 wiadomość do tej oceny." : `Zostały ${left} wiadomości do tej oceny.`;
}

/**
 * "Nie zgadzam się z oceną": a message about a grade, the grader's second look
 * and - when it proposes a higher score - the wait for a person's decision.
 * Renders nothing when there is nothing to send and nothing was sent.
 * `onView` (a stable function) gets every state shown here, so the page around it
 * can keep its own score and chip in step.
 */
export function GradeDispute({
  submissionId,
  onView,
}: {
  submissionId: string;
  onView?: (view: DisputeView) => void;
}) {
  const url = `/api/submissions/${encodeURIComponent(submissionId)}/dispute`;
  const { data, mutate } = useSWR<DisputeView>(url, (key: string) => fetchAPI<DisputeView>(key), {
    // The answer takes as long as a grading; the page asks until it is there
    refreshInterval: (view) => (isChecking(view) ? POLL_MS : 0),
    revalidateOnFocus: false,
  });
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const helperId = useId();

  // From the shared SWR data, not onSuccess: that one fires only for the instance that
  // made the request, and the same grade can be open under the result and in the history
  useEffect(() => {
    if (data) onView?.(data);
  }, [data, onView]);

  if (!data) return null;

  const checking = isChecking(data);
  const last = data.messages[data.messages.length - 1];
  const failed = last?.status === "failed" ? last : null;
  const answered = data.messages.filter((m) => m.status !== "failed");
  if (!data.can_send && answered.length === 0) return null;

  const count = countChars(text.trim());
  const tooLong = count > DISPUTE_MESSAGE_MAX;

  const send = async () => {
    setSending(true);
    setError("");
    try {
      const view = await fetchAPI<DisputeView>(url, { method: "POST", body: JSON.stringify({ message: text }) });
      await mutate(view, { revalidate: false });
      setOpen(false);
      setText("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Nie udało się wysłać wiadomości.");
      // Sent from another tab, or decided meanwhile: show what is really there
      await mutate();
    } finally {
      setSending(false);
    }
  };

  return (
    <Box sx={{ mt: 2 }} data-testid="grade-dispute">
      <DisputeConversation messages={answered} />

      {/* Stays in the DOM so a screen reader announces both the wait and its end */}
      <Box role="status">
        {checking && (
          <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, mt: 1.5, color: "grey.700" }}>
            <CircularProgress size={18} aria-hidden="true" />
            <Typography variant="body2">Sprawdzam Twoją pracę jeszcze raz. Zwykle trwa to do minuty.</Typography>
          </Box>
        )}
      </Box>

      {failed && !open && (
        <Alert severity="warning" sx={{ mt: 1.5 }}>
          Nie udało się sprawdzić tej wiadomości. Nie zmniejsza liczby wiadomości do tej oceny – możesz wysłać ją jeszcze
          raz albo napisać inaczej.
        </Alert>
      )}

      {data.can_send && !open && (
        <Button
          variant="outlined"
          size="small"
          sx={{ mt: answered.length > 0 || failed ? 1.5 : 0 }}
          onClick={() => {
            setText(failed?.message ?? "");
            setError("");
            setOpen(true);
          }}
        >
          {failed ? "Spróbuj ponownie" : answered.length > 0 ? "Nadal się nie zgadzam" : "Nie zgadzam się z oceną"}
        </Button>
      )}

      {data.can_send && open && (
        <Box sx={{ mt: answered.length > 0 ? 1.5 : 0 }}>
          <TextField
            label="Z czym się nie zgadzasz?"
            placeholder="np. Uzasadnienie jest w drugiej linijce."
            value={text}
            onChange={(e) => setText(e.target.value)}
            multiline
            minRows={2}
            maxRows={8}
            fullWidth
            autoFocus
            disabled={sending}
            error={tooLong}
            slotProps={{ htmlInput: { "aria-describedby": helperId }, inputLabel: { shrink: true } }}
            sx={{ bgcolor: "background.paper" }}
          />
          <Typography
            id={helperId}
            variant="caption"
            component="p"
            sx={{ color: tooLong ? "error.main" : "grey.700", mt: 0.75 }}
          >
            {count}/{DISPUTE_MESSAGE_MAX} znaków. Liczy się to, co jest w wysłanej pracy. Ocena nie może się przez to
            obniżyć. {leftText(data.messages_left)}
          </Typography>
          {error && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {error}
            </Alert>
          )}
          <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
            <Button variant="contained" size="small" onClick={send} disabled={sending || tooLong || count < 3}>
              {sending ? "Wysyłam..." : "Wyślij"}
            </Button>
            <Button size="small" onClick={() => setOpen(false)} disabled={sending}>
              Anuluj
            </Button>
          </Box>
        </Box>
      )}
    </Box>
  );
}
