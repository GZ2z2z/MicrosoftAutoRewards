# -*- coding: utf-8 -*-
"""
Dynamic & natural Bing search keyword engine with:
- 220+ natural everyday Chinese queries and 100+ everyday English queries
- Lightweight daily trending topic / autosuggest fetcher (realistic Edge UA, short timeout, graceful fallback)
- 30-day rolling per-account deduplication persisted atomically to JSON
"""

from __future__ import annotations

import json
import os
import random
import re
import tempfile
import threading
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

RETENTION_DAYS = 30

_EDGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_HISTORY_LOCK = threading.RLock()
_TRENDING_CACHE: Dict[Tuple[str, str], List[str]] = {}

# 220+ natural everyday Chinese search queries (no stiff encyclopedic phrases or random CN/EN mixing)
SEARCH_KEYWORDS_ZH: List[str] = [
    # 天气与节气生活
    "今天北京天气预报",
    "上海未来一周天气",
    "广州明天会下雨吗",
    "深圳周末天气怎么样",
    "杭州西湖这周天气",
    "成都最近气温多少度",
    "南京明天穿什么衣服合适",
    "武汉空气质量实时查询",
    "西安未来三天天气",
    "重庆什么时候降温",
    "青岛海边几月份去最好",
    "厦门冬天冷不冷",
    "哈尔滨几月份下雪",
    "今年梅雨季节什么时候结束",
    "空气湿度多少人体最舒服",
    "立秋之后饮食注意事项",
    "霜降前后适合吃什么",
    "回南天家里怎么除湿最有效",
    "夏天室内开空调多少度省电",
    "冬天房间干燥怎么加湿",

    # 家常菜谱与美食
    "番茄炒蛋怎么炒更嫩滑",
    "红烧肉不腻的家常做法",
    "可乐鸡翅简单做法",
    "糖醋排骨糖醋比例是多少",
    "酸辣土豆丝怎么炒才脆",
    "清蒸鲈鱼蒸几分钟合适",
    "蒜蓉西兰花怎么焯水不变黄",
    "家常麻婆豆腐怎么做",
    "蛋炒饭怎么炒颗粒分明",
    "青椒肉丝腌肉技巧",
    "宫保鸡丁正宗家常做法",
    "排骨莲藕汤怎么炖好喝",
    "紫菜蛋花汤怎么做鲜美",
    "皮蛋瘦肉粥怎么熬粘稠",
    "凉拌黄瓜怎么拍更入味",
    "空气炸锅烤红薯温度和时间",
    "空气炸锅烤鸡翅中要多久",
    "电饭煲焖饭懒人食谱",
    "周末一人食快手晚餐",
    "早餐五分钟搞定的三明治",
    "煮鸡蛋几分钟是溏心蛋",
    "手冲咖啡水粉比例推荐",
    "冷萃咖啡在家怎么做",
    "绿豆汤怎么煮才不会发红",
    "冰糖雪梨润肺止咳做法",
    "酸梅汤自己在家怎么熬",
    "煮饺子怎么防止破皮粘连",
    "煎牛排几分熟口感最好",
    "葱油拌面熬葱油小技巧",
    "水煮肉片家庭简化做法",

    # 电影、剧集、音乐与娱乐
    "最近热映高分电影推荐",
    "豆瓣高分悬疑电影有哪些",
    "适合周末放松的喜剧电影",
    "经典科幻电影排行榜",
    "近期好看的国产电视剧",
    "下饭综艺节目推荐",
    "高分纪录片自然风光类",
    "美食纪录片推荐清单",
    "适合工作时听的纯音乐",
    "助眠轻音乐雨声白噪音",
    "经典华语老歌歌单",
    "最近热门电影票房排行",
    "宫崎骏动画电影全部作品",
    "国产高分动画电影推荐",
    "适合全家一起看的电影",
    "经典港片高分推荐",
    "高分历史题材电视剧",
    "近期上映的院线新片",
    "适合通勤路上听的播客",
    "好听的吉他指弹曲目推荐",

    # 数码、电脑与办公技巧
    "电脑开机变慢怎么清理加速",
    "笔记本电脑电池怎么保养",
    "手机内存不够怎么清理微信",
    "路由器摆在家里哪个位置信号好",
    "无线网连上但无法上网怎么解决",
    "机械键盘茶轴和红轴的区别",
    "显示器护眼模式怎么调最舒服",
    "固态硬盘怎么看健康度",
    "电脑截图快捷键大全",
    "表格怎么快速去除重复项",
    "表格透视表入门教程",
    "文档怎么批量调整图片大小",
    "演示文稿怎么排版更简洁",
    "电子文档合并成一份怎么弄",
    "图片无损压缩免费方法",
    "手机照片怎么快速传到电脑",
    "蓝牙耳机一边没声音怎么办",
    "充电宝能带上飞机吗容量要求",
    "家里千兆宽带测速怎么测",
    "显示器刷新率在哪里设置",
    "键盘按键失灵怎么排查",
    "鼠标双击怎么修复",
    "手机发烫耗电快怎么回事",
    "电脑蓝屏重启怎么查原因",
    "笔记本外接显示器怎么设置扩展",
    "双频无线网选哪个频段更好",
    "办公软件快捷键常用汇总",
    "如何快速查找电脑大文件",
    "压缩包密码忘了怎么办",
    "平板电脑记笔记哪款软件好用",

    # 国内旅游与周末出行
    "杭州西湖一日游最佳路线",
    "苏州园林哪几个最值得去",
    "南京夫子庙秦淮河夜景攻略",
    "成都宽窄巷子附近美食推荐",
    "重庆洪崖洞几点亮灯",
    "西安兵马俑门票怎么预约",
    "北京故宫参观路线推荐",
    "青岛栈桥和八大关怎么逛",
    "厦门鼓浪屿船票提前几天买",
    "大理洱海环海骑行路线",
    "桂林阳朔三日游攻略",
    "长沙橘子洲预约流程",
    "武汉东湖绿道骑行攻略",
    "洛阳龙门石窟夜游时间",
    "济南趵突泉周边景点",
    "高铁提前几天可以买票",
    "飞机值机提前多久截止",
    "自驾游出发前车辆检查清单",
    "周末近郊露营必带装备",
    "带父母旅游适合去哪些城市",
    "秋季看银杏和红叶好去处",
    "春季赏樱花国内城市推荐",
    "住酒店有哪些实用小技巧",
    "火车票改签手续费怎么算",
    "国内适合避暑的小众城市",

    # 健康、运动与睡眠
    "每天走多少步对身体最好",
    "饭后多久运动比较合适",
    "久坐办公室肩颈酸痛拉伸动作",
    "晚上失眠睡不着怎么办",
    "午睡多长时间最合适",
    "早晨空腹喝温水的好处",
    "减脂期晚餐吃什么不容易饿",
    "慢跑正确姿势避免伤膝盖",
    "跳绳每天跳多少个能燃脂",
    "游泳前热身动作有哪些",
    "眼睛干涩疲劳怎么缓解",
    "落枕脖子疼怎么快速缓解",
    "感冒鼻塞晚上怎么睡得着",
    "体检前一天注意事项",
    "成年人每天需要喝多少水",
    "含蛋白质高的家常食物",
    "哪些水果含糖量比较低",
    "长期看电脑怎么保护视力",
    "深蹲标准动作图解要点",
    "睡前拉伸放松全身动作",

    # 家居、家电与生活妙招
    "白衣服发黄怎么洗白",
    "羽绒服在家怎么洗不结块",
    "不锈钢锅烧黑了怎么清洗",
    "冰箱有异味怎么去除",
    "洗衣机槽多久清洗一次",
    "空调滤网自己怎么拆洗",
    "下水道反味怎么彻底解决",
    "衣服沾上油渍怎么洗掉",
    "新买的铁锅怎么开锅不粘",
    "木地板日常怎么清洁保养",
    "阳台适合养哪些好打理的绿植",
    "绿萝叶子发黄是什么原因",
    "多肉植物多久浇一次水",
    "家里有小飞虫怎么清除",
    "卫生间瓷砖水垢怎么清理",
    "保温杯茶垢怎么洗干净",
    "电动牙刷刷头多久换一次",
    "床垫多久翻面一次比较好",
    "扫地机器人选购看哪些参数",
    "空气净化器滤网多久更换",
    "除湿机和空调除湿哪个省电",
    "厨房台面石英石怎么去污",
    "玻璃窗怎么擦才不留水痕",
    "鞋柜怎么除臭效果好",
    "衣柜防潮放什么最管用",

    # 汽车与日常通勤
    "家用车胎压正常范围是多少",
    "汽车多久做一次小保养",
    "玻璃水怎么添加加在哪里",
    "雨刮器刮不干净怎么更换",
    "新能源汽车冬天续航怎么省电",
    "高速行车安全车距是多少",
    "汽车年检几年一次新规定",
    "停车后车窗忘关怎么办",
    "车内除异味用什么方法好",
    "暴雨天开车注意事项",
    "地铁早高峰通勤收纳好物",
    "电动自行车头盔怎么选",
    "骑行防风手套推荐",
    "车载手机支架哪种更稳固",
    "汽车电瓶一般用几年更换",

    # 读书、学习与效率
    "今年值得一看的口碑好书",
    "提升表达能力的实用书籍",
    "时间管理番茄工作法怎么用",
    "如何养成每天阅读的习惯",
    "做读书笔记的有效方法",
    "练字用什么钢笔顺手",
    "提高专注力的实用小技巧",
    "记忆力下降怎么改善",
    "个人日常记账怎么坚持",
    "极简生活断舍离清单",

    # 宠物、花卉与兴趣爱好
    "新手养猫需要准备哪些用品",
    "猫咪不爱喝水怎么办",
    "狗狗每天需要遛几次",
    "家里养鱼怎么养水不浑浊",
    "阳台种小番茄怎么打理",
    "手机拍风景构图技巧",
    "拍夜景怎么避免照片模糊",
    "新手入门羽毛球拍怎么选",
    "乒乓球直拍和横拍区别",
    "围棋入门基本规则介绍",
    "象棋残局常见走法",
    "露营手电筒和营地灯推荐",
    "居家烘焙新手入门清单",
    "手工拼图完成后怎么装裱",
    "钓鱼新手浮漂调漂基础",

    # 民生、节假日与日常常识
    "今年法定节假日放假安排",
    "个人所得税专项附加扣除项目",
    "医保个人账户家庭共济怎么办理",
    "公积金提取条件和流程",
    "身份证快过期提前多久换领",
    "护照办理需要带什么材料",
    "快递寄大件哪家性价比高",
    "生鲜水果怎么保存更久",
    "牛奶常温奶和巴氏奶区别",
    "食用油花生油和菜籽油怎么选",
    "蜂蜜结晶了还能吃吗",
    "隔夜茶到底能不能喝",
    "微波炉哪些容器不能放进去",
    "保鲜膜耐高温最高多少度",
    "不锈钢食品级标识怎么看",
]

# 105 natural everyday English search queries (used only when locale starts with 'en')
SEARCH_KEYWORDS_EN: List[str] = [
    "weather forecast this weekend",
    "easy weeknight pasta recipes",
    "how to make scrambled eggs fluffy",
    "best movies to watch on weekend",
    "simple chicken stir fry recipe",
    "how to brew pour over coffee",
    "cold brew coffee ratio at home",
    "air fryer sweet potato fries time",
    "best stretches for neck and shoulder pain",
    "how many steps a day is healthy",
    "tips for better sleep at night",
    "how long should an afternoon nap be",
    "best indoor plants for low light",
    "how often to water succulents",
    "how to clean stainless steel pan",
    "how to remove coffee stain from shirt",
    "how to organize kitchen pantry",
    "best budget noise cancelling headphones",
    "how to speed up windows 11 startup",
    "keyboard shortcuts for screenshots windows",
    "excel remove duplicates quick guide",
    "how to compress pdf file size",
    "best free photo editing apps",
    "wifi connected no internet fix",
    "where to place wifi router in house",
    "how to extend laptop battery life",
    "external monitor display settings windows",
    "mechanical keyboard switch comparison",
    "best carry on luggage dimensions",
    "packing checklist for weekend trip",
    "best national parks to visit in fall",
    "road trip car maintenance checklist",
    "normal car tire pressure psi",
    "how often to change engine oil",
    "how to replace windshield wiper blades",
    "tips for driving in heavy rain",
    "beginner running plan for 5k",
    "proper squat form tips",
    "quick 15 minute home workout",
    "high protein breakfast ideas",
    "low sugar fruits list",
    "healthy office snack ideas",
    "how much water to drink daily",
    "simple homemade tomato soup recipe",
    "crispy roasted broccoli oven temp",
    "how long to boil soft boiled eggs",
    "best slow cooker beef stew",
    "banana bread moist recipe",
    "how to season a cast iron skillet",
    "how to get rid of fridge odor",
    "how often to clean washing machine",
    "best way to clean glass windows",
    "how to declutter closet fast",
    "pomodoro technique for studying",
    "best nonfiction books this year",
    "classic sci fi novels to read",
    "how to build a daily reading habit",
    "simple monthly budget template ideas",
    "how to save money on groceries",
    "beginner photography composition rules",
    "how to take clear night photos on phone",
    "essential camping gear for beginners",
    "how to care for a new kitten",
    "how to keep dog entertained indoors",
    "easy aquarium plants for beginners",
    "how to grow cherry tomatoes on balcony",
    "best board games for family night",
    "chess opening principles for beginners",
    "best acoustic guitar songs to learn",
    "relaxing rain sounds for focus",
    "top documentary series to watch",
    "best comedy movies of all time",
    "how to make iced matcha latte",
    "homemade lemonade simple recipe",
    "how to keep avocados fresh longer",
    "can you freeze cooked rice",
    "microwave safe container symbols",
    "difference between baking soda and powder",
    "how to sharpen kitchen knives at home",
    "best mattress firmness for side sleepers",
    "ideal indoor humidity level",
    "how to lower electricity bill in summer",
    "best ergonomic desk setup height",
    "eye strain relief exercises for screen work",
    "how to clean white sneakers at home",
    "how to wash down jacket safely",
    "how to fix squeaky door hinge",
    "basic home toolkit essentials",
    "best podcasts for morning commute",
    "tips for learning a new language",
    "how to take effective meeting notes",
    "best calendar apps for productivity",
    "how to back up photos to external drive",
    "how to check ssd health windows",
    "difference between usb c cables",
    "power bank airline carry on limit",
    "how early to arrive for domestic flight",
    "best travel pillow for long flights",
    "healthy smoothie recipes for morning",
    "easy overnight oats flavor ideas",
    "how to make crispy baked potatoes",
    "best tea for relaxing before bed",
    "simple grilled cheese sandwich tips",
    "how to store fresh herbs in fridge",
    "best outdoor walking shoes",
]

_ZH_SEEDS = ["今天", "周末", "怎么", "推荐", "天气", "好吃的", "最新", "攻略", "技巧", "排行榜"]
_EN_SEEDS = ["today", "best", "how to", "weather", "recipe", "tips", "movies", "weekend"]

_ZH_QUALIFIERS = ["推荐", "攻略", "怎么选", "实用技巧", "排行榜", "最新", "注意事项", "家常做法"]
_EN_QUALIFIERS = ["tips", "guide", "ideas", "recommendations", "checklist", "easy"]


def _sanitize_account_id(account_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (account_id or "default").strip()).strip("_")
    return cleaned or "default"


def _resolve_used_file(account_id: str, used_file: Optional[Path] = None) -> Path:
    if used_file is not None:
        return Path(used_file)
    safe_id = _sanitize_account_id(account_id)
    try:
        from app.config import get_used_keywords_file  # type: ignore

        return Path(get_used_keywords_file(safe_id))
    except Exception:
        pass
    try:
        from app.config import DATA_DIR  # type: ignore

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        return DATA_DIR / f"used_keywords_{safe_id}.json"
    except Exception:
        base = Path(__file__).resolve().parent
        return base / f"used_keywords_{safe_id}.json"


def _atomic_write_json(path: Path, data: dict) -> None:
    try:
        from app.config import atomic_write_json  # type: ignore

        atomic_write_json(path, data)
        return
    except Exception:
        pass

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


def _parse_entry_date(raw_val) -> Optional[date]:
    if isinstance(raw_val, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw_val)).date()
        except Exception:
            return None
    if isinstance(raw_val, str):
        text = raw_val.strip()
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(text[:19], fmt).date()
            except Exception:
                continue
        try:
            return datetime.fromisoformat(text).date()
        except Exception:
            return None
    return None


def _load_pruned_history(path: Path, retention_days: int = RETENTION_DAYS, today: Optional[date] = None) -> Dict[str, str]:
    ref_day = today or date.today()
    cutoff = ref_day - timedelta(days=max(1, retention_days))
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    entries = raw.get("entries") if isinstance(raw, dict) and isinstance(raw.get("entries"), dict) else raw
    if not isinstance(entries, dict):
        return {}

    pruned: Dict[str, str] = {}
    for kw, ts_val in entries.items():
        if not isinstance(kw, str) or not kw.strip():
            continue
        parsed = _parse_entry_date(ts_val)
        if parsed is None:
            continue
        if parsed > cutoff:
            pruned[kw.strip()] = parsed.isoformat()
    return pruned


def _http_get_text(url: str, locale: str = "zh-cn", timeout: float = 3.5) -> str:
    headers = dict(_EDGE_HEADERS)
    if (locale or "").lower().startswith("en"):
        headers["Accept-Language"] = "en-US,en;q=0.9"

    # Prefer shared stealth HTTP session when available; ONLY fall back to urllib on ImportError,
    # never on network/timeout errors (which would double blocking latency on unreachable endpoints).
    create_http_session = None
    try:
        from app.engine.rewards_api import create_http_session as _chs  # type: ignore

        create_http_session = _chs
    except ImportError:
        create_http_session = None

    if create_http_session is not None:
        sess = create_http_session(headers=headers)
        try:
            resp = sess.get(url, timeout=timeout)
            if getattr(resp, "status_code", 0) == 200:
                return resp.text or ""
            return ""
        except Exception:
            return ""
        finally:
            try:
                sess.close()
            except Exception:
                pass

    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if getattr(resp, "status", 200) != 200:
            return ""
        raw = resp.read()
        return raw.decode("utf-8", errors="ignore")


def _clean_query_candidate(text: str, is_zh: bool) -> str:
    q = re.sub(r"\s+", " ", (text or "").strip())
    # Strip trailing news publisher suffix like " - 新华网" / " | Reuters"
    q = re.split(r"\s[-|—–]\s", q)[0].strip()
    q = re.sub(r"^[【\[].*?[】\]]\s*", "", q).strip()
    q = q.strip("“”\"'‘’.,!?。！？；;：:")
    if not q:
        return ""
    if is_zh:
        if len(q) < 3 or len(q) > 24:
            return ""
        # Require at least 2 CJK characters for zh-cn pool purity
        if len(re.findall(r"[\u4e00-\u9fff]", q)) < 2:
            return ""
    else:
        if len(q) < 4 or len(q) > 48:
            return ""
        if re.search(r"[\u4e00-\u9fff]", q):
            return ""
    return q


def fetch_trending_keywords(locale: str = "zh-cn", timeout: float = 3.5, stop_event=None) -> List[str]:
    """
    Fetch fresh daily trending topics / autosuggest phrases from public Bing endpoints
    with realistic Edge headers and short timeout. Gracefully returns [] on any failure
    and caches empty failures for the day so offline environments don't re-block per batch.
    """
    if stop_event and stop_event.is_set():
        return []
    loc = (locale or "zh-cn").strip().lower()
    is_zh = not loc.startswith("en")
    today_key = (loc, date.today().isoformat())
    if today_key in _TRENDING_CACHE:
        return list(_TRENDING_CACHE[today_key])

    results: List[str] = []
    seen = set()

    def _add(item: str):
        cleaned = _clean_query_candidate(item, is_zh=is_zh)
        if not cleaned:
            return
        k = cleaned.lower()
        if k not in seen:
            seen.add(k)
            results.append(cleaned)

    # 1. Public Bing News RSS
    rss_url = (
        "https://cn.bing.com/news/search?format=rss&mkt=zh-CN"
        if is_zh
        else "https://www.bing.com/news/search?format=rss&mkt=en-US"
    )
    if not (stop_event and stop_event.is_set()):
        try:
            xml_text = _http_get_text(rss_url, locale=loc, timeout=timeout)
            if xml_text:
                root = ET.fromstring(xml_text)
                for item in root.findall(".//item/title"):
                    if item.text:
                        _add(item.text)
        except Exception:
            pass

    # 2. Public Bing Autosuggest with 2 random everyday seeds
    seeds = random.sample(_ZH_SEEDS if is_zh else _EN_SEEDS, 2)
    mkt = "zh-CN" if is_zh else "en-US"
    for seed in seeds:
        if stop_event and stop_event.is_set():
            return []
        try:
            url = (
                f"https://api.bing.com/osjson.aspx?"
                f"query={urllib.parse.quote(seed)}&market={mkt}"
            )
            body = _http_get_text(url, locale=loc, timeout=min(timeout, 2.5))
            if body:
                parsed = json.loads(body)
                if isinstance(parsed, list) and len(parsed) >= 2 and isinstance(parsed[1], list):
                    for s in parsed[1]:
                        if isinstance(s, str):
                            _add(s)
        except Exception:
            continue

    if stop_event and stop_event.is_set():
        return []

    if results:
        random.shuffle(results)
    # Cache both populated and empty results for today so unreachable endpoints don't stall every mini-batch
    _TRENDING_CACHE[today_key] = list(results)
    return results


def record_used_keywords(
    account_id: str,
    keywords: List[str],
    used_file: Optional[Path] = None,
    retention_days: int = RETENTION_DAYS,
) -> None:
    """Persist executed/selected keywords into the account's 30-day rolling JSON file."""
    path = _resolve_used_file(account_id, used_file)
    today_str = date.today().isoformat()
    with _HISTORY_LOCK:
        history = _load_pruned_history(path, retention_days=retention_days)
        for kw in keywords:
            cleaned = (kw or "").strip()
            if cleaned:
                history[cleaned] = today_str
        payload = {
            "account_id": _sanitize_account_id(account_id),
            "retention_days": retention_days,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "entries": history,
        }
        try:
            _atomic_write_json(path, payload)
        except Exception:
            pass


def get_search_keywords(
    account_id: str,
    count: int,
    locale: str = "zh-cn",
    used_file: Optional[Path] = None,
    fetch_trending: bool = True,
    stop_event=None,
) -> List[str]:
    """
    Return `count` natural, non-repeating search keywords for `account_id` matching `locale`,
    combining fresh daily trending topics (when reachable) with a large built-in everyday pool,
    excluding any queries used within the past 30 days and atomically updating history.
    """
    target_count = max(0, int(count))
    if target_count == 0 or (stop_event and stop_event.is_set()):
        return []

    loc = (locale or "zh-cn").strip().lower()
    is_zh = not loc.startswith("en")
    base_pool = list(SEARCH_KEYWORDS_ZH if is_zh else SEARCH_KEYWORDS_EN)

    trending: List[str] = []
    if fetch_trending and not (stop_event and stop_event.is_set()):
        try:
            trending = fetch_trending_keywords(locale=loc, timeout=3.5, stop_event=stop_event)
        except Exception:
            trending = []

    path = _resolve_used_file(account_id, used_file)
    today_str = date.today().isoformat()

    with _HISTORY_LOCK:
        history = _load_pruned_history(path, retention_days=RETENTION_DAYS)
        used_lower = {k.lower() for k in history.keys()}

        fresh_trending = [q for q in trending if q.lower() not in used_lower]
        fresh_static = [q for q in base_pool if q.lower() not in used_lower]
        random.shuffle(fresh_trending)
        random.shuffle(fresh_static)

        selected: List[str] = []
        selected_lower = set()

        def _take(candidates: List[str], limit: int):
            for q in candidates:
                if len(selected) >= target_count or limit <= 0:
                    break
                kl = q.lower()
                if kl not in selected_lower:
                    selected.append(q)
                    selected_lower.add(kl)
                    limit -= 1

        # Mix up to ~40% fresh trending topics + remaining from natural static bank
        trending_quota = min(len(fresh_trending), max(1, int(round(target_count * 0.4)))) if fresh_trending else 0
        _take(fresh_trending, trending_quota)
        _take(fresh_static, target_count - len(selected))
        # Use any remaining trending if static ran short
        if len(selected) < target_count:
            _take(fresh_trending, target_count - len(selected))

        # Fallback if all built-in + trending items were exhausted within 30 days:
        # combine base items with natural qualifiers (still avoiding used_lower where possible)
        if len(selected) < target_count:
            qualifiers = list(_ZH_QUALIFIERS if is_zh else _EN_QUALIFIERS)
            fallback_pool = list(base_pool)
            random.shuffle(fallback_pool)
            for base in fallback_pool:
                if len(selected) >= target_count:
                    break
                qual = random.choice(qualifiers)
                cand = f"{base} {qual}" if not is_zh else f"{base}{qual}"
                if cand.lower() not in used_lower and cand.lower() not in selected_lower:
                    selected.append(cand)
                    selected_lower.add(cand.lower())

        # Final safety fallback: recycle oldest entries if requested count is huge
        if len(selected) < target_count:
            oldest_first = sorted(history.items(), key=lambda kv: kv[1])
            for kw, _ in oldest_first:
                if len(selected) >= target_count:
                    break
                if kw.lower() not in selected_lower:
                    selected.append(kw)
                    selected_lower.add(kw.lower())

        # Persist selected keywords atomically
        for kw in selected:
            history[kw] = today_str
        payload = {
            "account_id": _sanitize_account_id(account_id),
            "retention_days": RETENTION_DAYS,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "entries": history,
        }
        try:
            _atomic_write_json(path, payload)
        except Exception:
            pass

        random.shuffle(selected)
        return selected
