"use client";

import { ImagePlus, RefreshCw, X } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";

import { Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { type Attachment, type Detail, fileProblem, IMAGE_LIMITS, IMAGE_TYPES, readImage, size } from "@/lib/images";
import { cn } from "@/lib/utils";

/** Images for the next request. Choosing one sends nothing: they stay in this page's memory. */
export function useImages() {
  const [images, setImages] = useState<Attachment[]>([]);
  const [error, setError] = useState<string | null>(null);
  // Reading a file takes a moment, in which others may be added or removed.
  const latest = useRef<Attachment[]>([]);
  const set = (next: Attachment[]) => { latest.current = next; setImages(next); };
  const add = async (files: Iterable<File>, replace?: string) => {
    setError(null);
    for (const file of files) {
      try {
        const others = () => latest.current.filter((i) => i.id !== replace);
        const problem = fileProblem(file, others());
        if (problem) throw new Error(problem);
        const image = await readImage(file);
        const late = fileProblem(file, others());
        if (late) throw new Error(late);
        const there = replace && latest.current.some((i) => i.id === replace);
        set(there ? latest.current.map((i) => (i.id === replace ? { ...image, detail: i.detail } : i)) : [...latest.current, image]);
      } catch (e) {
        setError(e instanceof Error ? e.message : "The file could not be read");
        return;
      }
      if (replace) return;
    }
  };
  return {
    images, error, add,
    remove: (id: string) => { setError(null); set(latest.current.filter((i) => i.id !== id)); },
    setDetail: (id: string, detail: Detail) => set(latest.current.map((i) => (i.id === id ? { ...i, detail } : i))),
    clear: () => { setError(null); set([]); },
  };
}

/** Surrounds a prompt: images can be dropped on it, picked from a file, replaced and removed. */
export function ImageInput({ state, disabled, reason, details = true, children }: {
  state: ReturnType<typeof useImages>; disabled?: boolean; reason?: string; details?: boolean; children?: ReactNode;
}) {
  const { images, error } = state;
  const picker = useRef<HTMLInputElement>(null);
  const replacing = useRef<string | undefined>(undefined);
  const [over, setOver] = useState(false);
  const blocked = disabled || Boolean(reason);
  const pick = (id?: string) => { replacing.current = id; picker.current?.click(); };
  const total = images.reduce((sum, i) => sum + i.bytes, 0);
  return (
    <div
      className={cn("space-y-2 rounded-md", over && "outline-2 outline-offset-4 outline-primary outline-dashed")} data-testid="image-input"
      onDragOver={(e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setOver(!blocked); } }}
      onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOver(false); }}
      onDrop={(e) => { if (!e.dataTransfer.files.length) return; e.preventDefault(); setOver(false); if (!blocked) void state.add(e.dataTransfer.files); }}
    >
      {children}
      {images.length > 0 && (
        <ul className="flex flex-wrap gap-2" aria-label="Attached images">
          {images.map((i) => (
            <li key={i.id} className="flex items-center gap-2 rounded-md border bg-card p-1.5 text-xs">
              {/* eslint-disable-next-line @next/next/no-img-element -- a data URL needs no optimizer */}
              <img src={i.url} alt={i.name} className="size-11 rounded object-cover" />
              <span className="min-w-0"><span className="block max-w-32 truncate font-medium">{i.name}</span><span className="block text-muted-foreground tabular-nums">{i.width}×{i.height}, {size(i.bytes)}</span></span>
              <Select aria-label={`Detail of ${i.name}`} className="h-7 shrink-0 text-xs" disabled={disabled || !details} title={details ? "How closely the model looks at the image" : "This model has no detail setting"} value={i.detail} onChange={(e) => state.setDetail(i.id, e.target.value as Detail)}><option value="auto">Auto</option><option value="low">Low</option><option value="high">High</option></Select>
              <Button type="button" size="icon-xs" variant="ghost" disabled={disabled} aria-label={`Replace ${i.name}`} onClick={() => pick(i.id)}><RefreshCw /></Button>
              <Button type="button" size="icon-xs" variant="ghost" disabled={disabled} aria-label={`Remove ${i.name}`} onClick={() => state.remove(i.id)}><X /></Button>
            </li>
          ))}
        </ul>
      )}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
        <input ref={picker} type="file" accept={IMAGE_TYPES.join(",")} multiple hidden data-testid="image-file" onChange={(e) => { const files = [...(e.target.files ?? [])]; e.target.value = ""; if (files.length) void state.add(files, replacing.current); }} />
        <Button type="button" size="xs" variant="outline" disabled={blocked || images.length >= IMAGE_LIMITS.count} onClick={() => pick()}><ImagePlus /> Add images</Button>
        <span>{reason ?? (images.length ? `${images.length} of ${IMAGE_LIMITS.count}, ${size(total)} of ${size(IMAGE_LIMITS.totalBytes)}` : `PNG or JPEG, up to ${size(IMAGE_LIMITS.bytes)} each. Choosing one sends nothing.`)}</span>
      </div>
      {images.length > 0 && reason && <p className="text-xs text-warning">Remove the images or choose another model.</p>}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
    </div>
  );
}
