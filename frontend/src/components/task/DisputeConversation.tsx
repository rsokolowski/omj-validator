import type { ReactNode } from "react";
import { Box, Typography } from "@mui/material";
import type { DisputeMessage } from "@/lib/types";
import { MathContent } from "@/components/ui/MathContent";

/** The line under an answer: what happens to the score. */
function outcome(m: DisputeMessage): { text: string; bg: string; color: string } | null {
  switch (m.status) {
    case "answered":
      return { text: `Ocena zostaje: ${m.score_before}.`, bg: "#f3f4f6", color: "#374151" };
    case "waiting":
      return {
        text: `Ocena na razie zostaje: ${m.score_before}. Teraz pracę obejrzy człowiek i zdecyduje.`,
        bg: "#eff6ff",
        color: "#1e40af",
      };
    case "approved":
      return {
        text: `${m.by_person ? "Pracę sprawdził człowiek. Ocena zmieniona" : "Ocena zmieniona po sprawdzeniu"}: ${m.new_score} (było ${m.score_before}).`,
        bg: "#dcfce7",
        color: "#166534",
      };
    case "rejected":
      return {
        text: `Pracę sprawdził człowiek. Ocena zostaje: ${m.score_before}.`,
        bg: "#f3f4f6",
        color: "#374151",
      };
    default:
      return null;
  }
}

function Bubble({ who, mine, children }: { who: string; mine?: boolean; children: ReactNode }) {
  return (
    <Box
      sx={{
        ml: mine ? { xs: 3, sm: 8 } : 0,
        mr: mine ? 0 : { xs: 3, sm: 8 },
        px: 2,
        py: 1.25,
        borderRadius: mine ? "12px 12px 2px 12px" : "12px 12px 12px 2px",
        bgcolor: mine ? "#dbeafe" : "background.paper",
        border: "1px solid",
        borderColor: mine ? "#bfdbfe" : "grey.200",
        color: "grey.800",
        overflowWrap: "anywhere",
        "& .math-content": { fontSize: "0.875rem" },
      }}
    >
      <Typography variant="caption" component="p" sx={{ color: "grey.700", fontWeight: 600 }}>
        {who}
      </Typography>
      {children}
    </Box>
  );
}

/** Messages about one grade and the answers to them (student and admin views). */
export function DisputeConversation({ messages, student = "Ty" }: { messages: DisputeMessage[]; student?: string }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {messages.map((m) => {
        const result = outcome(m);
        return (
          <Box key={m.id} sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
            <Bubble who={student} mine>
              <Typography variant="body2" sx={{ whiteSpace: "pre-wrap" }}>
                {m.message}
              </Typography>
            </Bubble>
            {m.answer && (
              <Bubble who="AI">
                <MathContent content={m.answer} />
              </Bubble>
            )}
            {result && (
              <Typography
                variant="body2"
                sx={{ px: 1.5, py: 1, borderRadius: 1, bgcolor: result.bg, color: result.color, fontWeight: 600 }}
              >
                {result.text}
              </Typography>
            )}
            {m.note && (
              <Bubble who="Osoba sprawdzająca">
                <MathContent content={m.note} />
              </Bubble>
            )}
          </Box>
        );
      })}
    </Box>
  );
}
