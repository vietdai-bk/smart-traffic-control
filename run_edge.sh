#!/usr/bin/env bash
# Nối TrafficSim ở máy này với web STCS trên Render — chỉ cần chạy:  ./run_edge.sh
#
#   1. Mở app TrafficSim cho từng cổng (bỏ qua cổng đã có sim chạy)
#   2. Đánh thức web trên Render (gói Free ngủ sau 15 phút)
#   3. Chạy edge agent: YOLO trên máy này, đẩy số liệu + ảnh lên web, nhận lệnh đèn về sim
#   Ctrl+C: dừng agent và các sim do script này mở.
#
# Lần đầu script hỏi STCS_EDGE_TOKEN (Render → Environment) và lưu vào .env.edge (không commit).
# Tuỳ chọn qua biến môi trường:
#   SIM_PORTS="9000 9001"   cổng của từng nút giao (mặc định 9000 = nút giao 1)
#   HEADLESS=1              mở sim không cửa sổ (khi GPU/màn hình lỗi)
#   STCS_SERVER=wss://...   địa chỉ web (mặc định wss://stcs-dmlt.onrender.com)
#   JPEG_WIDTH=640          ảnh nét hơn nếu upload khoẻ (mặc định 480: ~4 bộ ảnh/s với upload ~2,7 Mbps)
#   JPEG_QUALITY=70         chất lượng JPEG (mặc định 55)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND="$ROOT/backend"
SIM_DIR="${TRAFFICSIM_DIR:-$HOME/traffic_sim}"
SERVER="${STCS_SERVER:-wss://stcs-dmlt.onrender.com}"
SIM_PORTS="${SIM_PORTS:-9000}"
ENV_FILE="$ROOT/.env.edge"
LOG_DIR="$ROOT/backend/data/logs"

info() { printf "\033[1;34m[edge]\033[0m %s\n" "$*"; }
die() { printf "\033[1;31m[edge]\033[0m %s\n" "$*" >&2; exit 1; }

listening() { ss -ltn 2>/dev/null | grep -q ":$1 "; }

# ---------------------------------------------------------------- kiểm tra
[ -x "$BACKEND/.venv/bin/python" ] || die "Chưa có backend/.venv — chạy ./start.sh một lần để cài thư viện."
"$BACKEND/.venv/bin/python" -c "import ultralytics, cv2, websockets" 2>/dev/null \
  || die "Thiếu thư viện YOLO/OpenCV: $BACKEND/.venv/bin/pip install -r $BACKEND/requirements-vision.txt"
[ -x "$SIM_DIR/run_sim.sh" ] || die "Không thấy $SIM_DIR/run_sim.sh (đặt TRAFFICSIM_DIR=<thư mục traffic_sim>)."

# ---------------------------------------------------------------- khoá
[ -f "$ENV_FILE" ] && . "$ENV_FILE"
if [ -z "${STCS_EDGE_TOKEN:-}" ]; then
  read -rsp "Nhập STCS_EDGE_TOKEN (Render → dịch vụ → Environment): " STCS_EDGE_TOKEN; echo
  [ -n "$STCS_EDGE_TOKEN" ] || die "Chưa có khoá."
  (umask 077; printf 'STCS_EDGE_TOKEN=%q\n' "$STCS_EDGE_TOKEN" > "$ENV_FILE")
  info "Đã lưu khoá vào .env.edge"
fi
export STCS_EDGE_TOKEN

# ---------------------------------------------------------------- sim
mkdir -p "$LOG_DIR"
STARTED=()
cleanup() {
  for pid in "${STARTED[@]}"; do kill "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT INT TERM

SIM_ARGS=()
for port in $SIM_PORTS; do
  SIM_ARGS+=(--sim "127.0.0.1:$port")
  if listening "$port"; then
    info "TrafficSim cổng $port đã chạy sẵn"
    continue
  fi
  info "Mở TrafficSim cổng $port…"
  opts=(-port "$port"); [ "${HEADLESS:-0}" = 1 ] && opts+=(--headless)
  "$SIM_DIR/run_sim.sh" "${opts[@]}" > "$LOG_DIR/sim-$port.log" 2>&1 &
  STARTED+=($!)
  for _ in $(seq 60); do listening "$port" && break; sleep 1; done
  listening "$port" || die "Sim cổng $port không mở được sau 60 s — xem $LOG_DIR/sim-$port.log (thử HEADLESS=1)."
done

# ---------------------------------------------------------------- web
HTTP_URL="${SERVER/wss:/https:}"; HTTP_URL="${HTTP_URL/ws:/http:}"
info "Đánh thức web $HTTP_URL (gói Free có thể mất ~1 phút)…"
for _ in $(seq 30); do
  curl -fsS -m 10 "$HTTP_URL/api/system/health" >/dev/null 2>&1 && break
  sleep 5
done

# ---------------------------------------------------------------- agent
info "Chạy edge agent → $SERVER  (Ctrl+C để dừng)"
cd "$BACKEND"
.venv/bin/python -m scripts.edge_agent --server "$SERVER" "${SIM_ARGS[@]}" --jpeg-width "${JPEG_WIDTH:-480}" --jpeg-quality "${JPEG_QUALITY:-55}"
