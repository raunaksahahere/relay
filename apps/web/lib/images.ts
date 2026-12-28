import type { ImageRule } from "@/types/api";

/** The gateway's defaults (apps/gateway/src/images.rs). It checks again, and has the last word. */
export const IMAGE_LIMITS = { count: 10, bytes: 5_000_000, totalBytes: 14_000_000, side: 8000 };
export const IMAGE_TYPES = ["image/png", "image/jpeg"];

export type Detail = "auto" | "low" | "high";
/** An image chosen here. It lives in memory only and is sent only with a request. */
export interface Attachment { id: string; name: string; type: string; bytes: number; width: number; height: number; url: string; detail: Detail }

export const size = (bytes: number) => (bytes < 100_000 ? `${Math.max(1, Math.round(bytes / 1000))} KB` : `${(bytes / 1e6).toFixed(1)} MB`);

/** Why a file cannot be attached, or null. */
export function fileProblem(file: Pick<File, "name" | "type" | "size">, others: Pick<Attachment, "bytes">[]): string | null {
  if (!IMAGE_TYPES.includes(file.type)) return `${file.name} is not a PNG or JPEG image`;
  if (file.size > IMAGE_LIMITS.bytes) return `${file.name} is ${size(file.size)}. The limit is ${size(IMAGE_LIMITS.bytes)} per image`;
  if (others.length >= IMAGE_LIMITS.count) return `At most ${IMAGE_LIMITS.count} images fit in a request`;
  if (others.reduce((sum, o) => sum + o.bytes, file.size) > IMAGE_LIMITS.totalBytes) return `The images together may not exceed ${size(IMAGE_LIMITS.totalBytes)}`;
  return null;
}

export async function readImage(file: File): Promise<Attachment> {
  const url = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as string);
    reader.onerror = () => reject(new Error(`${file.name} could not be read`));
    reader.readAsDataURL(file);
  });
  const { width, height } = await new Promise<{ width: number; height: number }>((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve({ width: image.naturalWidth, height: image.naturalHeight });
    image.onerror = () => reject(new Error(`${file.name} is damaged or not an image`));
    image.src = url;
  });
  if (Math.max(width, height) > IMAGE_LIMITS.side) throw new Error(`${file.name} is ${width} by ${height} pixels. The limit is ${IMAGE_LIMITS.side} per side`);
  return { id: crypto.randomUUID(), name: file.name, type: file.type, bytes: file.size, width, height, url, detail: "auto" };
}

/** The most input tokens an image may cost, by the rule the gateway applies as well. */
export function imageTokens(rule: ImageRule | null | undefined, { width, height }: { width: number; height: number }): number {
  if (!rule) return 0;
  if (rule.method === "fixed") return rule.tokens;
  const squares = Math.ceil(width / rule.size) * Math.ceil(height / rule.size);
  return Math.ceil((Math.min(squares, rule.max) * (rule.percent ?? 100)) / 100);
}

/** Examples name the place of an image instead of printing megabytes. */
export function hideImages<T>(value: T): T {
  return JSON.parse(JSON.stringify(value, (_, v: unknown) => (typeof v === "string" && v.startsWith("data:image/") ? `${v.slice(0, v.indexOf(",") + 1)}YOUR_IMAGE` : v))) as T;
}
