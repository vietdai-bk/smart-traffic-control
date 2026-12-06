// Trạm chuyển tiếp Gemini API (kiểu OpenAI) đặt ở Mỹ: Google chặn IP của Render Singapore
// ("User location is not supported for the API use"). Backend đặt
//   GROQ_BASE_URL=https://<app>.vercel.app/<PROXY_TOKEN>/v1beta/openai
// trạm kiểm PROXY_TOKEN rồi chuyển nguyên request (kèm khoá Gemini của backend) và stream nguyên câu trả lời.
import { createHash, timingSafeEqual } from "node:crypto";

const UPSTREAM = "https://generativelanguage.googleapis.com";
const digest = (s) => createHash("sha256").update(s).digest();

export async function POST(request) {
  const expected = process.env.PROXY_TOKEN || "";
  const [token = "", ...rest] = (new URL(request.url).searchParams.get("path") || "").split("/");
  if (expected.length < 16 || !timingSafeEqual(digest(token), digest(expected))) {
    return new Response("Forbidden", { status: 403 });
  }
  const path = rest.join("/");
  if (!path.startsWith("v1beta/openai/")) return new Response("Not found", { status: 404 });
  const upstream = await fetch(`${UPSTREAM}/${path}`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      authorization: request.headers.get("authorization") || "",
    },
    body: await request.text(),
  });
  return new Response(upstream.body, {
    status: upstream.status,
    headers: { "content-type": upstream.headers.get("content-type") || "application/json" },
  });
}
