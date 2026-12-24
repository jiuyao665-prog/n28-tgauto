"""Adapters for the two supplied HTML pages, using only settled draws."""
from functools import lru_cache
from group_kill_additions import _to_fixed, _mulberry32_first, _digit_sum

ALGORITHMS = (("qingshui_bit", "清水·加拿大28"), ("muhai_combo", "木海组合杀"))
_TYPES = ('小双', '小单', '大双', '大单')
_OPPOSITE = {'小双':'大单', '大单':'小双', '小单':'大双', '大双':'小单'}
_KSEQ = ((0,3,9,12,15,18,21,24,27),(1,4,7,10,13,16,19,22,25),(2,5,8,11,14,17,20,23,26))
_TSEQ = ((0,4,6,9,12,15,18,21,24,27),_KSEQ[1],_KSEQ[2])
_SAME = {'小双':('小双','大双','大单'), '小单':('小单','大单','大双'), '大双':('大双','小双','小单'), '大单':('大单','小单','小双')}
_DIFF = {'小双':('小双','小单','大单'), '小单':('小单','小双','大双'), '大双':('大双','大单','小单'), '大单':('大单','大双','小双')}
_TDIFF = dict(_DIFF, 大单=('大单','大双','小单'))
_NONE = {'小双':('小双','小单','大双'), '小单':('小单','小双','大单'), '大双':('大双','小双','大单'), '大单':('大单','大双','小单')}
# Filled from the original JavaScript loop; preserves its floating point bounds and order.
_POOL = ((0, 0.2), (0, 0.25), (0, 0.3), (0, 0.35), (0, 0.4), (0, 0.45), (0, 0.5), (0.05, 0.25), (0.05, 0.3), (0.05, 0.35), (0.05, 0.4), (0.05, 0.45), (0.05, 0.5), (0.05, 0.55), (0.1, 0.3), (0.1, 0.35), (0.1, 0.4), (0.1, 0.45), (0.1, 0.5), (0.1, 0.55), (0.15, 0.35), (0.15, 0.4), (0.15, 0.45), (0.15, 0.5), (0.15, 0.55), (0.15, 0.6), (0.2, 0.4), (0.2, 0.45), (0.2, 0.5), (0.2, 0.55), (0.2, 0.6), (0.2, 0.65), (0.25, 0.45), (0.25, 0.5), (0.25, 0.55), (0.25, 0.6), (0.25, 0.65), (0.25, 0.7), (0.3, 0.5), (0.3, 0.55), (0.3, 0.6), (0.3, 0.65), (0.3, 0.7), (0.3, 0.75), (0.35, 0.55), (0.35, 0.6), (0.35, 0.65), (0.35, 0.7), (0.35, 0.75), (0.35, 0.8), (0.4, 0.6), (0.4, 0.65), (0.4, 0.7), (0.4, 0.75), (0.4, 0.8), (0.4, 0.85), (0.45, 0.65), (0.45, 0.7), (0.45, 0.75), (0.45, 0.8), (0.45, 0.85), (0.45, 0.9), (0.5, 0.7), (0.5, 0.75), (0.5, 0.8), (0.5, 0.85), (0.5, 0.9), (0.5, 0.95), (0.55, 0.75), (0.55, 0.8), (0.55, 0.85), (0.55, 0.9), (0.55, 0.95), (0.6, 0.8), (0.6, 0.85), (0.6, 0.9), (0.6, 0.95), (0.65, 0.85), (0.65, 0.9), (0.65, 0.95), (0.7, 0.9), (0.7, 0.95), (0.75, 0.95))


def _type(total):
    return ('小' if total < 14 else '大') + ('双' if total % 2 == 0 else '单')


def _same(a, b, sequences):
    return any(a in seq and b in seq for seq in sequences)


def _random_n(seed, count):
    return _mulberry32_first(seed + (count - 1) * 0x6D2B79F5)


@lru_cache(maxsize=32768)
def _groups(row, index, three=False):
    issue, a, b, c = row
    total = a + b + c
    lo, hi = _POOL[index]
    if three:
        value = _random_n(issue * 1000 + a * 100 + b * 10 + c, max(a,b,c,1))
        rand = float(_to_fixed(value * (hi - lo) + lo, 8))
        digits = tuple(map(int, _to_fixed(rand * total, 10).split('.')[1][:3]))
        rules = (_SAME if _same(sum(digits),total,_TSEQ) else _TDIFF) if set(digits).intersection((a,b,c)) else _NONE
        return rules[_type(total)]
    rand = float(_to_fixed(_mulberry32_first(issue) * (hi - lo) + lo, 8))
    rounded = _to_fixed(rand * total, 3).rstrip('0').rstrip('.')
    shape = _type(_digit_sum(rounded))
    prefix = _digit_sum(_to_fixed(rand,8).split('.')[1][:3])
    return (_SAME if _same(prefix,total,_KSEQ) else _DIFF)[shape]


def _score(history, index, count, three=False):
    segment = history[:count+1]
    correct = sum(1 for actual, prior in zip(segment,segment[1:])
                  if sum(actual[1:]) in (13,14) or _type(sum(actual[1:])) in _groups(prior,index,three))
    size = max(0,len(segment)-1)
    accuracy = float(_to_fixed(correct / size * 100,2)) if size else 0
    return correct,accuracy


@lru_cache(maxsize=4096)
def _pct2(c, sz):
    return float(_to_fixed(c / sz * 100, 2)) if sz > 0 else 0


def _score_fast(history, is_1314, types, index, count, three=False):
    size = min(count, len(history) - 1)
    if size <= 0:
        return 0, 0
    correct = 0
    for k in range(size):
        if is_1314[k] or types[k] in _groups(history[k + 1], index, three):
            correct += 1
    return correct, _pct2(correct, size)


@lru_cache(maxsize=2048)
def _muhai(history):
    # Source history is newest first and limited to 60 draws.
    sums = [r[1] + r[2] + r[3] for r in history]
    is_1314 = [s in (13, 14) for s in sums]
    types = [_type(s) for s in sums]
    n_pool = len(_POOL)
    h20_len = min(20, len(history))
    s10 = min(10, h20_len - 1)
    s7 = min(7, h20_len - 1)
    s3 = min(3, h20_len - 1)

    scores = {}
    for i in range(n_pool):
        c = 0
        for k in range(s10):
            if is_1314[k] or types[k] in _groups(history[k + 1], i, False):
                c += 1
        scores[i] = _pct2(c, s10)
    ten = sorted(scores, key=lambda i: (-scores[i], *_POOL[i]))[:10]
    seven = {i: _score_fast(history, is_1314, types, i, s7, False)[1] for i in ten}
    top = sorted(ten, key=lambda i: (-seven[i], -scores[i], *_POOL[i]))[:5]
    three = {i: _score_fast(history, is_1314, types, i, s3, False)[1] for i in top}
    index = min(top, key=lambda i: (-three[i], -seven[i], -scores[i], *_POOL[i]))
    origin = next(t for t in _TYPES if t not in _groups(history[0], index))

    # 一次遍历同时算出 short(10)/mid(20)/long(50)，避免重复计算前 10/20 期命中
    max_sz = min(50, len(history) - 1)
    sz10 = min(10, max_sz)
    sz20 = min(20, max_sz)
    sz50 = max_sz
    res_short = []
    res_mid = []
    res_long = []
    for i in range(n_pool):
        c = 0
        c10 = 0
        c20 = 0
        for k in range(sz50):
            if is_1314[k] or types[k] in _groups(history[k + 1], i, True):
                c += 1
            k1 = k + 1
            if k1 == sz10:
                c10 = c
            if k1 == sz20:
                c20 = c
        c50 = c
        a10 = _pct2(c10, sz10)
        a20 = _pct2(c20, sz20)
        a50 = _pct2(c50, sz50)
        res_short.append((i, c10, a10))
        res_mid.append((i, c20, a20))
        res_long.append((i, c50, a50))

    periods = []
    for name, results in (('short', res_short), ('mid', res_mid), ('long', res_long)):
        best = min(results, key=lambda x: (-x[1], -x[2], _POOL[x[0]][0]))
        periods.append((name, *best))
    key, idx, correct, accuracy = min(periods, key=lambda x: (-x[2], -x[3]))
    groups = _groups(history[0], idx, True)
    final = origin if origin in groups else _OPPOSITE[origin]
    return final, index, idx, key, origin


def _rows(rows, end, count):
    result=[]
    for row in reversed(rows[max(0,end-count):end]):
        nums=tuple(int(row[k]) for k in 'abc')
        if any(n<0 or n>9 for n in nums):
            raise ValueError('invalid digit')
        issue=int(row['issue'])
        if issue<0 or issue*1000+999>2**53-1:
            raise ValueError('invalid issue')
        result.append((issue,*nums))
    return tuple(result)


def predict(key, rows, end):
    needed=5 if key=='qingshui_bit' else 2
    if end<needed:
        return None,'有效历史数据不足 %d 期'%needed
    try:
        history=_rows(rows,end,5 if key=='qingshui_bit' else 60)
    except (KeyError,TypeError,ValueError,OverflowError):
        return None,'开奖数据不完整或期号无效'
    if key=='qingshui_bit':
        cur,prev,_,third,fourth=history
        total=sum(x+y if x+y<=9 else abs(x-y) for x,y in zip(prev[1:],cur[1:]))
        total+=abs(sum(third[1:])%10-sum(fourth[1:])%10)
        return _OPPOSITE[_type(total)],'原页位运算杀组；三门与双组推荐不混作杀组'
    final,i,j,period,origin=_muhai(history)
    return final,'原页最终联动杀组；区间 %s–%s；三门 %s；大厅结算不将 13/14 额外计为命中'%(*_POOL[i],period)
