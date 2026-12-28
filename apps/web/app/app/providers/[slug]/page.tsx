import type { Metadata } from "next";

import { ProviderDetailPage } from "@/features/providers/detail";

export const metadata: Metadata = { title: "Provider" };

export default async function Page({ params }: { params: Promise<{ slug: string }> }) {
  return <ProviderDetailPage slug={(await params).slug} />;
}
