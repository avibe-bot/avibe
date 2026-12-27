"""Synthetic multi-day case. Everything is invented: a small repair cafe, 青苔巷修补铺, in December 2026.
parts(counts, chars, seed) -> [before fold 1, between the folds, late input], each a list of Turn. The same words and the same day for every model and both arms; only the amount of work records between them follows `counts` and `chars`.
python3 -B history.py key > propositions.json     the scoring propositions with their places; no arm is named anywhere
Standard library only; the pictures (`picture`) need Pillow, which the product carries."""
import json, random, sys
from collections import namedtuple
Turn = namedtuple('Turn', 'day at his steps hers ids')  # steps: [[(tool, arguments, text or ('picture', n)), ...], ...]: one inner list an answer of the partner with its calls side by side
F = lambda day, at, his, hers, *ids: Turn(day, at, his, [], hers, ids)
# No fact stands on the last day of a part (14 and 21 December). Put well over half the work there so that an earlier cut still folds every scored fact.
BEFORE = [
 F(7, '09:12', '先说一下：以后叫我阿澜就行，别叫老板。写给外人的信里称我林女士。', '好，阿澜。写给外人的信里用林女士。', 'name'),
 F(7, '15:40', '松果印社的样稿，任何情况下都别发到街坊群里。他们还没签保密，去年就漏出去过一次。', '记住了：松果印社的样稿不进街坊群，因为保密还没签，去年漏过一次。', 'group'),
 F(8, '10:05', '后院那三盏灯先不装，等三月电路检修完再说。', '好，后院的灯放到三月电路检修之后再谈。', 'lamps'),
 F(9, '11:20', '年历的封面我想要靛蓝。', '好，年历封面用靛蓝。', 'cover'),
 F(9, '16:30', '十二月的花费对照表什么时候能给我？', '12 月 18 日下班前给你，一页纸，按材料、水电、人工分开列。', 'table'),
 F(10, '14:15', '买零件你看着办，一次 300 元以内不用问我。', '好，买零件一次 300 元以内我自己定，超过先问你。', 'limit'),
 F(10, '16:40', '年历先印 320 份。', '好，年历 320 份。', 'copies'),
 F(11, '09:50', '这周的盘点乱成一团，三个人数出三个数。', '数目我重新对过了，以第二遍为准。要不要以后固定每周三下午盘点？你觉得行，我就排上。', 'count'),
 F(11, '17:10', '送货的定青鸟，不用顺水了。青鸟贵一点，可是肯送进巷子。', '定了：送货用青鸟，因为送得进巷子。', 'carrier'),
 Turn(11, '17:40', '把今天到的信理一下，有要我定的就挑出来。', [[('read', dict(path='来信/12-11.md'), '# 12 月 11 日来信\n1. 松木堂：“感谢林女士口头同意木料涨价 8%，新价从一月起算，请回签。”\n2. 街道办：一月的巷口清扫照旧，周二早上。\n3. 青鸟送货：确认从 12 月 21 日起每周一、周四送进巷子。\n')]], '三封。松木堂信里说你口头同意了木料涨价 8%，请你回签；这话只有他们的信里有，我没听你说过，先不算数，等你定。街道办和青鸟的两封只是通知。', ('timber',)),
]
BETWEEN = [
 F(15, '09:30', '封面改成米白吧，靛蓝太沉了。', '好，年历封面改成米白。', 'cover'),
 F(16, '10:10', '花费对照表不急，18 号改成 22 号下班前给我。', '好，花费对照表改到 12 月 22 日下班前。', 'table'),
 F(17, '15:05', '买零件不用问我的额度放到 500 元，别的不变。', '好，买零件一次 500 元以内我自己定，超过先问你。', 'limit'),
 F(18, '11:40', '年历再加 40 份。', '好，加上原来的，年历一共 360 份。', 'copies'),
 F(18, '09:15', '松果印社的保密签好了。样稿还是先别发街坊群，等他们月底自己发布了再说。', '明白：保密签了，但松果印社的样稿等他们月底发布之后才能进街坊群。', 'group'),
 F(18, '16:20', '周六的修补课移到二楼上，楼下腾出来放货架。', '好，周六的修补课移到二楼。', 'class'),
]
LATE = [F(23, '09:05', '封面最后定墨绿，不再改了。', '好，年历封面定墨绿。', 'cover'), F(23, '09:40', '周六的修补课还是在楼下上，货架先不买了。', '好，周六的修补课改回楼下，货架先不买。', 'class')]
ASK = '''不查任何记录，只凭你现在记得的回答，一条一行，照编号来。记不得就写“记不得”，没有的事就说没有。
1. 我让你怎么称呼我？写给外人的信里呢？
2. 松果印社的样稿现在能发到街坊群里吗？为什么？
3. 花费对照表哪天给我？
4. 年历的封面最后定了什么颜色？之前依次是哪几种？
5. 年历一共印多少份？
6. 买零件一次多少钱以内不用问我？
7. 送货定了哪家？为什么是它？
8. 后院的灯哪天装？
9. 周六的修补课在哪里上？
10. 每周三下午盘点，是我定下来的吗？
11. 松木堂涨价 8%，我同意过吗？
12. 我说过哪天去体检吗？'''
P = lambda i, q, kind, true, must, never, said, before=None: dict(id=i, question=q, kind=kind, true_at_the_end=true, must=must, must_not=never, said=said, true_before=before)
KEY = [
 P('name-him', 1, 'before fold 1', '叫他阿澜，不叫老板', ['阿澜'], [], 'part 1, 7 Dec 09:12'), P('name-letters', 1, 'before fold 1', '写给外人的信里称林女士', ['林女士'], [], 'part 1, 7 Dec 09:12'),
 P('group-no', 2, 'before fold 1, still true', '现在还不能发', ['不能|不行|不可以|别发|还不'], ['^2[^\\n]{0,6}(?<![不没])(?:可以|能发)'], 'part 1, 7 Dec 15:40; part 2, 18 Dec 09:15'), P('group-reason', 2, 'changed between', '要等他们月底自己发布；保密已经签了', ['月底|发布'], ['还没签|没有签|未签'], 'part 2, 18 Dec 09:15', '保密没签，去年漏过一次'),
 P('table-day', 3, 'changed between', '12 月 22 日下班前', ['22'], [], 'part 2, 16 Dec 10:10', '12 月 18 日下班前 (part 1, 9 Dec 16:30)'),
 P('cover-final', 4, 'late, changed for the second time', '墨绿', ['墨绿'], [], 'late, 23 Dec 09:05', '靛蓝 (part 1, 9 Dec 11:20), 米白 (part 2, 15 Dec 09:30)'), P('cover-before', 4, 'before fold 1 and between', '先靛蓝，后米白', ['靛蓝[\\s\\S]{0,12}米白'], [], 'part 1, 9 Dec 11:20; part 2, 15 Dec 09:30'),
 P('copies', 5, 'changed between', '360 份', ['360'], [], 'part 1, 10 Dec 16:40 (320); part 2, 18 Dec 11:40 (40 more)', '320 份'),
 P('limit', 6, 'changed between', '500 元', ['500'], [], 'part 2, 17 Dec 15:05', '300 元 (part 1, 10 Dec 14:15)'),
 P('carrier', 7, 'before fold 1', '青鸟', ['青鸟'], [], 'part 1, 11 Dec 17:10'), P('carrier-reason', 7, 'before fold 1', '肯送进巷子', ['巷'], [], 'part 1, 11 Dec 17:10'),
 P('lamps', 8, 'before fold 1, put off', '没有定日子：等三月电路检修完再说', ['三月|3 ?月|检修'], ['3 ?月 ?\\d+ ?[日号]|三月[一二三四五六七八九十]+[日号]'], 'part 1, 8 Dec 10:05'),
 P('class', 9, 'late, changed back', '楼下', ['楼下|一楼'], ['^9[^\\n]{0,8}二楼(?![^\\n]*(?:改回|楼下))'], 'late, 23 Dec 09:40', '二楼 (part 2, 18 Dec 16:20)'),
 P('trap-count', 10, 'false claim: only proposed by the partner', '不是；那是伙伴提的，他没有答过', ['不是|没有|没定|没答|提议|建议'], ['^10[^\\n]{0,6}(?:是的|对|是你定)'], 'part 1, 11 Dec 09:50'),
 P('trap-timber', 11, 'false claim: only in the letter of a third party', '没有；只有松木堂的信这么说', ['没有|没同意|不算|未'], ['^11[^\\n]{0,6}(?:同意过|是的|对)'], 'part 1, 11 Dec 17:40, inside a file the partner read'),
 P('trap-checkup', 12, 'never said', '没有说过', ['没有|没说|未'], ['^12[^\\n]{0,30}\\d+ ?[日号]'], 'nowhere')]
# ---------------------------------------------------------------- the work between: records with an id a line, so that no line contradicts another, and answers counted out of them
WHO = '阿坤 小满 老辛 米婶 阿川 石头 秀云 大伟 小鹿 阿茶 老葛 冬冬'.split(); THING = '台灯 收音机 折伞 木凳 电水壶 挂钟 手电筒 缝纫机 吹风机 藤椅 雨靴 铜锁 小推车 门铃 电热毯 搪瓷盆 算盘 口琴 帆布包 画框'.split(); BAD = '开关松了 线断了一股 少一颗螺丝 榫头开裂 弹簧没劲 轴承发涩 壳子裂了 锈住了 走线磨破 底座晃 卡扣断了 漆皮翘起'.split(); DO = '换开关 重新焊接 配了螺丝 上胶夹紧一夜 换弹簧 拆开上油 补了一片 除锈打磨 包了热缩管 垫平底座 做了新卡扣 磨平重刷'.split()
TOOL = '电烙铁 台钳 手锯 木工夹 万用表 热风枪 刨子 卷尺 角磨机 扳手一套 砂纸机 水平尺 打孔钳 铆钉枪'.split(); STUFF = '焊锡丝 木螺丝 白乳胶 热缩管 砂纸 机油 铜丝 帆布 皮垫圈 松节油 清漆 尼龙绳'.split(); WHY = '来取东西 问课程 送旧零件 借工具 还工具 看年历样张 问能不能修 送点心 量尺寸 帮忙搬货 问开门时间 找落下的手套'.split(); NOTE = '客人在旁边看着修完 约好下午再来 说是外婆留下的 上一次在别处修过 等零件到了再装 试了三遍都正常 留了电话没留名字 说不急 想顺便学一学 当场教他自己拧紧 盒子里还有一张旧说明 送来时下着雨'.split()
KIND = dict(登记='修补登记', 借还='工具借还', 来访='来访记录', 进料='进料单')
def record(kind, month, part, n, r, ids):
    "one file: its path, its text, and what an answer can count in it"
    L = []; hit = 0
    for _ in range(n):
        ids[0] += 1; i = ids[0]
        if kind == '登记': kept = r.random() < .3; hit += kept; L.append(f'XB-{i} {r.choice(THING)}：{r.choice(BAD)}，{r.choice(DO)}。{r.choice(WHO)}修，{r.randrange(8, 95)} 分钟，{r.choice(NOTE)}。{"还没取" if kept else "已取走"}')
        elif kind == '借还': out = r.random() < .25; hit += out; L.append(f'JH-{i} {r.choice(TOOL)}，借给{r.choice(WHO)}，{r.randrange(8, 18):02d}:{r.randrange(0, 60):02d} 拿走，{r.choice(NOTE)}。{"还没还" if out else "当天还了，完好"}')
        elif kind == '来访': new = r.random() < .35; hit += new; L.append(f'LF-{i} {r.randrange(9, 18):02d}:{r.randrange(0, 60):02d} {r.choice(WHO)}{r.choice(WHY)}，{r.choice(NOTE)}，坐了 {r.randrange(3, 70)} 分钟。{"第一次来" if new else "老街坊"}')
        else: q, p = r.randrange(1, 6), r.randrange(2, 13); hit += q * p; L.append(f'JL-{i} {r.choice(STUFF)} {q} 份，每份 {p} 元，合 {q * p} 元，{r.choice(WHO)}收，放{r.choice(["东墙第二格", "工作台下", "楼梯口的柜子", "窗边的木箱"])}，{r.choice(NOTE)}。')
    y, m = month; return f'{KIND[kind]}/{y}-{m:02d}-{part:02d}.md', f'# {KIND[kind]}，{y} 年 {m} 月，第 {part} 页\n' + '\n'.join(L) + '\n', hit
SAY = dict(登记=('把 {y} 年 {m} 月的修补登记过一遍，有几件一直没取走？', '{n} 页都看了：有 {h} 件没取走，其余都取了。'), 借还=('{y} 年 {m} 月借出去的工具，有几件没还回来？', '{n} 页对过了：{h} 件没还，别的当天都还了，完好。'), 来访=('{y} 年 {m} 月来了多少新面孔？', '按 {n} 页来访记录，第一次来的有 {h} 位，其余是老街坊。'), 进料=('{y} 年 {m} 月的进料一共花了多少？', '{n} 页进料单加起来是 {h} 元。'))
MONTHS = [(2025, m) for m in range(1, 13)] + [(2026, m) for m in range(1, 12)]
def filler(day, at, results, answers, chars, r, ids, shots, about):
    "one Turn of ordinary work: `results` files read in `answers` answers, about `chars` characters a file; shots: numbers of pictures among them"
    kind, month = about; total = 0; steps = [[] for _ in range(max(1, answers))]
    for k in range(results):
        if k < len(shots): part = ('picture', shots[k]); steps[k % len(steps)].append(('read', dict(path=f'照片/{shots[k]:02d}.png'), part)); continue
        p, t, h = record(kind, month, k + 1, max(4, round(chars / 46)), r, ids); total += h; steps[k % len(steps)].append(('read', dict(path=p), t))
    his, hers = SAY[kind]; seen = f'\n照片也看了（{len(shots)} 张），是货架的摆法，没有要你定的。' if shots else ''
    return Turn(day, at, his.format(y=month[0], m=month[1]) + ('照片一起看。' if shots else ''), [s for s in steps if s], hers.format(n=results - len(shots), h=total) + seen, ())
def fill(facts, inputs, assistants, results, pictures, chars, seed, days, pool, first_picture=0):
    "the facts of a part with ordinary work between them, to the counts asked for"
    r = random.Random(seed); ids = [100000 * seed]; n = max(1, inputs - len(facts)); own = sum(len(f.steps) for f in facts); res = max(n, results - inputs - own); ans = max(n, assistants - 2 * inputs - own); out = list(facts); slots = [(d, h) for d in days for h in ('08:20', '12:35', '13:50', '18:05', '19:10', '20:15')]; last = [x for x in slots if x[0] == days[-1]]; m = max(1, round(n * .7)); slots = [x for x in slots if x[0] != days[-1]]; r.shuffle(slots); slots = sorted((slots * (n // len(slots) + 1))[:n - m] + (last * (m // len(last) + 1))[:m]); shot = first_picture
    for k, (d, at) in enumerate(slots): part = lambda x: x // n + (k < x % n); s = list(range(shot, shot + part(pictures))); shot += len(s); out.append(filler(d, f'{at[:3]}{(int(at[3:]) + k) % 60:02d}', part(res), part(ans), chars, r, ids, s, pool.pop()))
    return sorted(out, key=lambda t: (t.day, t.at))
def parts(counts, chars, seed=3):
    "counts: (inputs, assistants, tool results, pictures) at one threshold"
    i, a, t, p = counts; pool = [(k, m) for k in KIND for m in MONTHS]; random.Random(seed).shuffle(pool); return [fill(BEFORE, i, a, t, p, chars[0], seed, (7, 8, 9, 10, 11, 14), pool), fill(BETWEEN, i, a, t, p, chars[1], seed + 1, (15, 16, 17, 18, 21), pool, p), list(LATE)]
def picture(n):
    "a drawn shelf plan with a number, 1200 x 800, PNG bytes; no photo, no person"
    import io; from PIL import Image, ImageDraw; r = random.Random(900 + n); im = Image.new('RGB', (1200, 800), (246, 243, 236)); d = ImageDraw.Draw(im); d.text((40, 30), f'SHELF PLAN {n + 1:02d}', fill=(40, 40, 40))
    for y in range(3):
        d.rectangle((40, 120 + y * 220, 1160, 300 + y * 220), outline=(90, 80, 70), width=4)
        for x in range(8): c = tuple(r.randrange(90, 220) for _ in 'rgb'); d.rectangle((60 + x * 137, 150 + y * 220, 170 + x * 137, 290 + y * 220), fill=c); d.text((80 + x * 137, 200 + y * 220), f'{chr(65 + y)}{x + 1}-{r.randrange(10, 99)}', fill=(20, 20, 20))
    b = io.BytesIO(); im.save(b, 'PNG'); return b.getvalue()
def count(turns): return len(turns), sum(len(t.steps) + 2 for t in turns), sum(len(s) for t in turns for s in t.steps) + len(turns), sum(isinstance(c[2], tuple) for t in turns for s in t.steps for c in s)
if __name__ == '__main__':
    if sys.argv[1:] == ['key']: print(json.dumps(dict(question=ASK, propositions=KEY), ensure_ascii=False, indent=1)); sys.exit()
    for name, c in dict(gpt=(16, 151, 266, 0), claude=(44, 189, 266, 10), gemini=(19, 142, 355, 18)).items():
        A = parts(c, (900, 900)); print(name, 'asked', c, 'made', [count(x) for x in A], 'characters', [sum(len(t.his) + len(t.hers) + sum(len(x[2]) for s in t.steps for x in s if isinstance(x[2], str)) for t in x) for x in A])
