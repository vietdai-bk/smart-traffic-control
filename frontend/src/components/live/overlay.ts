/**
 * Lớp phủ trên ảnh camera thật (MJPEG từ TrafficSim): ROI, vạch đếm và track YOLO nhận qua WebSocket.
 */
import type { FrameTrack } from "@/lib/types";

export const CLASS_NAMES = ["car", "motorbike", "bus", "truck"] as const;
// Một màu cho mọi khung: nhãn chữ đã ghi loại xe, nhiều màu chỉ gây nhiễu trên ảnh camera
export const CLASS_BOX_COLOR = ["#2563EB", "#2563EB", "#2563EB", "#2563EB"];

export function drawOverlay(
  ctx: CanvasRenderingContext2D,
  w: number,
  h: number,
  roi: number[][],
  line: number[][],
  tracks: FrameTrack[],
  showRoi: boolean,
  showBoxes: boolean,
) {
  if (showRoi && roi.length >= 3) {
    ctx.save();
    ctx.fillStyle = "rgba(37,99,235,0.10)";
    ctx.strokeStyle = "#2563EB";
    ctx.setLineDash([6, 4]);
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    roi.forEach(([x, y], i) => (i ? ctx.lineTo(x * w, y * h) : ctx.moveTo(x * w, y * h)));
    ctx.closePath();
    ctx.fill();
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.font = "600 10px JetBrains Mono, monospace";
    label(ctx, "ROI", roi[0][0] * w, roi[0][1] * h - 2, "#2563EB");
    if (line.length === 2) {
      ctx.strokeStyle = "#D97706";
      ctx.lineWidth = 2.5;
      ctx.beginPath();
      ctx.moveTo(line[0][0] * w, line[0][1] * h);
      ctx.lineTo(line[1][0] * w, line[1][1] * h);
      ctx.stroke();
      label(ctx, "VẠCH ĐẾM", line[1][0] * w + 4, line[1][1] * h + 6, "#D97706");
    }
    ctx.restore();
  }
  if (!showBoxes) return;
  ctx.save();
  ctx.font = "600 10px JetBrains Mono, monospace";
  for (const t of tracks) {
    const [id, x1, y1, x2, y2, cls, conf, stopped] = t;
    const col = CLASS_BOX_COLOR[cls] ?? "#2563EB";
    const X1 = x1 * w;
    const Y1 = y1 * h;
    const bw = (x2 - x1) * w;
    const bh = (Math.min(y2, 1) - y1) * h;
    ctx.strokeStyle = "rgba(255,255,255,0.85)";
    ctx.lineWidth = 3.5;
    ctx.strokeRect(X1, Y1, bw, bh);
    ctx.strokeStyle = col;
    ctx.lineWidth = 1.8;
    ctx.strokeRect(X1, Y1, bw, bh);
    if (bw > 14) {
      const text = `${CLASS_NAMES[cls] ?? "?"} ${conf.toFixed(2)}${bw > 46 ? ` #${id}` : ""}`;
      label(ctx, text, X1, Y1 - 1, col);
    }
    if (stopped) {
      ctx.fillStyle = "#DC2626";
      ctx.fillRect(X1 + bw - 6, Y1 + 2, 4, 4);
    }
  }
  ctx.restore();
}

/** Nhãn chữ trắng trên nền màu (đọc rõ trên khung hình sáng). */
function label(ctx: CanvasRenderingContext2D, text: string, x: number, yBottom: number, color: string) {
  const tw = ctx.measureText(text).width + 6;
  ctx.fillStyle = color;
  ctx.fillRect(x, yBottom - 12, tw, 12);
  ctx.fillStyle = "#ffffff";
  ctx.fillText(text, x + 3, yBottom - 3);
}
