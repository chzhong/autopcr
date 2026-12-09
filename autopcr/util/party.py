import re
from dataclasses import dataclass

from .pcr_data import get_id_from_name


PARTY_LABEL_IDS = {
    label: index
    for index, label in enumerate((
        '无', '冒险', '活动', '竞技场', '行会', '地下城', '露娜之塔',
        '好友对战', '训练场', '次元断层', '斗技场', '深域关卡', '深渊讨伐战',
    ))
}
DEFAULT_PARTY_LABEL = '行会'
PARTY_LABEL_CHOICES = [*PARTY_LABEL_IDS, '自动']
PARTY_LABEL_ALIASES = {
    '会战': '行会', '公会战': '行会', '工会战': '行会',
    'jjc': '竞技场', 'pjjc': '竞技场',
    '深渊': '深渊讨伐战', '讨伐战': '深渊讨伐战', '深域': '深域关卡',
}
PARTY_TAB_COUNT = 5
PARTIES_PER_TAB = 20

_BOSS_NUMBER = r'[ABCDE]?[12345一二三四五壹贰叁肆伍]'
_AUTO_LABEL_RULES = [
    (rf'^{_BOSS_NUMBER}王', '行会'),
    (r'^(?:防守|进攻|盲打)', '竞技场'),
    (r'前哨|^EX\s*[123左中右]', '深渊讨伐战'),
    (r'斗技场|^斗\d', '斗技场'),
    (r'活动|SP\+?', '活动'),
    (r'^[火水风光暗]\s*(?:\d+|道中|\(道中\)|（道中）)', '深域关卡'),
    (r'^主线', '冒险'),
    # Bare numbers are less specific than content names such as 1号前哨.
    (rf'^{_BOSS_NUMBER}', '行会'),
]


def normalize_party_label(label: str) -> str:
    label = label.strip().casefold()
    return PARTY_LABEL_ALIASES.get(label, label)


def party_label_id(label: str, title: str) -> int:
    if label == '自动':
        label = next((match for pattern, match in _AUTO_LABEL_RULES if re.search(pattern, title, re.I)),
                     DEFAULT_PARTY_LABEL)
    return PARTY_LABEL_IDS[label]


def parse_party_member(token: str) -> tuple[int, int | None] | None:
    unit = get_id_from_name(token)
    if unit:
        return unit * 100 + 1, None
    if len(token) > 1 and token[0].isdecimal():
        unit = get_id_from_name(token[1:])
        if unit:
            return unit * 100 + 1, int(token[0])
    return None


@dataclass(frozen=True)
class PartyCommand:
    tab: int
    slot: int
    label: str
    to_max: bool
    teams_text: str


def party_command_tail(raw_text: str, remaining_tokens: list[str]) -> str:
    # The bot has consumed the command and account. Find their end in the
    # original text so a blank first team line still occupies a slot.
    spans = list(re.finditer(r'\S+', raw_text))
    first = len(spans) - len(remaining_tokens)
    start = spans[first - 1].end() if first > 0 else 0
    if remaining_tokens and spans[first].group() != remaining_tokens[0]:
        # The command may be directly attached to its first argument.
        start = spans[first].end() - len(remaining_tokens[0])

    return raw_text[start:]


def parse_party_command(raw_text: str, remaining_tokens: list[str]) -> PartyCommand:
    header, _, body = party_command_tail(raw_text, remaining_tokens).partition('\n')
    words = list(re.finditer(r'\S+', header))
    index = 0
    tab, slot = 1, 1
    if index < len(words) and re.fullmatch(r'[+-]?\d+', words[index].group()):
        tab = int(words[index].group())
        index += 1
    if index < len(words) and re.fullmatch(r'[+-]?\d+', words[index].group()):
        slot = int(words[index].group())
        index += 1
    if not (1 <= tab <= PARTY_TAB_COUNT and 1 <= slot <= PARTIES_PER_TAB):
        raise ValueError('初始面板须为 1～5，初始队伍须为 1～20')

    label = DEFAULT_PARTY_LABEL
    if index < len(words):
        candidate = normalize_party_label(words[index].group())
        if candidate in PARTY_LABEL_CHOICES:
            label = candidate
            index += 1
    to_max = index < len(words) and words[index].group() == '拉满'
    if to_max:
        index += 1

    if index < len(words):
        # Retain old commands with the first team on the command line.
        first_team_token = words[index].group()
        if (index == len(words) - 1 and first_team_token.upper() not in ('SKIP', 'CLEAR', 'RESET')
                and not any(colon in first_team_token for colon in ':：')
                and parse_party_member(first_team_token) is None):
            raise ValueError(f'未知队伍标签「{first_team_token}」')
        inline_team = header[words[index].start():].rstrip('\r')
        body = inline_team + '\n' + body if body else inline_team

    return PartyCommand(tab, slot, label, to_max, body)
