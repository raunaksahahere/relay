import type { Metadata } from "next";

import { SiteHeader } from "@/components/site-header";
import { DocsPage } from "@/features/docs";

export const metadata: Metadata = { title: "Documentation" };

export default function Page() {
  return (<><SiteHeader /><DocsPage /></>);
}
