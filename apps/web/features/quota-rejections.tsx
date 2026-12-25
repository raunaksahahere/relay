"use client";

import type { ColumnDef } from "@tanstack/react-table";
import Link from "next/link";

import { Card, CardHeader, Loaded } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { useTeamQuery } from "@/hooks/use-session";
import { dateTime, label } from "@/lib/format";
import type { Rejection } from "@/types/api";

const COLUMNS: ColumnDef<Rejection, unknown>[] = [
  { accessorKey: "created_at", header: "Time", cell: ({ row }) => <Link className="text-muted-foreground tabular-nums hover:text-foreground hover:underline" href={`/app/requests?id=${row.original.id}`}>{dateTime(row.original.created_at)}</Link> },
  { accessorKey: "error_code", header: "Reason", cell: ({ row }) => label(row.original.error_code) },
  { accessorKey: "requested_model", header: "Model", cell: ({ row }) => <span className="font-mono text-xs">{row.original.requested_model}</span> },
  { accessorKey: "message", header: "Details", enableSorting: false, cell: ({ row }) => <span className="block max-w-xl truncate text-muted-foreground" title={row.original.message}>{row.original.message}</span> },
];

export function Rejections({ path, title, empty }: { path: string; title: string; empty: string }) {
  const query = useTeamQuery<Rejection[]>(path, { refetchInterval: 15_000 });
  return (
    <Card><CardHeader title={title} /><Loaded query={query}>{(rows) => <DataTable columns={COLUMNS} rows={rows} rowId={(r) => r.id} empty={<p className="px-4 pb-5 text-sm text-muted-foreground">{empty}</p>} />}</Loaded></Card>
  );
}
