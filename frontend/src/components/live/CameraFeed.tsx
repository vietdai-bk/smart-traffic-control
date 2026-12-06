import clsx from "clsx";
import { Maximize2, Minimize2, RefreshCw, VideoOff } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { getTicket } from "@/lib/api";
import { CAM_STATUS_COLOR, DIR_LABEL, HEAD_COLOR, LEVEL_COLOR } from "@/lib/format";
import type { Direction, DirectionMetrics, FrameTrack, HeadColor } from "@/lib/types";
import { Badge, Dot } from "../ui/primitives";
import { readMjpeg } from "./mjpeg";
import { drawOverlay } from "./overlay";

export function CameraFeed({
  direction,
  metrics,
  showBoxes,
  showRoi,
  expanded,
  onToggleExpand,
  signal,
}: {
  signal: HeadColor;
  direction: Direction;
  metrics: DirectionMetrics | undefined;
  showBoxes: boolean;
  showRoi: boolean;
  expanded?: boolean;
  onToggleExpand?: () => void;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  // Hộp YOLO của đúng ảnh đang hiện: đến cùng ảnh trong luồng MJPEG, chỉ đổi khi ảnh đó đã hiện xong
  const tracksRef = useRef<FrameTrack[]>([]);
  const optsRef = useRef({ showBoxes, showRoi, metrics });
  optsRef.current = { showBoxes, showRoi, metrics };

  const cam = metrics?.camera;

  // Lớp phủ: ROI, vạch đếm, track YOLO (canvas trong suốt đặt trên ảnh camera)
  useEffect(() => {
    const canvas = canvasRef.current;
    const wrap = wrapRef.current;
    if (!canvas || !wrap) return;
    let raf = 0;
    let size = { w: 0, h: 0, dpr: 1 };

    const resize = () => {
      const r = wrap.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      size = { w: Math.max(1, Math.floor(r.width)), h: Math.max(1, Math.floor(r.height)), dpr };
      canvas.width = size.w * dpr;
      canvas.height = size.h * dpr;
      canvas.style.width = `${size.w}px`;
      canvas.style.height = `${size.h}px`;
    };
    const ro = new ResizeObserver(resize);
    ro.observe(wrap);
    resize();

    const render = () => {
      raf = requestAnimationFrame(render);
      const ctx = canvas.getContext("2d");
      const { metrics: m, showBoxes: sb, showRoi: sr } = optsRef.current;
      if (!ctx) return;
      const { w, h, dpr } = size;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (!m?.camera || m.camera.status === "OFFLINE") return;
      ctx.scale(dpr, dpr);
      drawOverlay(ctx, w, h, m.geometry.roi, m.geometry.counting_line, tracksRef.current, sr, sb);
    };
    render();
    return () => {
      cancelAnimationFrame(raf);
      ro.disconnect();
    };
  }, []);

  const status = cam?.status ?? "NO_CAMERA";
  const sig = metrics ? signal : "OFF";
  const inRoi = metrics ? Object.values(metrics.in_roi).reduce((a, b) => a + b, 0) : 0;
  const off = status === "OFFLINE";
  const camId = cam?.id;
  const wantStream = Boolean(camId != null && !off);

  // Luồng MJPEG đọc bằng fetch để lấy được hộp YOLO đi kèm từng ảnh. Vé (không đặt JWT lên URL) chỉ dùng
  // được một lần, nên rớt kết nối thì xin vé mới với độ trễ tăng dần.
  const [hasFrame, setHasFrame] = useState(false);
  useEffect(() => {
    setHasFrame(false);
    tracksRef.current = [];
    if (!wantStream || camId == null) return;
    const ctrl = new AbortController();
    let fails = 0;
    let timer = 0;
    let shown = "";
    let pending = "";
    const run = async () => {
      try {
        const t = await getTicket("stream", camId);
        const res = await fetch(`/api/cameras/${camId}/stream.mjpg?ticket=${encodeURIComponent(t)}`, { signal: ctrl.signal });
        if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
        for await (const part of readMjpeg(res.body)) {
          const img = imgRef.current;
          if (!img) continue;
          fails = 0;
          const url = URL.createObjectURL(new Blob([part.jpeg], { type: "image/jpeg" }));
          if (pending) URL.revokeObjectURL(pending); // ảnh trước chưa kịp hiện thì bỏ
          pending = url;
          img.onload = () => {
            if (shown) URL.revokeObjectURL(shown);
            shown = url;
            pending = "";
            tracksRef.current = part.tracks;
            setHasFrame(true);
          };
          img.src = url;
        }
      } catch {
        // rớt mạng / vé hết hạn: thử lại bên dưới
      }
      if (ctrl.signal.aborted) return;
      fails += 1;
      timer = window.setTimeout(run, Math.min(1000 * 2 ** Math.min(fails, 4), 15000));
    };
    run();
    return () => {
      ctrl.abort();
      window.clearTimeout(timer);
      if (shown) URL.revokeObjectURL(shown);
      if (pending) URL.revokeObjectURL(pending);
    };
  }, [wantStream, camId]);

  return (
    <div
      className={clsx(
        "group flex min-h-0 flex-col overflow-hidden rounded-card border bg-surface shadow-panel transition-all hover:border-auto/60 hover:shadow-md",
        off ? "border-stop/70 ring-1 ring-stop/30" : status === "DEGRADED" ? "border-warn/70 ring-1 ring-warn/30" : "border-line/80",
      )}
    >
      {/* Thanh thông tin trên */}
      <div className="flex items-center justify-between gap-2 border-b border-line/70 bg-panel/30 px-3 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex items-center gap-1.5 text-[13px] font-bold tracking-tight text-ink" title="Đèn tín hiệu hướng này">
            <Dot color={HEAD_COLOR[sig as HeadColor] ?? "#94A3B8"} size={10} pulse={sig === "FLASHING_YELLOW"} />
            {DIR_LABEL[direction]}
          </span>
          <span className="num truncate text-2xs font-medium text-ink-mute">
            {cam?.code ?? "Chưa gắn camera"} · {cam?.resolution ?? "—"}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <Badge color={CAM_STATUS_COLOR[status]} pulse={off}>
            {status}
          </Badge>
          {onToggleExpand && (
            <button
              onClick={onToggleExpand}
              className="rounded-ctl p-1 text-ink-mute transition-colors hover:bg-panel hover:text-ink"
              aria-label={expanded ? "Thu nhỏ" : "Phóng to camera"}
              title={expanded ? "Về lưới 2×2" : "Phóng to hướng này"}
            >
              {expanded ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
            </button>
          )}
        </div>
      </div>

      {/* Khung hình Video / Canvas */}
      <div ref={wrapRef} className="relative aspect-video w-full bg-slate-950/20">
        {cam && !off && (
          <img
            ref={imgRef}
            alt={`Camera ${cam.code}`}
            className={clsx("absolute inset-0 h-full w-full object-cover", !hasFrame && "invisible")}
          />
        )}
        <canvas ref={canvasRef} className="pointer-events-none absolute inset-0" aria-hidden="true" />
        {off && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-stop/10 p-4 text-center backdrop-blur-sm">
            <div className="flex h-12 w-12 items-center justify-center rounded-full bg-stop/20 text-stop">
              <VideoOff className="h-6 w-6" />
            </div>
            <div className="text-sm font-bold tracking-wider text-stop-ink">MẤT TÍN HIỆU CAMERA</div>
            <div className="max-w-[80%] text-xs text-ink-dim">{cam?.error ?? "Không nhận được khung hình từ thiết bị"}</div>
            {cam?.next_reconnect_in != null && (
              <div className="num mt-1 flex items-center gap-1.5 rounded-full bg-panel/80 px-2.5 py-1 text-2xs font-semibold text-ink-mute">
                <RefreshCw className="h-3 w-3 animate-spin text-auto" />
                Kết nối lại lần {cam.reconnect_attempts + 1} sau {Math.ceil(cam.next_reconnect_in)}s
              </div>
            )}
          </div>
        )}
      </div>

      {/* Thanh thông số dưới */}
      <div className="flex items-center justify-between gap-2 border-t border-line/70 bg-surface/50 px-3 py-1.5 text-2xs">
        {metrics && !off ? (
          <>
            <span className="num truncate font-medium text-ink-mute">
              <span className="font-bold text-ink">{cam?.fps.toFixed(1)}</span> fps · {((cam?.bitrate_kbps ?? 0) / 1000).toFixed(2)} Mbps · {cam?.latency_ms ?? "—"} ms
            </span>
            <span className="flex shrink-0 items-center gap-2.5">
              <span className="num font-medium text-ink-mute" title="Số xe trong ROI · độ dài hàng đợi">
                <span className="font-bold text-ink">{inRoi}</span> xe · <span className="font-bold text-ink">{metrics.queue_m.toFixed(0)}</span> m
              </span>
              <Badge color={LEVEL_COLOR[metrics.level]}>{metrics.density_smoothed.toFixed(0)}%</Badge>
            </span>
          </>
        ) : (
          <span className="text-ink-mute">{off ? "Không có dữ liệu" : "Đang chờ dữ liệu…"}</span>
        )}
      </div>
    </div>
  );
}
