import type { Metadata } from "next";

import { RoutingPage } from "@/features/routing";

export const metadata: Metadata = { title: "Routing" };

export default function Page() {
  return <RoutingPage />;
}
