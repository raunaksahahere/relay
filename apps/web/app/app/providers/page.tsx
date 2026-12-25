import type { Metadata } from "next";

import { ProvidersPage } from "@/features/providers";

export const metadata: Metadata = { title: "Providers" };

export default function Page() {
  return <ProvidersPage />;
}
