"""Conservative local checks for the general transcription path."""
import re
from dataclasses import replace

NUMBER = r'(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿]+(?:点[零〇一二三四五六七八九]+)?)'
UNIT = r'(?:万元|小时|分钟|公里|分|元|岁|人|米|年|次|%|％|个|天|级|万|亿|块|斤|倍)?'
BOUND = re.compile(r'(' + NUMBER + r')(' + UNIT + r')(?:及)?(以上|以下)')
NEGATIVE = re.compile(r'不(?:要|能|会|应|可|推荐|建议|需要|允许)|没(?:有|能)|禁止|不得|别买|不能买')


def _normalize_number(token):
    from transcript_organizer import spoken_numbers
    clean = token.replace('〇', '零').replace('幺', '一')
    clean = re.sub(r'两(?=[百千万亿]|$)', '二', clean)
    if clean == '两':
        clean = '二'
    parsed = spoken_numbers(clean)
    return next(iter(parsed), clean)


def _normalize_bound_key(num_text, unit_text):
    unit = unit_text.replace('％', '%')
    num = _normalize_number(num_text)
    if unit.startswith('万'):
        try:
            val = float(num) * 10000
            num = str(int(val)) if val.is_integer() else f'{val:g}'
            unit = unit[1:]
        except ValueError:
            pass
    elif unit.startswith('亿'):
        try:
            val = float(num) * 100000000
            num = str(int(val)) if val.is_integer() else f'{val:g}'
            unit = unit[1:]
        except ValueError:
            pass
    return num + unit


def qualifiers(text):
    return [(_normalize_bound_key(m[1], m[2]), m[3]) for m in BOUND.finditer(text)]


def _append_note(existing, message):
    if not message:
        return existing
    parts = [p.strip() for p in existing.split('；') if p.strip()]
    if message not in parts:
        parts.append(message)
    return '；'.join(parts)


def confirm_bounds(engine, clip, text, fast):
    """Only switch direction if the normalized number, unit and two additional passes agree."""
    import numpy as np
    from bilingual_asr import EngineError, RepetitionError
    targets = qualifiers(text)
    others = qualifiers(fast)
    if not targets or targets == others:
        return text, ''
    keys = [k for k, _ in targets]
    warning = '数值范围有差异，请核对以上或以下'
    if keys != [k for k, _ in others] or len(keys) != len(set(keys)) or len(clip) == 0:
        return text, warning
    for rate in (.90, 1.06):
        try:
            sample = np.interp(np.arange(0, len(clip), rate), np.arange(len(clip)), clip)
            check, _ = engine.decode(sample)
        except (RepetitionError, EngineError):
            return text, warning
        if qualifiers(check) != others:
            return text, warning
    agreed = dict(others)
    revised = BOUND.sub(
        lambda m: m[0][:-2] + agreed[_normalize_bound_key(m[1], m[2])],
        text,
    )
    return revised, '已交叉核对数值范围，请回听确认'


def subject_terms(text, title, nearby):
    """Require subject evidence and reject common non-academic uses."""
    if not re.search(r'考研|学硕|专硕|研招|复试', title + ' ' + text + ' ' + nearby):
        return text
    if re.search(r'复试|拟录取|专硕|学硕|录取均分|初试', text):
        text = re.sub(r'[你您]录取(?=最低|[一二三四五六七八九十百\d]+人)', '拟录取', text)
    if re.search(r'考试|初试|科目|英[一二]数[一二三]', text + ' ' + nearby):
        text = re.sub(r'(?<![零一二三四五六七八九十百\d])一([一二])(?=[、， ]?数[一二三])', r'英\1', text)
    if re.search(r'高数|数(?:学)?[一二三]|线性代数|行列式|矩阵|二次型|微积分|级数|线面积分|张宇|武忠祥|线代[九十]讲', text + ' ' + nearby):
        # Require a course collocation or a subject used as a standalone noun.
        text = re.sub(
            r'(?<!古代到)(?<!近)(?<!古今)(?<!当代和)现代'
            r'(?=(?:零?基础(?!教育|设施)|强化|专题|不要专题|太综合|就高数|我推荐|我现代|这概率|没有积分|'
            r'的话|和?概率|的行列式|应该|也学|[九十]讲|大题|学完|比高数|分支占比|也可以速成|会学的人|'
            r'也是这几个专题|也搞完|都可以|我全学|的?时候|是吧|[，。？啊嘛]|了[，。]|$))',
            '线代', text)
        text = text.replace('亿元积分', '一元积分')
        if re.search('跟|讲义|老师|强化|高数|课程', text):
            text = re.sub('[伍五吴武][中忠][祥翔]', '武忠祥', text)
    return text


def review_subjects(result, title):
    source = tuple(result)
    for i, s in enumerate(source):
        nearby = ' '.join(
            source[j].text for j in range(max(0, i - 1), min(len(source), i + 2)) if j != i
        )
        revised = subject_terms(s.text, title, nearby)
        if re.search(r'不(要|能|建议|推荐)([\u4e00-\u9fff]{1,4})[，。！,].{0,15}不是(?:全|都|全都)?不?\1', s.text):
            s = result[i] = replace(
                s,
                note=_append_note(s.note, '同段有相反表述，请结合上下文核对否定范围'),
            )
        if revised != s.text:
            result[i] = replace(
                s,
                text=revised,
                original=s.original or s.text,
                note=_append_note(s.note, '已按考研语境核对术语，请确认'),
            )
