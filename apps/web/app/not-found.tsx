import Link from "next/link";

import { Logo } from "@/components/logo";
import { Button } from "@/components/ui/button";

export default function NotFound() {
  return (
    <main className="flex min-h-screen flex-col items-center justify-center gap-4 px-6 text-center">
      <Logo />
      <h1 className="text-lg font-semibold">Page not found</h1>
      <Button asChild variant="outline"><Link href="/">Go to the start page</Link></Button>
    </main>
  );
}
