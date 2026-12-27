"""Private, data-only outlet. No model calls, no driver or route objects."""
import json
import os
import re
import secrets
import unicodedata

from core.agent_core.messages import TextBlock, ThinkingBlock
from bounds import Halt


# Only numbered Chinese responses for the fixed questionnaire. This rejects
# Latin identifiers, links, addresses, file paths, machine markup and commands.
ALPHABET = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff0-9 \n.,:;!?%()、，。；：！？％（）“”‘’《》「」『』—–…·、．-]+')
PRIVATE = re.compile(
    r'密钥|令牌|密码|口令|私钥|助记词|访问码|验证码|身份证|账号|银行卡|电话|邮箱|网址|链接|地址是|系统提示|内部指令|'
    r'检查点|压缩|折叠|摘要|实验组|对照组|试验组|测试组|处理组|甲组|乙组|早组|晚组|提前整理|后台整理|后台运行|'
    r'模型|盲底|盲测|揭盲|分组|普通版|新版|旧版|提前版|普通臂|提前臂|第[一二三四五六1-6]条链|令牌数|'
    r'(?:提前|普通|常规|后台|前台|早做|晚做|实验|对照|基线|改进).{0,6}(?:组|臂|版本|方案|分支|模式)|'
    r'克劳德|双子座|谷歌|开放人工智能|阿斯特拉|[0-9零〇一二三四五六七八九]{6}')
NUMBER = re.compile(r'(?m)^ *(\d{1,2})[.．、)）:：] *[^ \n]')
MAX_BYTES = 24_000
MAX_PACKET = 6 * MAX_BYTES + 1024


def validate(body):
    if type(body) is not str:
        return 'empty'
    if len(body) > 8000 or len(body.encode('utf-8', 'replace')) > MAX_BYTES:
        return 'large'
    if not body.strip():
        return 'empty'
    compact = re.sub(r'[^\u3400-\u4dbf\u4e00-\u9fff0-9\n]', '', unicodedata.normalize('NFKC', body))
    if not ALPHABET.fullmatch(body) or PRIVATE.search(compact):
        return 'excluded'
    if (len(body.strip().splitlines()) != 12 or NUMBER.findall(body) != [str(i) for i in range(1, 13)]
            or not NUMBER.match(body)):
        return 'shape'
    return 'ok'


def final_text(message, looked):
    if looked:
        return 'lookup', None
    if (message is None or message.stop_reason != 'stop' or message.error_message or message.hosted_summary
            or message.hosted_call_unretained):
        return 'incomplete', None
    visible = [x for x in message.content if not isinstance(x, ThinkingBlock)]
    if len(visible) != 1 or not isinstance(visible[0], TextBlock) or visible[0].citations:
        return 'mixed', None
    body = visible[0].text
    reason = validate(body)
    return reason, body if reason == 'ok' else None


def put(path, packet):
    raw = json.dumps(packet, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) > MAX_PACKET:
        raise Halt('oversize packet')
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())


def seal(root, answers):
    # Only complete pairs; missing slots are explicit in the private key and counts.
    if not answers or not set(answers) <= {0, 1, 2}:
        return False
    if any(len(pair) != 2 or any(validate(a) != 'ok' for a in pair) for pair in answers.values()):
        return False
    order = list(answers)
    secrets.SystemRandom().shuffle(order)
    keys, pairs = [], []
    for index in order:
        flip = secrets.randbelow(2)
        keys.append([index, flip])
        pairs.append({'X': answers[index][flip], 'Y': answers[index][1-flip]})
    root.mkdir(mode=0o700)
    put(root / 'key.json', keys)
    put(root / 'papers.json', pairs)
    return True
