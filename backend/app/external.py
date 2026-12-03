"""Cầu nối "model ở bên ngoài": vai nào được gán kết nối Claude gói Pro thì KHÔNG gọi API.

Thay vào đó mỗi lượt gọi model được xếp vào hàng chờ; Claude (Claude Desktop / Claude Code, đăng nhập bằng gói Pro) lấy ra qua
MCP server (mcp_server/studio_mcp.py), trả lời bằng văn bản hoặc yêu cầu gọi công cụ, và vòng lặp agent đi tiếp như thể đó là một
model bình thường. Nhờ vậy máy trạng thái và vòng lặp agent không phải đổi gì.

Hàng chờ nằm trong bộ nhớ: backend khởi động lại thì job tự chạy lại bước đang dở và hỏi lại.
"""
import asyncio
import json
import time
import uuid

TIMEOUT = 6 * 3600          # chờ Claude tối đa 6 giờ rồi dừng job (chủ bấm Tiếp tục khi rảnh)
REDELIVER_AFTER = 600       # đã giao mà 10 phút không trả lời (đóng chat giữa chừng) thì giao lại


class ExternalTimeout(RuntimeError):
    pass


class Broker:
    def __init__(self):
        self.pending: dict[str, dict] = {}
        self._wake: asyncio.Event | None = None
        self.last_poll = 0.0        # lần cuối có client MCP hỏi việc: để giao diện biết Claude có đang nghe không

    def _event(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    async def ask(self, role: str, messages: list[dict], tools: list[dict] | None, job_id: str | None) -> dict:
        """Xếp một lượt vào hàng chờ và đợi câu trả lời (dạng message assistant kiểu OpenAI)."""
        rid = uuid.uuid4().hex[:8]
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = {"id": rid, "role": role, "job_id": job_id, "messages": list(messages), "tools": tools or [],
                             "created": time.time(), "delivered": 0.0, "future": fut}
        self._event().set()
        try:
            return await asyncio.wait_for(fut, TIMEOUT)
        except asyncio.TimeoutError:
            raise ExternalTimeout(f"Chờ Claude (gói Pro) quá {TIMEOUT // 3600} giờ mà chưa có trả lời. Mở Claude, nhờ làm Giám đốc, rồi bấm Tiếp tục.")
        finally:
            self.pending.pop(rid, None)      # kể cả khi job bị dừng (CancelledError): không để việc mồ côi trong hàng chờ

    def _next_ready(self) -> dict | None:
        now = time.time()
        for r in sorted(self.pending.values(), key=lambda x: x["created"]):
            if not r["future"].done() and now - r["delivered"] > REDELIVER_AFTER:
                return r
        return None

    async def take(self, wait: float = 0) -> dict | None:
        """Lấy lượt đang chờ lâu nhất; nếu chưa có thì đợi tối đa `wait` giây (long-poll)."""
        self.last_poll = time.time()
        end = self.last_poll + wait
        while True:
            r = self._next_ready()
            if r:
                r["delivered"] = time.time()
                return r
            left = end - time.time()
            if left <= 0:
                return None
            ev = self._event()
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), min(left, 5))
            except asyncio.TimeoutError:
                pass
            self.last_poll = time.time()

    def reply(self, rid: str, content: str = "", tool_calls: list[dict] | None = None) -> None:
        r = self.pending.get(rid)
        if not r or r["future"].done():
            raise KeyError(rid)
        names = {t["function"]["name"] for t in r["tools"]}
        calls = []
        for i, c in enumerate(tool_calls or []):
            name, args = c.get("name"), c.get("arguments") or {}
            if name not in names:
                raise ValueError(f"Công cụ '{name}' không có ở lượt này. Cho phép: {', '.join(sorted(names)) or '(không có)'}")
            if isinstance(args, str):
                args = json.loads(args)
            calls.append({"id": f"mcp-{rid}-{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
        if not calls and not (content or "").strip():
            raise ValueError("Trả lời trống: cần content hoặc tool_calls")
        msg = {"role": "assistant", "content": content or None}
        if calls:
            msg["tool_calls"] = calls
        r["future"].set_result(msg)

    def status(self) -> dict:
        return {"pending": [{"id": r["id"], "role": r["role"], "job_id": r["job_id"], "waiting_seconds": int(time.time() - r["created"]),
                             "delivered": bool(r["delivered"])} for r in self.pending.values()],
                "listening": time.time() - self.last_poll < 90}


broker = Broker()


def render(r: dict, full: bool = False) -> str:
    """Văn bản đưa cho Claude. Lượt đầu: toàn bộ. Các lượt sau: chỉ kết quả công cụ mới (Claude đã có phần trước trong cuộc chat),
    để đỡ tốn hạn mức gói Pro. full=True gửi lại tất cả (khi mở cuộc chat mới giữa chừng)."""
    msgs = r["messages"]
    last_assistant = max((i for i, m in enumerate(msgs) if m.get("role") == "assistant"), default=-1)
    first_turn = last_assistant < 0
    shown = msgs if (full or first_turn) else msgs[last_assistant + 1:]
    out = [f"request_id: {r['id']}", f"vai bạn đang đóng: {r['role']}", f"job: {r['job_id']}"]
    if not (full or first_turn):
        out.append("(tiếp theo lượt trước; cần xem lại toàn bộ thì gọi studio_next_request với full=true và request_id này)")
    for m in shown:
        body = m.get("content")
        if isinstance(body, list):
            body = " ".join(p.get("text", "[ảnh]") for p in body if isinstance(p, dict))
        if m.get("tool_calls"):
            body = (body or "") + " " + json.dumps([c["function"] for c in m["tool_calls"]], ensure_ascii=False)
        label = {"system": "CHỈ DẪN VAI", "user": "YÊU CẦU", "tool": "KẾT QUẢ CÔNG CỤ", "assistant": "BẠN ĐÃ TRẢ LỜI"}.get(m.get("role"), m.get("role"))
        out.append(f"\n===== {label} =====\n{body or ''}")
    if r["tools"]:
        out.append("\n===== CÔNG CỤ DÙNG ĐƯỢC Ở LƯỢT NÀY (đưa vào tool_calls của studio_reply) =====")
        for t in r["tools"]:
            f = t["function"]
            out.append(f"- {f['name']}({', '.join(f['parameters']['properties'])}): {f['description']}")
    out.append("\nTrả lời bằng studio_reply(request_id, tool_calls=[{name, arguments}]) để dùng công cụ, hoặc studio_reply(request_id, content=...) "
               "khi đã xong lượt này.")
    return "\n".join(out)
