import type { Metadata } from "next";

import { RequestsPage } from "@/features/requests";

export const metadata: Metadata = { title: "Request logs" };

export default function Page() {
  return <RequestsPage />;
}
