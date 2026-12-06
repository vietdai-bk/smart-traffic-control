import type { FrameTrack } from "@/lib/types";

export interface MjpegPart {
  jpeg: Uint8Array;
  tracks: FrameTrack[];
}

const SEP = [13, 10, 13, 10]; // \r\n\r\n: hết phần header của một ảnh

function indexOfSep(buf: Uint8Array): number {
  for (let i = 0; i + 3 < buf.length; i++) {
    if (buf[i] === SEP[0] && buf[i + 1] === SEP[1] && buf[i + 2] === SEP[2] && buf[i + 3] === SEP[3]) return i;
  }
  return -1;
}

/** Tách luồng multipart MJPEG của /api/cameras/{id}/stream.mjpg: mỗi ảnh kèm hộp YOLO của đúng khung đó (X-Tracks). */
export async function* readMjpeg(body: ReadableStream<Uint8Array>): AsyncGenerator<MjpegPart> {
  const reader = body.getReader();
  const dec = new TextDecoder();
  let buf = new Uint8Array(0);
  try {
    for (;;) {
      const end = indexOfSep(buf);
      if (end >= 0) {
        const head = dec.decode(buf.subarray(0, end));
        const len = Number(/content-length:\s*(\d+)/i.exec(head)?.[1]);
        if (!Number.isFinite(len)) throw new Error("Luồng MJPEG thiếu Content-Length");
        const start = end + 4;
        if (buf.length >= start + len) {
          const tracks = JSON.parse(/x-tracks:\s*(.*)/i.exec(head)?.[1] ?? "[]") as FrameTrack[];
          yield { jpeg: buf.slice(start, start + len), tracks };
          buf = buf.slice(start + len);
          continue;
        }
      }
      const { done, value } = await reader.read();
      if (done) return;
      const next = new Uint8Array(buf.length + value.length);
      next.set(buf);
      next.set(value, buf.length);
      buf = next;
    }
  } finally {
    reader.releaseLock();
  }
}
