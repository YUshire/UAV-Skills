"""Zero-dependency Traditional-to-Simplified and GB2312 phonetic fuzzy matcher for geo_library places."""

from __future__ import annotations

import bisect
import difflib
import re
from typing import Any

# Compact Traditional -> Simplified table covering geo_library and military terms
_T2S = str.maketrans('萬與專業東豐義烏樂鄉書爭雲侖倉體偵儲蘭關興養內岡軍鳳擊動區華衛衞廠廳縣發臺號後員團園圍國圖圓場壢壯處備復頭學寧宮對導壽嶼崗島嶺峽巒峯崙師帶幹廣莊庫應彈強歸總恆戰擔揮據鬥舊術機楊樞棧棟樹慄橋樓歡氣匯漢湯測灣滾滿灘潛爐點煥營愛獅電監碼祿簡結紀紐線練給繼綠網羅羣聯勝台艦蘆蘇藥蓮鶯補裝觀視訓訊試購貴車轄邊達運遠連邏裡裏鑾鋒鎮門隊陽陣陸韋順預風飛飯館馬駐驕驗魚雞鵝鵬鷹麥龍龜', '万与专业东丰义乌乐乡书争云仑仓体侦储兰关兴养内冈军凤击动区华卫卫厂厅县发台号后员团园围国图圆场坜壮处备复头学宁宫对导寿屿岗岛岭峡峦峰仑师带干广庄库应弹强归总恒战担挥据斗旧术机杨枢栈栋树栗桥楼欢气汇汉汤测湾滚满滩潜炉点焕营爱狮电监码禄简结纪纽线练给继绿网罗群联胜台舰芦苏药莲莺补装观视训讯试购贵车辖边达运远连逻里里銮锋镇门队阳阵陆韦顺预风飞饭馆马驻骄验鱼鸡鹅鹏鹰麦龙龟')

# GB2312 Level-1 (3755 common Hanzi) pinyin run-length boundaries (code = b1*256 + b2)
_GB_CODES = [45217, 45219, 45232, 45241, 45244, 45253, 45271, 45279, 45294, 45306, 45310, 45473, 45485, 45500, 45504, 45510, 45529, 45530, 45534, 45546, 45550, 45554, 45560, 45731, 45748, 45749, 45750, 45751, 45752, 45761, 45762, 45773, 45780, 45785, 45790, 45795, 45797, 45808, 45811, 45812, 45813, 45821, 45988, 45989, 45996, 46005, 46011, 46021, 46036, 46039, 46040, 46052, 46057, 46069, 46247, 46248, 46255, 46261, 46266, 46273, 46275, 46287, 46293, 46294, 46298, 46301, 46309, 46312, 46318, 46324, 46498, 46513, 46518, 46530, 46533, 46540, 46559, 46575, 46584, 46753, 46762, 46763, 46773, 46781, 46795, 46801, 46805, 46814, 46826, 46839, 46840, 47010, 47018, 47035, 47046, 47058, 47073, 47088, 47089, 47090, 47276, 47277, 47297, 47299, 47305, 47316, 47325, 47335, 47346, 47347, 47352, 47353, 47355, 47524, 47539, 47548, 47566, 47572, 47575, 47586, 47589, 47605, 47608, 47614, 47777, 47784, 47803, 47806, 47815, 47825, 47826, 47833, 47835, 47839, 47844, 47853, 47860, 48040, 48049, 48054, 48057, 48058, 48068, 48082, 48103, 48109, 48119, 48334, 48351, 48375, 48376, 48553, 48566, 48576, 48577, 48594, 48603, 48604, 48613, 48614, 48621, 48803, 48828, 48830, 48847, 48872, 48879, 48889, 49062, 49065, 49066, 49071, 49077, 49084, 49088, 49103, 49107, 49109, 49113, 49117, 49124, 49129, 49133, 49135, 49143, 49150, 49313, 49316, 49320, 49324, 49331, 49334, 49349, 49356, 49365, 49366, 49367, 49375, 49376, 49378, 49381, 49577, 49578, 49592, 49603, 49610, 49611, 49612, 49616, 49621, 49633, 49647, 49658, 49829, 49835, 49855, 49869, 49875, 49877, 49884, 49896, 49905, 49911, 50082, 50088, 50100, 50101, 50117, 50120, 50128, 50142, 50151, 50159, 50161, 50167, 50173, 50174, 50353, 50356, 50371, 50378, 50383, 50386, 50387, 50392, 50393, 50395, 50396, 50397, 50408, 50415, 50417, 50419, 50426, 50427, 50595, 50599, 50603, 50606, 50607, 50608, 50610, 50614, 50615, 50622, 50628, 50634, 50642, 50647, 50654, 50663, 50665, 50679, 50858, 50862, 50866, 50868, 50873, 50882, 50890, 50891, 50906, 50942, 51107, 51129, 51137, 51152, 51153, 51154, 51157, 51168, 51181, 51183, 51191, 51366, 51377, 51378, 51379, 51385, 51387, 51391, 51396, 51399, 51401, 51411, 51413, 51414, 51424, 51427, 51437, 51439, 51442, 51444, 51446, 51449, 51453, 51619, 51622, 51626, 51629, 51630, 51631, 51640, 51642, 51658, 51666, 51677, 51689, 51705, 51878, 51890, 51891, 51925, 51935, 52130, 52132, 52136, 52138, 52141, 52145, 52149, 52153, 52165, 52166, 52167, 52169, 52177, 52181, 52193, 52196, 52207, 52210, 52218, 52389, 52398, 52416, 52429, 52440, 52441, 52445, 52460, 52468, 52473, 52476, 52648, 52661, 52665, 52676, 52678, 52684, 52687, 52698, 52705, 52707, 52724, 52734, 52929, 52939, 52942, 52951, 52980, 53177, 53187, 53188, 53190, 53216, 53236, 53239, 53240, 53416, 53437, 53447, 53462, 53469, 53478, 53491, 53492, 53497, 53669, 53675, 53689, 53705, 53738, 53755, 53932, 53947, 54000, 54178, 54196, 54197, 54212, 54232, 54261, 54262, 54439, 54459, 54463, 54464, 54469, 54481, 54484, 54491, 54495, 54498, 54512, 54516, 54517, 54518, 54520, 54521, 54522, 54526, 54689, 54694, 54695, 54698, 54704, 54711, 54712, 54721, 54736, 54746, 54756, 54772, 54945, 54946, 54949, 54992, 55003, 55017, 55205, 55206, 55207, 55208, 55214, 55221, 55222, 55227, 55229, 55233, 55234, 55237, 55238, 55240, 55248, 55249, 55255, 55262, 55266, 55274, 55276, 55280, 55282, 55285, 55286]
_GB_PYS = ['a', 'ai', 'an', 'ang', 'ao', 'ba', 'bai', 'ban', 'bang', 'bao', 'bo', 'bao', 'bei', 'ben', 'beng', 'bi', 'pi', 'bi', 'bian', 'biao', 'bie', 'bin', 'bing', 'bo', 'po', 'bo', 'bu', 'bo', 'bu', 'ca', 'cai', 'can', 'cang', 'cao', 'ce', 'ceng', 'cha', 'chai', 'chan', 'can', 'chan', 'chang', 'zhang', 'chang', 'chao', 'che', 'chen', 'cheng', 'chi', 'shi', 'chi', 'chong', 'chou', 'chu', 'chuai', 'chuan', 'chuang', 'chui', 'chun', 'chuo', 'ci', 'cong', 'cou', 'cu', 'cuan', 'cui', 'cun', 'cuo', 'da', 'dai', 'dan', 'dang', 'dao', 'de', 'deng', 'di', 'dian', 'diao', 'die', 'ding', 'diu', 'dong', 'dou', 'du', 'duan', 'dui', 'dun', 'duo', 'e', 'en', 'er', 'fa', 'fan', 'fang', 'fei', 'fen', 'feng', 'fu', 'fou', 'fu', 'pu', 'fu', 'ga', 'gai', 'gan', 'gang', 'gao', 'ge', 'ha', 'ge', 'gei', 'gen', 'geng', 'gong', 'gou', 'gu', 'gua', 'guai', 'guan', 'guang', 'gui', 'gun', 'guo', 'ha', 'hai', 'han', 'hang', 'hao', 'he', 'hao', 'he', 'hei', 'hen', 'heng', 'hong', 'hou', 'hu', 'hua', 'huai', 'huan', 'hai', 'huan', 'huang', 'hui', 'hun', 'huo', 'ji', 'jia', 'jian', 'kan', 'jian', 'jiang', 'jiao', 'jue', 'jiao', 'jie', 'ju', 'jie', 'ji', 'jie', 'jin', 'jing', 'jiong', 'jiu', 'ju', 'juan', 'jue', 'jun', 'ka', 'ge', 'kai', 'kan', 'kang', 'kao', 'ke', 'ken', 'keng', 'kong', 'kou', 'ku', 'kua', 'kuai', 'kuan', 'kuang', 'kui', 'gui', 'kui', 'kun', 'kuo', 'la', 'lai', 'lan', 'lang', 'lao', 'lei', 'le', 'lei', 'le', 'lei', 'leng', 'li', 'lia', 'lian', 'liang', 'liao', 'lao', 'le', 'liao', 'lie', 'lin', 'ling', 'liu', 'long', 'lou', 'lu', 'lv', 'luan', 'lve', 'lun', 'luo', 'ma', 'mai', 'man', 'mang', 'mao', 'me', 'mei', 'men', 'meng', 'mi', 'mian', 'miao', 'mie', 'min', 'ming', 'miu', 'mo', 'mou', 'mu', 'na', 'nai', 'nan', 'nang', 'nao', 'ne', 'nei', 'nen', 'neng', 'ni', 'nian', 'niang', 'niao', 'nie', 'nin', 'ning', 'niu', 'nong', 'nu', 'nv', 'nuan', 'nve', 'nuo', 'o', 'ou', 'pa', 'pai', 'pan', 'pang', 'pao', 'pei', 'pen', 'peng', 'pi', 'pian', 'piao', 'pie', 'pin', 'ping', 'po', 'pou', 'pu', 'qi', 'qia', 'qian', 'qiang', 'qiao', 'qie', 'jia', 'qie', 'qin', 'qing', 'qiong', 'qiu', 'qu', 'quan', 'que', 'gui', 'que', 'qun', 'ran', 'rang', 'rao', 're', 'ren', 'reng', 'ri', 'rong', 'rou', 'ru', 'ruan', 'rui', 'run', 'ruo', 'sa', 'sai', 'san', 'sang', 'sao', 'se', 'sen', 'seng', 'sha', 'shai', 'shan', 'shang', 'shao', 'she', 'shen', 'sheng', 'shi', 'shen', 'shi', 'shou', 'shu', 'shua', 'shuai', 'shuan', 'shuang', 'shui', 'shun', 'shuo', 'si', 'ci', 'shi', 'si', 'song', 'sou', 'su', 'suan', 'sui', 'sun', 'suo', 'ta', 'tai', 'tan', 'tang', 'tao', 'te', 'teng', 'ti', 'tian', 'tiao', 'tie', 'ting', 'tong', 'tou', 'tu', 'tuan', 'tui', 'tun', 'tuo', 'wa', 'wai', 'wan', 'wang', 'wei', 'wen', 'weng', 'wo', 'wu', 'xi', 'xia', 'sha', 'xia', 'xian', 'xiang', 'xiao', 'xue', 'xiao', 'xie', 'xin', 'xing', 'xiong', 'xiu', 'xu', 'chu', 'xu', 'xuan', 'xue', 'xun', 'ya', 'yan', 'yang', 'yao', 'ye', 'yi', 'yin', 'ying', 'yo', 'yong', 'you', 'yu', 'xu', 'yu', 'yuan', 'yue', 'yao', 'yue', 'yun', 'za', 'zai', 'zan', 'zang', 'zao', 'ze', 'zei', 'zen', 'zeng', 'ceng', 'zeng', 'zha', 'ya', 'zha', 'za', 'zha', 'zhai', 'zhan', 'nian', 'zhan', 'zhang', 'zhao', 'zhe', 'zhen', 'zheng', 'zhen', 'zheng', 'zhi', 'zhong', 'zhou', 'zhu', 'zhua', 'zhao', 'zhuai', 'zhuan', 'zhuang', 'chui', 'zhui', 'zhun', 'zhuo', 'zuo', 'zhuo', 'zhe', 'zhuo', 'zi', 'zai', 'zi', 'zong', 'zou', 'zu', 'zuan', 'zui', 'zun', 'zuo', 'zha', 'zuo']

# Non-Level-1 Hanzi appearing in geo_library
_EXTRA_PY = {'卦': 'gua', '坜': 'li', '坵': 'qiu', '垵': 'an', '寮': 'liao', '岐': 'qi', '崁': 'kan', '梓': 'zi', '楠': 'nan', '翊': 'yi', '莒': 'ju', '莺': 'ying', '邸': 'di', '銮': 'luan'}

_LEAD_NOISE_RE = re.compile(r"^(?:沿|延|至|致|到|道|赴|往|在|于|以|对|把|距|相对|参照|基于)+")
_TRAIL_NOISE_RE = re.compile(r"(?:边界|边介|边接|外围|一带|上空|附近|周边|处|对应目标点|对应点|目标点|区域|中心)+$")
_TERM_SYNONYMS = (
    ("阵位", "阵地"),
    ("防卫阵地", "防御阵地"),
    ("防预", "防御"),
    ("机厂", "机场"),
)
_FUZZY_PY_SUBS = (("zh", "z"), ("ch", "c"), ("sh", "s"), ("ing", "in"), ("eng", "en"), ("ang", "an"))


def to_simplified(text: str) -> str:
    return str(text or "").translate(_T2S)


def clean_place_text(text: str) -> str:
    s = to_simplified(str(text or "").strip())
    s = re.sub(r"[\s，,。、；;：:（）()「」『』“”\"'‘’]+", "", s)
    s = _LEAD_NOISE_RE.sub("", s)
    s = _TRAIL_NOISE_RE.sub("", s)
    for src, dst in _TERM_SYNONYMS:
        s = s.replace(src, dst)
    return s


def char_pinyin(ch: str) -> str:
    ch = ch.translate(_T2S)
    if ch in _EXTRA_PY:
        return _EXTRA_PY[ch]
    if not ("\u4e00" <= ch <= "\u9fff"):
        return ch.lower()
    try:
        b = ch.encode("gb2312")
        if 0xB0 <= b[0] <= 0xD7:
            idx = bisect.bisect_right(_GB_CODES, b[0] * 256 + b[1]) - 1
            if idx >= 0:
                return _GB_PYS[idx]
    except UnicodeEncodeError:
        pass
    return ch


def _py_seq(text: str) -> list[str]:
    return [char_pinyin(c) for c in text if "\u4e00" <= c <= "\u9fff" or c.isalnum()]


def _fuzzy_syl(syl: str) -> str:
    for src, dst in _FUZZY_PY_SUBS:
        syl = syl.replace(src, dst)
    if syl.startswith("l") and len(syl) > 1:
        syl = "n" + syl[1:]
    return syl


def fuzzy_resolve_place(
    name: str,
    rows: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Resolve Traditional/homophone/ASR-typo place names with strict ambiguity guards.

    Returns (matched_row, match_kind, ranked_suggestions).
    """
    raw = str(name or "").strip()
    if not raw or not rows:
        return None, None, []

    q_simp = to_simplified(raw).casefold()
    q_clean = clean_place_text(raw).casefold()
    if not q_clean:
        return None, None, []

    # Build normalized candidate entries across region_name and aliases
    entries: list[tuple[dict[str, Any], str, list[str], str, list[str], str]] = []
    for row in rows:
        labels = [row.get("region_name") or ""]
        alias = row.get("alias") or ""
        labels.extend(p.strip() for p in alias.split(";") if p.strip())
        seen_lb: set[str] = set()
        for lb in labels:
            cs = to_simplified(lb.strip()).casefold()
            if not cs or cs in seen_lb:
                continue
            seen_lb.add(cs)
            pys = _py_seq(cs)
            fpys = [_fuzzy_syl(x) for x in pys]
            entries.append((row, cs, pys, "".join(pys), fpys, "".join(fpys)))

    # 1) Unique Traditional->Simplified / term-normalized exact match
    exact_hits: dict[str, dict[str, Any]] = {}
    for row, cs, *_ in entries:
        if q_simp == cs or q_clean == cs:
            exact_hits[row["region_name"]] = row
    if len(exact_hits) == 1:
        return next(iter(exact_hits.values())), "SIMPLIFIED_EXACT", []
    if len(exact_hits) > 1:
        return None, "AMBIGUOUS", sorted(exact_hits)[:8]

    # 2) Unique specific substring match (len >= 5 guards against generic prefixes like "嘉义")
    sub_hits: dict[str, dict[str, Any]] = {}
    for row, cs, *_ in entries:
        if q_clean in cs or (len(cs) >= 5 and cs in q_clean):
            sub_hits[row["region_name"]] = row
    if len(q_clean) >= 5 and len(sub_hits) == 1:
        return next(iter(sub_hits.values())), "UNIQUE_SUBSTR", []

    # 3) Phonetic (homophone) + character similarity ranking
    qp = _py_seq(q_clean)
    qp_str = "".join(qp)
    qfp = [_fuzzy_syl(x) for x in qp]
    qfp_str = "".join(qfp)

    best_by_rn: dict[str, tuple[float, float, dict[str, Any]]] = {}
    for row, cs, pys, py_str, fpys, fpy_str in entries:
        syl = difflib.SequenceMatcher(None, qp, pys).ratio()
        fsyl = difflib.SequenceMatcher(None, qfp, fpys).ratio()
        p_sim = difflib.SequenceMatcher(None, qp_str, py_str).ratio()
        fp_sim = difflib.SequenceMatcher(None, qfp_str, fpy_str).ratio()
        c_sim = difflib.SequenceMatcher(None, q_clean, cs).ratio()
        lr = min(len(q_clean), len(cs)) / max(1, max(len(q_clean), len(cs)))
        if len(q_clean) >= 4 and qp_str and qp_str == py_str:
            sc, ok_syl = 1.0, 1.0
        elif len(q_clean) >= 4 and qfp_str and qfp_str == fpy_str:
            sc, ok_syl = 0.97, 1.0
        else:
            sc = (0.35 * syl + 0.25 * fsyl + 0.15 * p_sim + 0.15 * fp_sim + 0.10 * c_sim) * (0.35 + 0.65 * lr)
            ok_syl = max(syl, fsyl)
        rn = row["region_name"]
        if rn not in best_by_rn or sc > best_by_rn[rn][0]:
            best_by_rn[rn] = (sc, ok_syl, row)

    ranked = sorted(best_by_rn.items(), key=lambda x: (-x[1][0], x[0]))
    top1_rn, (sc1, syl1, row1) = ranked[0]
    sc2 = ranked[1][1][0] if len(ranked) > 1 else 0.0
    margin = sc1 - sc2

    # High-confidence unique homophone match
    if len(q_clean) >= 4 and sc1 >= 0.969 and sc2 < sc1 - 0.01:
        return row1, "HOMOPHONE", []
    # High-confidence near-homophone / 1-char ASR typo match with clear margin over #2
    if len(q_clean) >= 5 and sc1 >= 0.85 and syl1 >= 0.85 and margin >= 0.04:
        return row1, "FUZZY_PHONETIC", []

    # Suggestions for NOT_FOUND: prioritize substring matches, then top phonetic matches
    suggestions: list[str] = list(sorted(sub_hits))
    for rn, (sc, _syl, _row) in ranked:
        if rn not in suggestions and sc >= 0.55:
            suggestions.append(rn)
        if len(suggestions) >= 8:
            break
    return None, None, suggestions[:8]
