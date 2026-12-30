import { Box } from "@mui/material";
import { AdminDisputes } from "@/components/admin/AdminDisputes";
import { AdminGate } from "@/components/admin/AdminGate";
import { AdminNav } from "@/components/admin/AdminNav";
import { PageHeader } from "@/components/layout/PageHeader";

export default function AdminDisputesPage() {
  return (
    <AdminGate loginNext="/admin/disputes">
      <Box>
        <PageHeader
          title="Odwołania od ocen"
          subtitle="AI sprawdziła pracę ponownie i nie zmieniła oceny, a uczeń nadal się nie zgadza. Decyzja należy do Ciebie. Gdy AI przyzna uczniowi rację, ocena zmienia się od razu."
        >
          <AdminNav current="/admin/disputes" />
        </PageHeader>
        <AdminDisputes />
      </Box>
    </AdminGate>
  );
}
