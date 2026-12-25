import type { Metadata } from "next";

import { LabPage } from "@/features/lab";

export const metadata: Metadata = { title: "Failover Lab" };

export default function Page() {
  return <LabPage />;
}
