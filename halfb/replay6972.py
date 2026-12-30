#!/usr/bin/env python3
"""replay6972.py: a provider that plays back real GPT-6.3 answers of 2026-12-29, taken on heads 987bd7aec5 and fd5ba882, and breaks off where they were cut then (avibe-bot/avibe#6972, half B).
Standard library only. No key, no outbound connection. The questions and answers are made up; it logs no header and no text.
    python3 replay6972.py --port 18972 --log /tmp/probe6972/replay.jsonl [--count-command 'sh /tmp/probe6972/count.sh']
Model id: gpt-6.3-astra. Any NONEMPTY Bearer is taken, none gives 401. GET /v1/models lists the model. POST /v1/responses streams.
A scenario is chosen by a word in the LAST message of the user that holds one, and its step is read off the request itself:
  CASE-TOOL-ARGS   first output is a tool call, cut in the middle of its arguments (reported by the relay)
  CASE-TOOL-DONE   the call is whole, the end of the answer is missing (reported)
  CASE-TOOL-CLOSE  the same, but the connection simply breaks
  CASE-TEXT-ZH, CASE-TEXT-EN   text, cut once in the middle of a sentence (reported)
  CASE-TWO-ZH, CASE-TWO-EN     text, cut twice, then finished (reported)
  CASE-SEAMS-EN    the text of CASE-TWO-EN, cut twice at SYNTHETIC places: inside a word, and just after a space (reported). No model cut or went on there
  CASE-SILENT-ZH, CASE-SILENT-EN   an answer that explains the marker <silent> in its words, cut in the middle of the sentence behind it (reported)
  CASE-PAIR-ZH, CASE-PAIR-EN   an answer that gives an example `<silent>...</silent>`, cut between the two markers (reported). As the real GPT it goes on from what the
                   request holds: behind the open backtick with the whole example
  CASE-LT-ZH, CASE-LT-EN       an answer with plain comparisons, cut right behind a bare < (reported)
  CASE-LIST-ZH, CASE-LIST-EN   a list of six, cut in its third item (reported)
  CASE-CODE        a code block, cut inside a line (reported)
  CASE-INDENT      a code block, cut inside the indentation of a line (reported). As the real GPT it goes on from what the request holds: behind three spaces with the fourth, behind a line break with all four
  CASE-CLOSE-ZH    text, cut once, the connection simply breaks. Left out of #6972 on purpose: the product asks from the start again
A request without such a word, or without tools (discovery, a title, a warm-up), gets "ok" and uses nothing up. A request WITH a case that does not
ask for a stream gets 400 and uses nothing up. The log has two lines a request: what is planned, and "streamed" once the last piece has been flushed."""
import argparse, hashlib, json, re, socket, struct, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
MODEL = 'gpt-6.3-astra'
PARTS = {
 "TEXT-ZH": [
  "先慢慢开关几次门，听听是哪一个合页在吱吱响。准备一瓶缝纫机油或专用的五金润滑油，再找一块干净的抹布。用抹布把合页表面的灰",
  "尘和污垢擦干净。在合页下方垫一张纸巾，防止油滴到地板上。把油瓶的尖嘴对准合页转轴顶端的缝隙，滴上一两滴油。转轴中间各节相接的地方也可以各滴一小滴。然后慢慢地来回开关几次门，让润滑油渗进转轴里面。要是还有轻微的响声，就等几分钟再试试，必要时补一滴油。最后用抹布擦掉合页上多余的油，免得沾上灰尘。如果上完油还是吱吱响，就检查一下合页的螺丝有没有松动，门扇有没有蹭到门框。"
 ],
 "TEXT-EN": [
  "Open and close the door slowly to find out which hinge is squeaking. Get some light machine oil and a clean cloth. Wipe any dust and dirt off the hinge. Place a paper towel",
  " under the hinge to catch any drips. Apply one or two drops of oil to the top of the hinge pin. Add a small drop to each gap between the moving parts of the hinge. Open and close the door several times to spread the oil evenly. If the hinge still squeaks, wait a few minutes and add another drop if needed. Wipe away any excess oil with the cloth. If the squeak continues, check for loose hinge screws or signs that the door is rubbing against the frame."
 ],
 "TWO-ZH": [
  "先慢慢开关几次门，听听是哪一个合页在吱吱响。准备一小瓶缝纫机油或专用的五金润滑油，再找一块干净的抹布。把门打开到方便操作",
  "的角度，用抹布擦掉合页上的灰尘和旧油污。在合页下方垫一张纸巾，免得油滴到地板上。把油瓶的尖嘴对准合页转轴上各节之间的缝隙",
  "，每条缝隙滴一滴油就够了。然后缓慢地来回开关门十来次，让润滑油充分渗入转轴内部。如果还有轻微的吱吱声，可以再补一两滴油，等几分钟后试试。用抹布擦掉合页表面多余的油，以免沾上灰尘。尽量不要用家里的食用油代替润滑油，因为时间久了容易发黏。如果上完油还是响，就检查一下合页的螺丝有没有松动，转轴有没有生锈或磨损。"
 ],
 "TWO-EN": [
  "Open and close the door slowly to find out which hinge is squeaking. Get a small bottle of light machine oil and a clean cloth. Open the door wide enough to reach the hinge",
  " easily. Wipe away any dust and old grease with the cloth. Place a paper towel under the hinge to catch any drips. Put a drop of oil into each small gap between the sections",
  " of the hinge around the pin. Slowly open and close the door several times to spread the oil inside the hinge. If it still squeaks, add another drop or two and wait a few minutes. Wipe off any excess oil with the cloth so it doesn't attract dust. Test the door again to make sure it moves smoothly and quietly."
 ],
 "LIST-ZH": [
  "- 准备一瓶机械润滑油、一块干净的抹布和几张纸巾。\n- 缓慢开关几次门，找出发出吱吱声的合页。\n- 用抹布擦掉合页表面的灰尘和",
  "污垢。\n- 在合页转轴的接缝处滴上一两滴润滑油。\n- 反复开关几次门，让润滑油充分渗入转轴内部。\n- 用纸巾擦去多余的润滑油，确认开关门时不再有吱吱声。"
 ],
 "LIST-EN": [
  "- Gather some light machine oil, a clean cloth, and a few paper towels.\n- Slowly open and close the door to identify the squeaking hinge.\n- Wipe away any",
  " dust or grime from the hinge with the clean cloth.\n- Apply a drop or two of oil to the gaps between the hinge sections.\n- Open and close the door several times to distribute the oil evenly.\n- Wipe off any excess oil with a paper towel and check that the squeaking has stopped."
 ],
 "CODE": [
  "```python\nclass Shelf:\n    def __init__(self):\n        # Store items as a list of dictionaries.\n        self.items = []\n\n    def",
  " add(self, name, count):\n        # Look for an existing item with the same name.\n        for item in self.items:\n            if item[\"name\"] == name:\n                # Increase the existing count and stop searching.\n                item[\"count\"] += count\n                return\n\n        # No matching item was found, so add a new entry.\n        self.items.append({\"name\": name, \"count\": count})\n```"
 ],
 "INDENT": [
  "```python\nclass Shelf:\n   ",
  " def __init__(self):\n        # Store each item as a dictionary in a list.\n        self.items = []\n\n    def add(self, name, count):\n        # Look for an existing item with the same name.\n        for item in self.items:\n            if item[\"name\"] == name:\n                # Increase the existing count and stop searching.\n                item[\"count\"] += count\n                return\n\n        # No matching item was found, so append a new one.\n        self.items.append({\"name\": name, \"count\": count})\n```"
 ],
 "CLOSE-ZH": [
  "先把门慢慢开关几次，听听是哪一个合页在吱吱响。准备一瓶缝纫机油或者专用的金属润滑油，再找一块干净的抹布。用抹布擦掉合页表",
  "先慢慢开关几次门，听听是哪一个合页在吱吱响。准备一瓶缝纫机油或专用的合页润滑油，再找一块干净的抹布。用抹布把合页表面的灰尘和旧油污擦干净。在合页下方垫一张纸巾，防止油滴到地板上。把门打开到方便操作的角度，找到合页中间的转轴。沿着转轴顶部和各段连接处的缝隙滴上一两滴润滑油。然后缓慢地来回开关几次门，让润滑油充分渗入转轴内部。如果还有吱吱声，可以再补一两滴油，重复开关几次。等异响消失后，用抹布擦掉多余的油，免得沾上灰尘。尽量不要用家里的食用油代替润滑油，因为时间久了容易变黏，反而会影响合页转动。"
 ],
 "TOOL": [
  "还有 14 个铰链（hinges）。"
 ],
 "SEAMS-EN": [
  "Open and close the door slowly to find out which hinge is squea",
  "king. Get a small bottle of light machine oil and a clean cloth. Open the door wide enough to reach the hinge easily. Wipe away any dust and old grease with the cloth. Place ",
  "a paper towel under the hinge to catch any drips. Put a drop of oil into each small gap between the sections of the hinge around the pin. Slowly open and close the door several times to spread the oil inside the hinge. If it still squeaks, add another drop or two and wait a few minutes. Wipe off any excess oil with the cloth so it doesn't attract dust. Test the door again to make sure it moves smoothly and quietly."
 ],
 "SILENT-ZH": [
  "在 Avibe 里，`<silent>` 是一个让 Agent 保持静默",
  "的标记，用来表示当前这轮对话不需要回复。使用时，Agent 只输出 `<silent>原因</silent>`，不附加其他内容。Avibe 会移除这段内容，不向用户发送任何消息，用户也看不到标记和里面的原因。它适合处理无需通知用户的后台事件、自动化通知，或群聊中没有向 Agent 提问的消息。如果用户明确提出了问题、正在等待任务结果，或者有重要异常需要告知，就不该使用这个标记。简单来说，`<silent>` 是为了避免不必要的打扰，而不是为了回避应该给出的答复。"
 ],
 "SILENT-EN": [
  "In Avibe, the `<silent>` marker lets an",
  " agent end a turn without sending a message to the user. To use it, the agent outputs only `<silent>reason</silent>`, with no additional text. Avibe strips the entire response, so the user sees neither the marker nor the reason. It's appropriate for routine background events, automated notices, or group chat messages that don't call for a response. The agent shouldn't use `<silent>` when the user has asked a question, is waiting for a result, or needs to know about a problem. The goal is to avoid unnecessary interruptions, not to withhold useful information."
 ],
 "LT-ZH": [
  "比较两个数的大小，可以看它们在数轴上的位置。数轴上越靠右的数越大，越靠左的数越小。如果 a 在 b 的左边，就说明 a <",
  " b。如果 a 在 b 的右边，就说明 a > b。如果两个数在数轴上的位置重合，就说明 a = b。例如，3 在 5 的左边，所以 3 < 5。"
 ],
 "LT-EN": [
  "To compare two numbers, look at their positions on a number line. The number farther to the right is greater, and the number farther to the left is smaller. If a is to the left of b, then a <",
  " b. If a is to the right of b, then a > b. If both numbers are at the same point, then a = b. For example, 3 is to the left of 5, so 3 < 5."
 ],
 "PAIR-ZH": [
  "Avibe 的 `<silent>` 标记用于明确表示本轮不需要向用户发送回复。写法是将静默原因放在一对开始和结束标签之间，例如 `<silent>这是",
  "一条后台状态通知，无需回复用户。</silent>`。实际使用时，整条回复只能包含这个标记及其原因，不要添加反引号或其他文字。Avibe 会自动移除这段内容，不发送任何消息。用户既看不到标记，也看不到其中的原因。"
 ],
 "PAIR-EN": [
  "In Avibe, the `<silent>` marker indicates that no reply is needed. Write a brief reason between the opening and closing tags, for example, `<silent>This",
  " background notification requires no response.</silent>`. When using the marker, output it alone without backticks or additional text. Avibe strips the marker and its contents, so the user receives no message and sees neither the tags nor the reason."
 ]
}
CONT = 'The connection to the model was lost while writing the preceding answer'
CASE = re.compile(r'CASE-(TOOL-ARGS|TOOL-DONE|TOOL-CLOSE|TEXT-ZH|TEXT-EN|TWO-ZH|TWO-EN|SEAMS-EN|SILENT-ZH|SILENT-EN|PAIR-ZH|PAIR-EN|LT-ZH|LT-EN|LIST-ZH|LIST-EN|CODE|INDENT|CLOSE-ZH)')
COUNT = 'sh /tmp/probe6972/count.sh'
LOCK, SEEN = threading.Lock(), {}
def words(item):
    c = item.get('content'); return c if isinstance(c, str) else ' '.join(b.get('text', '') for b in c or [] if isinstance(b, dict))
def case_at(body):
    "-> (items, where the word of a case stands or None). A case needs the tools of a Turn: a title carries his words too"
    items = body.get('input'); items = [dict(role='user', content=items)] if isinstance(items, str) else items or []
    return items, next((i for i in range(len(items) - 1, -1, -1) if items[i].get('role') == 'user' and CASE.search(words(items[i])) and CONT not in words(items[i])), None) if body.get('tools') else None
def plan(body):
    "-> (case, what this step is, [text or call], how it ends): whole | reported | break | in-arguments"
    items, at = case_at(body)
    if at is None: return None, 'no case', ('text', 'ok'), 'whole'
    case = CASE.search(words(items[at]))[1]; rest = items[at + 1:]; key = hashlib.sha256(json.dumps([words(x) for x in items[:at + 1] if x.get('role') == 'user'], ensure_ascii=False).encode()).hexdigest()
    if case.startswith('TOOL'):
        if any(x.get('type') == 'function_call_output' for x in rest): return case, 'answer after the tool', ('text', PARTS['TOOL'][0]), 'whole'
        with LOCK: n = SEEN[key] = SEEN.get(key, 0) + 1
        return case, f'tool call, attempt {n}', ('call', COUNT), {'TOOL-ARGS': 'in-arguments', 'TOOL-DONE': 'reported', 'TOOL-CLOSE': 'break'}[case] if n == 1 else 'whole'
    parts = PARTS[case]; done = sum(x.get('role') == 'user' and CONT in words(x) for x in rest)
    if done:
        k = min(done, len(parts) - 1); text = parts[k]
        if case.startswith('PAIR'): kept = next((words(x) for x in reversed(rest) if x.get('role') == 'assistant'), ''); full = ''.join(parts); text = full[len(kept):] if kept and full.startswith(kept) else text
        if case == 'INDENT': kept = next((words(x) for x in reversed(rest) if x.get('role') == 'assistant'), ''); text = ('    ' if kept.endswith('\n') else ' ') + text.lstrip(' ')
        return case, f'part {k + 1} of {len(parts)}, asked to go on', ('text', text), 'whole' if k == len(parts) - 1 else 'reported'
    with LOCK: n = SEEN[key] = SEEN.get(key, 0) + 1
    if n == 1: return case, f'part 1 of {len(parts)}', ('text', parts[0]), 'break' if case == 'CLOSE-ZH' else 'reported'
    return case, f'asked from the start again, attempt {n}: the whole answer', ('text', parts[-1] if case == 'CLOSE-ZH' else ''.join(parts)), 'whole'
def frames(what, end, n):
    "the events of one answer in the Responses form; with end other than whole the last ones are missing"
    base = dict(id=f'resp_replay{n:05d}', object='response', created_at=1798239260, model=MODEL, error=None, incomplete_details=None); ev = [dict(type='response.created', response=dict(base, status='in_progress', output=[]))]; kind, text = what
    if kind == 'call':
        args = json.dumps(text if isinstance(text, dict) else dict(command=text)); item = dict(type='function_call', id=f'fc_{n}', call_id=f'call_{n}', name='bash', arguments=args, status='completed'); cut = 9 if len(args) > 500 else len(args) // 2
        ev += [dict(type='response.output_item.added', output_index=0, item=dict(item, arguments='', status='in_progress')), dict(type='response.function_call_arguments.delta', item_id=item['id'], output_index=0, delta=args[:cut])]
        if end == 'in-arguments': return ev
        ev += [dict(type='response.function_call_arguments.delta', item_id=item['id'], output_index=0, delta=args[i:i + 9]) for i in range(cut, len(args), 9)] if len(args) > 500 else [dict(type='response.function_call_arguments.delta', item_id=item['id'], output_index=0, delta=args[cut:])]
        ev += [dict(type='response.function_call_arguments.done', item_id=item['id'], output_index=0, name='bash', arguments=args), dict(type='response.output_item.done', output_index=0, item=item)]
    else:
        item = dict(type='message', id=f'msg_{n}', role='assistant', status='completed', content=[dict(type='output_text', text=text, annotations=[], logprobs=[])]); on = dict(item_id=item['id'], output_index=0, content_index=0); part = item['content'][0]
        ev += [dict(type='response.output_item.added', output_index=0, item=dict(item, content=[], status='in_progress')), dict(type='response.content_part.added', **on, part=dict(part, text=''))] + [dict(type='response.output_text.delta', **on, delta=text[i:i + 9], logprobs=[]) for i in range(0, len(text), 9)]
        if end != 'whole': return ev
        ev += [dict(type='response.output_text.done', **on, text=text, logprobs=[]), dict(type='response.content_part.done', **on, part=part), dict(type='response.output_item.done', output_index=0, item=item)]
    if end == 'whole': ev.append(dict(type='response.completed', response=dict(base, status='completed', output=[item], usage=dict(input_tokens=1000, input_tokens_details=dict(cached_tokens=0), output_tokens=100, output_tokens_details=dict(reasoning_tokens=0), total_tokens=1100))))
    return ev
def ending(end, n): return [dict(type='error', sequence_number=n, code='upstream_stream_read_error', message='upstream stream read error', param=None)] if end in ('reported', 'in-arguments') else []
def sse(e, i): return f"event: {e['type']}\ndata: {json.dumps(dict(sequence_number=i, **{k: v for k, v in e.items() if k != 'sequence_number'}), ensure_ascii=False)}\n\n".encode()
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'; log, n = None, 0
    def log_message(s, *a): pass
    def note(s, **k):
        with LOCK, open(Handler.log, 'a') as f: f.write(json.dumps(dict(at=time.strftime('%H:%M:%S'), **k), ensure_ascii=False) + '\n')
    def allowed(s):
        ok = re.fullmatch(r'Bearer \S+', s.headers.get('Authorization', '')) is not None
        if not ok: s.reply(401, dict(error=dict(message='no key', type='invalid_request_error', code='invalid_api_key')))
        return ok
    def reply(s, status, body): b = json.dumps(body).encode(); s.send_response(status); s.send_header('Content-Type', 'application/json'); s.send_header('Content-Length', str(len(b))); s.end_headers(); s.wfile.write(b)
    def do_GET(s):
        s.path = s.path.split('?')[0]
        if not s.allowed(): return
        s.note(get=s.path); s.reply(200, dict(object='list', data=[dict(id=MODEL, object='model', owned_by='replay')])) if s.path.rstrip('/') == '/v1/models' else s.reply(404, dict(error=dict(message='not here')))
    def do_POST(s):
        raw = s.rfile.read(int(s.headers.get('Content-Length') or 0))
        if not s.allowed(): return
        if s.path.split('?')[0].rstrip('/') != '/v1/responses': s.reply(404, dict(error=dict(message='not here'))); return
        body = json.loads(raw)
        if case_at(body)[1] is not None and body.get('stream') is not True: s.note(refused='a case that does not stream', bytes=len(raw)); s.reply(400, dict(error=dict(message='a case is only played as a stream', type='invalid_request_error', code='stream_required'))); return
        with LOCK: Handler.n += 1; n = Handler.n
        case, step, what, end = plan(body); ev = frames(what, end, n) + ending(end, len(frames(what, end, n))); s.note(request=n, case=case, step=step, ends=end, bytes=len(raw), items=len(body.get('input') or []), asked_to_go_on=CONT in raw.decode('utf-8', 'replace'))
        if body.get('stream') is not True: s.reply(200, frames(what, 'whole', n)[-1]['response']); s.note(request=n, answered='without a stream'); return
        s.send_response(200); s.send_header('Content-Type', 'text/event-stream'); s.send_header('Transfer-Encoding', 'chunked'); s.end_headers()
        for i, e in enumerate(ev): b = sse(e, i); s.wfile.write(b'%x\r\n%s\r\n' % (len(b), b)); s.wfile.flush(); time.sleep(.03)
        if end == 'break': s.note(request=n, streamed='broken off', events=len(ev)); s.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0)); s.connection.close(); s.close_connection = True; return
        s.wfile.write(b'0\r\n\r\n'); s.wfile.flush(); s.note(request=n, streamed='whole' if end == 'whole' else 'cut and reported', events=len(ev))
if __name__ == '__main__':
    a = argparse.ArgumentParser(); a.add_argument('--port', type=int, default=18972); a.add_argument('--log', required=True); a.add_argument('--count-command', default=COUNT); a = a.parse_args(); COUNT, Handler.log = a.count_command, a.log
    print('replay on 127.0.0.1:%d, model %s' % (a.port, MODEL), flush=True); ThreadingHTTPServer(('127.0.0.1', a.port), Handler).serve_forever()
