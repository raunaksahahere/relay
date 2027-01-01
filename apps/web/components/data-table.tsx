"use client";

import { type ColumnDef, flexRender, getCoreRowModel, getSortedRowModel, type RowData, type SortingState, useReactTable } from "@tanstack/react-table";
import { ArrowDown, ArrowUp, ChevronsUpDown } from "lucide-react";
import { useState } from "react";

import { cn } from "@/lib/utils";

declare module "@tanstack/react-table" {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  interface ColumnMeta<TData extends RowData, TValue> {
    align?: "right";
    className?: string;
  }
}

interface Props<T> {
  columns: ColumnDef<T, unknown>[];
  rows: T[];
  rowId: (row: T) => string;
  onRowClick?: (row: T) => void;
  rowLabel?: (row: T) => string;
  selected?: string | null;
  empty?: React.ReactNode;
  /** Server-side sorting. Without it, rows are sorted in the browser. */
  sorting?: SortingState;
  onSortingChange?: (next: SortingState) => void;
}

export function DataTable<T>({ columns, rows, rowId, onRowClick, rowLabel, selected, empty, sorting, onSortingChange }: Props<T>) {
  const [local, setLocal] = useState<SortingState>([]);
  const manual = !!onSortingChange;
  const state = sorting ?? local;
  // TanStack Table returns functions the React Compiler cannot memoize; it is not enabled here.
  // eslint-disable-next-line react-hooks/incompatible-library
  const table = useReactTable({
    data: rows, columns, getRowId: rowId, state: { sorting: state }, manualSorting: manual,
    enableSortingRemoval: !manual,
    onSortingChange: (update) => {
      const next = typeof update === "function" ? update(state) : update;
      (onSortingChange ?? setLocal)(next);
    },
    getCoreRowModel: getCoreRowModel(), getSortedRowModel: getSortedRowModel(),
  });
  if (rows.length === 0 && empty) return empty;
  return (
    <div className="relative overflow-x-auto" tabIndex={0} role="region" aria-label="Table">
      <table className="w-full border-collapse text-sm">
        <thead>
          {table.getHeaderGroups().map((group) => (
            <tr key={group.id} className="border-b">
              {group.headers.map((header) => {
                const { align, className } = header.column.columnDef.meta ?? {};
                const direction = header.column.getIsSorted();
                const Icon = direction === "asc" ? ArrowUp : direction === "desc" ? ArrowDown : ChevronsUpDown;
                const content = flexRender(header.column.columnDef.header, header.getContext());
                return (
                  <th key={header.id} scope="col" aria-sort={direction ? (direction === "asc" ? "ascending" : "descending") : undefined}
                    className={cn("h-9 px-3 text-left text-xs font-medium whitespace-nowrap text-muted-foreground first:pl-4 last:pr-4", align && "text-right", className)}>
                    {header.column.getCanSort() ? (
                      <button type="button" onClick={header.column.getToggleSortingHandler()} className={cn("inline-flex items-center gap-1 rounded-sm outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", align && "flex-row-reverse")}>
                        {content}
                        <Icon className={cn("size-3", !direction && "opacity-40")} aria-hidden />
                      </button>
                    ) : content}
                  </th>
                );
              })}
            </tr>
          ))}
        </thead>
        <tbody>
          {table.getRowModel().rows.map((row) => (
            <tr key={row.id} tabIndex={onRowClick ? 0 : undefined} aria-label={rowLabel?.(row.original)}
              data-selected={selected === row.id || undefined}
              onClick={onRowClick && ((e) => !(e.target as HTMLElement).closest("button,a,input,select,label") && onRowClick(row.original))}
              onKeyDown={onRowClick && ((e) => { if (e.key === "Enter" && e.target === e.currentTarget) onRowClick(row.original); })}
              className={cn("border-b last:border-0 data-selected:bg-accent", onRowClick && "cursor-pointer outline-none hover:bg-accent/60 focus-visible:bg-accent")}>
              {row.getVisibleCells().map((cell) => {
                const { align, className } = cell.column.columnDef.meta ?? {};
                return (
                  <td key={cell.id} className={cn("h-10 px-3 whitespace-nowrap first:pl-4 last:pr-4", align && "text-right tabular-nums", className)}>
                    {flexRender(cell.column.columnDef.cell, cell.getContext())}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
