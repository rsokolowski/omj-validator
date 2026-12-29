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
          subtitle="Uczeń nie zgodził się z oceną, a AI proponuje wyższą. Ocena zmieni się dopiero po Twojej decyzji."
        >
          <AdminNav current="/admin/disputes" />
        </PageHeader>
        <AdminDisputes />
      </Box>
    </AdminGate>
  );
}
