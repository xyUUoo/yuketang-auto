# -*- coding: utf-8 -*-
"""
雨课堂自动刷课脚本 v7 (Edge + Playwright，支持并行)
================================================
- 独立 Edge profile 保存登录态：首次运行请在打开的浏览器里扫码登录一次，之后自动复用
- 可见窗口模式：启动后可以把 Edge 窗口最小化，脚本在后台照常运行
- 流程：首页 -> 我听的课 -> 逐门课程：点"未完成" -> 逐个刷【视频+计分+未完成】
        -> 刷完一门自动进下一门 -> 全部课程完成后弹窗提示
- 进度记录：progress.json 自动记录每门课程的 总目标/剩余/是否已刷完
  （--status 可只查看进度，不刷课）
- 视频条目：进入学习空间页，检测 <video> 播放状态，自动播放到结束
- 浏览器内核级静音（--mute-audio），页面 JS 无法取消
- 遇到弹题（选择题/提交按钮等）：打印页面文字并暂停，等你作答后按回车继续
- 并行刷课（--parallel 2/3）：最多 3 门不同课程同时刷，自动复制登录态 profile，
  每个 worker 独立 Edge 窗口 + 独立静音，进度记录带锁合并写入

用法:
    python auto.py                       # 串行刷所有课程的未完成视频 + 课件
    python auto.py --parallel 3          # 3 门课程同时刷（最多 3 个窗口）
    python auto.py --course 分布式数据库技术   # 只刷指定课程
    python auto.py --status              # 只看进度记录，不刷课
    python auto.py --dwell 3             # 课件每页停留秒数（默认 3，视频用不到）
    python auto.py --max-lessons 3       # 每门课程最多刷几个条目（0=全部）
    python auto.py --only ppt            # 只刷课件（all=视频+课件，video=只刷视频）
    python auto.py --headless            # 完全无头模式（不显示窗口）
"""
import argparse
import ctypes
import datetime
import json
import multiprocessing
import os
import queue
import re
import shutil
import sys
import time

from playwright.sync_api import sync_playwright

# 打包（PyInstaller）后 sys.frozen 为真：数据文件放在 exe 同目录，而不是临时解压目录
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(BASE_DIR, "edge_profile")
LOG_FILE = os.path.join(BASE_DIR, "log.txt")
PROGRESS_FILE = os.path.join(BASE_DIR, "progress.json")
TASKS_FILE = os.path.join(BASE_DIR, "tasks.json")
INDEX_URL = "https://www.yuketang.cn/v2/web/index"


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}"
    # 控制台可能不存在（打包后的 windowed 子进程），print 需容错
    try:
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_progress():
    try:
        with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"updated": "", "courses": {}}


def save_progress(prog):
    """原子写：先写临时文件再 os.replace，避免中途被杀留下半个损坏的 progress.json"""
    prog["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    tmp = PROGRESS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prog, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, PROGRESS_FILE)
    except Exception as e:
        log(f"保存进度记录失败: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def save_progress_merge(updates):
    """并行模式下的进度合并保存：带文件锁，只更新 updates 中的课程，保留其他 worker 写的课程"""
    lock_path = PROGRESS_FILE + ".lock"
    fd = None
    for _ in range(50):  # 最多等 10 秒拿锁
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.2)
    if fd is None:
        # 拿不到锁就放弃本次写入：避免无锁裸写导致两个窗口互相覆盖、进度丢失
        log("进度写盘：锁占用超时（10 秒），放弃本次写入（避免覆盖其他窗口的进度）。")
        return
    try:
        prog = load_progress()
        prog["courses"].update(updates)
        prog["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        tmp = PROGRESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prog, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, PROGRESS_FILE)
    except Exception as e:
        log(f"保存进度记录失败: {e}")
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.remove(lock_path)
            except Exception:
                pass


def scope_type_names(scope, scored):
    """当前范围内可刷的条目类型集合（与 study_course.in_scope 对齐）。

    图文：含不计分时全部图文都在范围内；只计分时理论上只有计分图文在范围内，
    但 type_dist 只按类型计数、分不出计分/不计分，所以那种口径下不把图文纳入校验（宁漏勿误）。"""
    if scope == "tuwen":
        return {"图文"}
    if scope == "video":
        return {"视频"}
    if scope == "ppt":
        return {"课件"}
    if scored == "all":
        return {"视频", "课件", "图文"}
    return {"视频", "课件"}


def save_course_progress(course_name, n_count, scope_remaining, type_dist, target=None,
                         scope="all", scored="only", alt=None):
    """单门课程的即时落盘：每刷完一个条目就调一次，让面板 2 秒内看到变化。
    只写本课程，带锁合并，不动其他窗口正在刷的课程。
    口径：
      n_count   = 当前统计口径下的条目总数（scored=only 只算计分；scored=all 含不计分）
                  → 面板「总目标」，同一口径内只增不减
      remaining = 同口径下还剩几条 → 面板「剩余」
      target / scope_remaining = 当前范围内可刷目标总数与剩余 → 面板「完成度」
      换范围或换统计口径时按新口径重算，避免旧口径的大数字把新口径顶高。
      alt       = 同一份解析结果里的「含不计分」口径快照 {total,target,scope_remaining,type_dist}，
                  勾选框切换时面板直接用它重绘，不必再跑一次检查"""
    saved = {}
    try:
        saved = load_progress().get("courses", {}).get(course_name, {}) or {}
    except Exception:
        saved = {}
    same_ctx = ((saved.get("scope") or "all") == scope
                and (saved.get("scored") or "only") == scored)
    same_cnt = (saved.get("scored") or "only") == scored
    target_new = int(target or 0)
    target_old = int(saved.get("target", 0) or 0) if same_ctx else 0
    # 总目标只看统计口径：换范围（只刷视频/只刷课件）不动它，换计分口径才重算
    total_old = int(saved.get("total", 0) or 0) if same_cnt else 0
    info = {
        "scope": scope,
        "scored": scored,
        # 总目标：同一统计口径内只增不减
        "total": max(total_old, int(n_count or 0)),
        "remaining": int(n_count or 0),
        "target": max(target_old, target_new),
        "scope_remaining": int(scope_remaining),
        "done": int(scope_remaining) == 0,
        "type_dist": type_dist or {},
        "type_base": dict(saved.get("type_base") or {}),
    }
    # 一致性护栏：分布里还剩当前范围内的未完成条目，就不能记成「范围内剩余 0、已刷完」。
    # 典型场景是刷课结束后未完成列表没加载出来，被当成「没目标了」。
    left_in_scope = sum(int(v or 0) for k, v in (type_dist or {}).items()
                        if k in scope_type_names(scope, scored))
    if info["scope_remaining"] <= 0 and left_in_scope > 0:
        log(f"[{course_name}] 进度校验：类型分布还有 {left_in_scope} 条范围内未完成，"
            f"不标记为已刷完（剩余按 {left_in_scope} 记）")
        info["scope_remaining"] = left_in_scope
        info["done"] = False
    base = info["type_base"]
    for k, v in (type_dist or {}).items():
        base[k] = max(int(base.get(k, 0) or 0), int(v))
    # 含不计分口径同份落盘：面板勾/取消勾选框时直接切这套数，不用重跑检查
    if alt is None:
        alt = {"total": info["total"], "target": info["target"],
               "scope_remaining": info["scope_remaining"], "type_dist": info["type_dist"]}
    all_total = int(alt.get("total", 0) or 0)
    all_target = int(alt.get("target", 0) or 0)
    all_dist = alt.get("type_dist") or {}
    info["total_all"] = max(int(saved.get("total_all", 0) or 0), all_total)
    info["remaining_all"] = all_total
    info["target_all"] = max(int(saved.get("target_all", 0) or 0), all_target)
    info["scope_remaining_all"] = int(alt.get("scope_remaining", 0) or 0)
    info["type_dist_all"] = all_dist
    base_all = dict(saved.get("type_base_all") or {})
    for k, v in all_dist.items():
        base_all[k] = max(int(base_all.get(k, 0) or 0), int(v))
    info["type_base_all"] = base_all
    save_progress_merge({course_name: info})


def print_progress_summary(prog):
    courses = prog.get("courses", {})
    if not courses:
        log("（暂无进度记录，跑一次后自动生成 progress.json）")
        return
    log("========== 历史进度 ==========")
    for name, info in courses.items():
        if info.get("done"):
            log(f"  [已刷完 ✓] {name}（共 {info.get('total', 0)} 条）")
        else:
            log(f"  [刷课中] {name}：剩余 {info.get('remaining', '?')} 条 / 总 {info.get('total', '?')} 条")
    log("==============================")


def page_text(page, max_len=3000):
    try:
        return page.evaluate(
            """(max_len) => (document.body.innerText || '').slice(0, max_len)""", max_len
        )
    except Exception:
        return ""


def is_logged_in(page):
    url = page.url
    if "login" in url.lower():
        return False
    text = page_text(page, 800).lower()
    if ("扫码" in text or "账号登录" in text) and "我的课程" not in text:
        return False
    if "我的课程" in text or "继续学习" in text:
        return True
    if not text.strip():
        return None  # 页面还没渲染出来（Edge 打开慢/白屏）：不判定，继续等待
    return True


def wait_login(page, timeout_min=5):
    log("检查登录状态……")
    start = time.time()
    while True:
        r = is_logged_in(page)
        if r is True:
            log("已登录，继续。")
            return True
        if time.time() - start > timeout_min * 60:
            log("等待登录超时，请重新运行脚本并尽快登录。")
            return False
        if r is False:
            log("浏览器已打开登录页，请在浏览器中扫码/输入账号登录（等待中……）")
        else:
            log("页面加载中，继续等待……")
        page.wait_for_timeout(4000)


def click_text(page, text, exact=False, timeout=5000):
    loc = page.get_by_text(text, exact=exact)
    try:
        loc.first.click(timeout=timeout)
        return True
    except Exception:
        pass
    loc = page.get_by_role("button", name=text)
    try:
        loc.first.click(timeout=timeout)
        return True
    except Exception:
        return False


def click_tab(page, name, timeout=5000):
    for role in ("tab", "menuitem"):
        loc = page.get_by_role(role, name=name)
        try:
            loc.first.click(timeout=timeout)
            return True
        except Exception:
            continue
    return click_text(page, name)


def dismiss_popups(page):
    """关闭常见弹窗/遮罩（公告、引导等）"""
    try:
        for kw in ("我知道了", "关闭", "取消", "跳过"):
            b = page.get_by_role("button", name=kw)
            if b.count() and b.first.is_visible():
                b.first.click(timeout=1500)
                log(f"已关闭弹窗: {kw}")
                page.wait_for_timeout(1200)
                return True
    except Exception:
        pass
    return False


def find_course_entries(page):
    """从“我听的课”列表提取课程卡片（div.lesson-cardS / el-card）

    卡片 innerText 形如：
        Python WEB开发技术
        项全星
        2026秋-2024级大数据工程技术04班
    课程名可能带空格（Python WEB开发技术 / Python Web程序设计实训），所以不能按空格截断，
    这里直接取第一行有效文本作为课程名；txt 保留整段，用于识别学期。"""
    try:
        return page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                const NOISE = /^(进行中|已结束|未开始|学习中|已归档|已结课|待开课)$/;
                for (const el of document.querySelectorAll('div')) {
                    const cls = (el.className || '').toString();
                    if (!/(lesson-card|box-card)/i.test(cls)) continue;
                    const raw = (el.innerText || '').trim();
                    if (!raw) continue;
                    const lines = raw.split('\\n').map(s => s.trim()).filter(Boolean);
                    const flat = lines.join(' ').replace(/\\s+/g, ' ');
                    if (!flat || flat.length < 5) continue;
                    // 只按学期识别（秋/春），不要求含"班"——避免不含"班"的课程卡片整门被丢
                    if (!/(秋|春)/.test(flat)) continue;
                    const key = flat.slice(0, 30);
                    if (seen.has(key)) continue;
                    seen.add(key);
                    // 课程名 = 第一行既不是状态徽标、也不是学期行的文本
                    let name = '';
                    for (const l of lines) {
                        if (NOISE.test(l)) continue;
                        if (/^20\\d{2}(春|秋)/.test(l)) break;
                        name = l;
                        break;
                    }
                    out.push({txt: flat.slice(0, 120), name: name.slice(0, 60),
                              cls: cls.slice(0, 80)});
                }
                return out;
            }"""
        ) or []
    except Exception as e:
        log(f"find_course_entries 失败: {e}")
        return []


def entry_name(entry):
    """课程名：优先用卡片标题行，旧数据没有 name 字段时回退到按空格取第一段"""
    name = (entry.get("name") or "").strip()
    if name:
        return name
    return (entry.get("txt") or "").split(" ")[0]


SEMESTER_RE = re.compile(r"(20\d{2})(春|秋)")


def filter_latest_semester(entries):
    """只保留最新学期的课程。返回 (学期标签, 该学期课程列表)"""
    tagged = []
    for e in entries:
        m = SEMESTER_RE.search(e["txt"])
        if m:
            year = int(m.group(1))
            is_autumn = m.group(2) == "秋"  # 同一年秋 > 春
            tagged.append((year, is_autumn, e))
    if not tagged:
        log("未能识别课程学期，按全部课程处理。")
        return "未知", entries
    best = max(tagged, key=lambda t: (t[0], t[1]))
    semester = f"{best[0]}秋" if best[1] else f"{best[0]}春"
    keep = [e for (y, a, e) in tagged if (y, a) == (best[0], best[1])]
    return semester, keep


def go_to_my_courses(page):
    """回到首页并切到“我听的课”列表（跨课程切换用）"""
    try:
        page.goto(INDEX_URL, timeout=60000, wait_until="domcontentloaded")
    except Exception as e:
        log(f"返回首页失败: {e}")
    page.wait_for_timeout(3000)
    click_tab(page, "我听的课")
    page.wait_for_timeout(3000)


def parse_todo_items(page):
    """解析“未完成”待办列表：返回 (全部条目, 目标条目[视频/课件 + 计分 + 未完成])

    条目文本结构（每行一个字段，随条目类型变化）：
        视频: ["视频", "计分", "方差与双总体差异估计", "未开始", "01-31 23:59 截止 (70天后)"]
        课件: ["课件", "计分", "项目1认识应用统计学", "0/47页", "01-31 23:59 截止 (70天后)"]
        图文: ["图文", "SPSS软件25版本", "未读", "01-31 23:59 截止 (70天后)"]
        课堂: ["课堂", "项目6 假设检验（4）", "未签到", "11-20 10:06 开课"]

    名称不能按“含项目/课字”去抓（大部分视频名不含这两个字），也不能取第 2 行
    （那是“计分”标记）——否则所有条目都叫“计分”，点击时 filter 会命中列表第一条，
    导致反复刷同一条。这里按“去掉类型行/计分/状态/时间进度”后取第一条内容行。
    """
    try:
        items = page.evaluate(
            """() => {
                const SKIP = /^(计分|未开始|未读|进行中|已完成|未完成|未签到|已签到|未观看|已观看)$/;
                const isMeta = (l) => /^\\d{1,2}[-月]\\d{1,2}/.test(l) || /截止|开课|天后/.test(l)
                                      || /\\d+\\s*\\/\\s*\\d+\\s*页/.test(l);
                const out = [];
                document.querySelectorAll('li.unfinished-study__item').forEach((li, idx) => {
                    const lines = (li.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                    if (!lines.length) return;
                    const type = lines[0];
                    const scored = lines.some(l => l.includes('计分'));
                    const status = lines.find(l => /未开始|未读|进行中|已完成|未完成|未签到|已签到/.test(l)) || '未开始';
                    const body = lines.slice(1).filter(l => !SKIP.test(l) && !isMeta(l));
                    const name = body[0]
                                 || lines.slice(1).sort((x, y) => y.length - x.length)[0]
                                 || lines[0];
                    const pm = (lines.join(' ').match(/(\\d+)\\s*\\/\\s*(\\d+)\\s*页/) || []);
                    out.push({idx: idx, type: type, scored: scored, status: status, name: name,
                              page_done: pm[1] ? Number(pm[1]) : null,
                              page_total: pm[2] ? Number(pm[2]) : null});
                });
                return out;
            }"""
        )
    except Exception as e:
        log(f"parse_todo_items 失败: {e}")
        return [], []
    items = items or []
    # 目标候选：视频/课件/图文，且状态未完成（图文是"未读"）。
    # 是否计分、是否在所选类型范围内，由 study_course 的 in_scope 决定。
    targets = [it for it in items
               if it["type"] in ("视频", "课件", "图文") and "未" in it["status"]]
    return items, targets


def refresh_todo_list(page, retries=5, wait=3000):
    """确认待办列表状态并解析。返回 (all_items, targets, state)
    state: 'ok'=列表正常 | 'empty'=页面显示“暂无未完成” | 'fail'=多次重试仍加载不出来"""
    all_items, targets = parse_todo_items(page)
    if all_items:
        return all_items, targets, "ok"
    attempt = 0
    while attempt < retries:
        txt = page_text(page, 800).replace(" ", "")
        if "暂无未完成" in txt or ("暂无" in txt and "未完成" in txt):
            log("页面显示“暂无未完成”，该课程无待办，直接跳过。")
            return [], [], "empty"
        attempt += 1
        log(f"待办列表尚未加载出来（第 {attempt}/{retries} 次重试）……")
        page.wait_for_timeout(wait)
        all_items, targets = parse_todo_items(page)
        if all_items:
            return all_items, targets, "ok"
    return [], [], "fail"


def check_quiz(page):
    """检测弹题：出现可见的 提交/下一题/确定 等按钮视为弹题"""
    try:
        for kw in ("提交", "下一题", "确定"):
            loc = page.get_by_role("button", name=kw)
            if loc.count() and loc.first.is_visible():
                return True
        text = page_text(page, 2500)
        for kw in ("请作答", "单选题", "多选题", "判断题", "填空题"):
            if kw in text:
                return True
    except Exception:
        pass
    return False


def handle_quiz(page):
    """弹题处理：把页面文字打到控制台和日志，暂停等用户作答"""
    text = page_text(page, 3000)
    log("========== 检测到弹题 ==========")
    log("题目页面文字如下，请阅读并作答：")
    for line in text.splitlines():
        line = line.strip()
        if line:
            log("  " + line)
    log("请在浏览器中完成作答，答完后回到本窗口按回车继续……")
    try:
        input()
    except EOFError:
        log("无法等待输入，跳过本题。")
        page.wait_for_timeout(15000)


def lesson_progress(page):
    """读取学习页“学习进度：x/y”（课件类）"""
    try:
        m = re.search(r"学习进度[：:]\s*(\d+)/(\d+)", page_text(page, 1500))
        if m:
            return int(m[1]), int(m[2])
    except Exception:
        pass
    return None, None


def ppt_mode(page, dwell, name):
    """课件（图片 PPT）翻页模式：点大纲页码逐页停留。

    实测（2026-11-23，应用统计学 项目1，47 页）：服务端按页记账，点第 N 页后
    「学习进度」立即变成 N/47，每页停留 1~2 秒就已计入，3 秒足够且有余量。
    因此默认 dwell=3，已读页从进度里跳过，只翻剩余页。
    """
    pages = page.locator(".page")
    total = pages.count()
    if total == 0:
        log(f"[{name}] 未找到大纲页码(.page)，这页不是课件播放页，放弃")
        return False
    try:
        cont = page.get_by_role("button", name="继续观看")
        if cont.count() and cont.first.is_visible():
            cont.first.click(timeout=3000)
            page.wait_for_timeout(1500)
    except Exception:
        pass

    a, b = lesson_progress(page)
    start = a if (a and a < total) else 0
    log(f"[{name}] PPT 课件：大纲 {total} 页，当前进度 {a}/{b}，"
        f"从第 {start + 1} 页开始，每页停留 {dwell} 秒")

    for i in range(start, total):
        check_stop(page, name)
        try:
            pg = pages.nth(i)
            if not pg.is_visible():
                pg.scroll_into_view_if_needed(timeout=3000)
            pg.click(timeout=5000)
        except Exception as e:
            log(f"[{name}] 点击第 {i + 1} 页失败: {str(e)[:80]}")
            continue
        page.wait_for_timeout(700)          # 等页面切换 + 上报
        if check_quiz(page):
            handle_quiz(page)
        waited = 0
        while waited < dwell:
            check_stop(page, name)
            if wait_if_paused(page, name):
                waited = 0
                continue
            page.wait_for_timeout(1000)
            waited += 1
        pa, pb = lesson_progress(page)
        if pb and pa is not None and pa >= pb:
            log(f"[{name}] 进度已满 {pa}/{pb}，提前结束翻页")
            return True
        if i % 5 == 4 or i == total - 1:     # 每 5 页打一行，别把日志刷爆
            log(f"[{name}] 已翻 {i + 1}/{total} 页，进度 {pa}/{pb}")

    a, b = lesson_progress(page)
    if b and a is not None:
        log(f"[{name}] 翻页完成，学习进度 {a}/{b}")
        return a >= b
    log(f"[{name}] 翻页完成但读不到学习进度，按未完成处理（下次重试）")
    return False


def force_mute(page):
    """强制静音页面所有 video（muted + 音量归零），防页面播放器重置静音状态"""
    try:
        page.evaluate(
            """() => {
                document.querySelectorAll('video').forEach(v => {
                    v.muted = true;
                    v.volume = 0;
                });
            }"""
        )
    except Exception:
        pass


PAUSE_FILE = os.path.join(BASE_DIR, "pause.flag")
STOP_FILE = os.path.join(BASE_DIR, "stop.flag")


class StopRequested(Exception):
    """GUI 点「结束」后写 stop.flag 触发：向上抛出，让 worker 收尾（落盘 + 关浏览器）"""


def stop_requested():
    return os.path.exists(STOP_FILE)


def check_stop(page=None, name=""):
    """检测结束指令：命中则尽力暂停播放并抛 StopRequested，交由调用方优雅收尾"""
    if not stop_requested():
        return
    log(f"[{name}] ⏹ 收到结束指令，停止当前条目并保存进度")
    if page is not None:
        try:
            page.evaluate(
                """() => {
                    document.querySelectorAll('video').forEach(v => { try { v.pause(); } catch(e){} });
                }"""
            )
        except Exception:
            pass
    raise StopRequested(name)


def wait_if_paused(page, name=""):
    """GUI 点「暂停」后写 pause.flag：检测到则暂停视频/停住翻页，等「继续」后恢复"""
    if not os.path.exists(PAUSE_FILE):
        return False
    log(f"[{name}] ⏸ 收到暂停指令，已暂停（等待继续…）")
    paused_video = False
    try:
        if page.locator("video").count() > 0:
            page.evaluate(
                """() => {
                    document.querySelectorAll('video').forEach(v => { if (!v.paused) { v.pause(); } });
                }"""
            )
            paused_video = True
    except Exception:
        pass
    while os.path.exists(PAUSE_FILE):
        page.wait_for_timeout(500)
    log(f"[{name}] ▶ 收到继续指令，恢复")
    if paused_video:
        try:
            page.evaluate(
                """() => {
                    document.querySelectorAll('video').forEach(v => {
                        v.muted = true; v.volume = 0; const p = v.play(); if (p) p.catch(()=>{});
                    });
                }"""
            )
        except Exception:
            pass
    return True


def video_mode(page, name, quick=False):
    """视频播放模式：实时获取播放状态为主判定，加超时兜底（防异常卡死）
    quick=True 时：检测到视频可播放即返回（不完整播放，用于快速遍历验收）"""
    log(f"[{name}] 检测到视频，进入视频播放模式{'（快速模式）' if quick else ''}")
    try:
        cont = page.get_by_role("button", name="继续观看")
        if cont.count() and cont.first.is_visible():
            cont.first.click(timeout=3000)
            page.wait_for_timeout(2000)
    except Exception:
        pass

    def vid_state():
        return page.evaluate(
            """() => {
                const v = document.querySelector('video');
                if (!v) return null;
                return {paused: v.paused, ended: v.ended,
                        t: Math.round(v.currentTime), d: Math.round(v.duration || 0)};
            }"""
        )

    if quick:
        # 快速模式：等 video 出现且能播放，确认后立即切换下一条
        deadline = time.time() + 30
        while time.time() < deadline:
            check_stop(page, name)
            if wait_if_paused(page, name):
                deadline = time.time() + 30
                continue
            st = vid_state()
            if st is not None:
                log(f"[{name}] 检测到视频（{st['t']}/{st['d']}）")
                if not st["paused"]:
                    log(f"[{name}] 视频可播放，切换到下一条（快速模式，不完整播放）")
                    return True
                if st["ended"]:
                    return True
            page.wait_for_timeout(3000)
        log(f"[{name}] 快速模式：30 秒内未检测到可播放视频，跳过")
        return False

    force_mute(page)
    page.evaluate(
        """() => {
            const v = document.querySelector('video');
            if (v) { v.muted = true; v.volume = 0; const p = v.play(); if (p) p.catch(()=>{}); }
        }"""
    )
    # 超时兜底：实时状态为主判定，超时用于防呆
    start_time = time.time()
    timeout_limit = 1800  # 拿不到时长时的默认兜底：30 分钟
    got_duration = False
    stale = 0
    last_t = -1
    while True:
        page.wait_for_timeout(10000)
        # 每轮轮询先检查 GUI 的「结束」与「暂停」指令
        check_stop(page, name)
        if wait_if_paused(page, name):
            start_time = time.time()
            continue
        # 每次轮询强制静音，防播放器把静音状态重置回去
        force_mute(page)
        elapsed = time.time() - start_time
        if elapsed > timeout_limit:
            log(f"[{name}] 超过最长等待 {timeout_limit}s 仍未结束，放弃本条（未确认完成）")
            return False
        st = vid_state()
        if st is None:
            log(f"[{name}] 找不到 video 元素，稍后重试")
            if page.locator("video").count() == 0 and "video" in page.url:
                log(f"[{name}] video 元素消失，页面可能已跳转，视为完成。")
                return True
            continue
        if st["d"] and not got_duration:
            got_duration = True
            timeout_limit = st["d"] * 2 + 300
            log(f"[{name}] 视频时长 {st['d']}s，最长等待 {timeout_limit}s（超时兜底）")
        log(f"[{name}] 播放状态: paused={st['paused']} ended={st['ended']} {st['t']}/{st['d']}")
        if st["ended"] or (st["d"] and st["t"] >= st["d"] - 1):
            log(f"[{name}] 视频播放完成")
            return True
        if st["paused"]:
            log(f"[{name}] 视频暂停，尝试恢复播放")
            page.evaluate(
                """() => {
                    const v = document.querySelector('video');
                    if (v) { v.muted = true; v.volume = 0; const p = v.play(); if (p) p.catch(()=>{}); }
                }"""
            )
        if st["t"] == last_t:
            stale += 1
            if stale >= 3:
                log(f"[{name}] 播放进度长时间不变，尝试点“继续观看”/重新播放")
                try:
                    cont = page.get_by_role("button", name="继续观看")
                    if cont.count() and cont.first.is_visible():
                        cont.first.click(timeout=3000)
                except Exception:
                    pass
                force_mute(page)
                stale = 0
        else:
            stale = 0
            last_t = st["t"]


def read_mode(page, name, scroll=False):
    """图文（未读资料）阅读模式。
    实测：图文打开停留 1.5 秒即被服务端记为已读，退出列表后该条直接从「未完成」消失，
    不需要滚动。所以默认只停 2 秒就返回；只有返回后发现仍是「未读」才用 scroll=True 兜底滚到底。"""
    if not scroll:
        log(f"[{name}] 检测到图文，停留 2 秒后返回（打开即计已读）")
        page.wait_for_timeout(2000)
        return True
    log(f"[{name}] 图文仍是未读，改用滚动模式再读一次")
    start = time.time()
    step = 0
    while time.time() - start < 40:
        check_stop(page, name)
        try:
            page.evaluate("() => window.scrollBy(0, Math.max(320, Math.round(window.innerHeight * 0.85)))")
        except Exception:
            log(f"[{name}] 页面已关闭或跳转，视为读完")
            return True
        step += 1
        page.wait_for_timeout(1200)
        try:
            bottom = page.evaluate(
                "() => (window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 8)")
        except Exception:
            bottom = True
        if bottom and step >= 3:
            break
    log(f"[{name}] 图文已滚到底（{step} 屏），本次读完")
    return True


def study_one(page, context, item, dwell, unfinished_url, quick=False):
    """刷单个待办条目（视频/课件），完成后返回未完成列表页"""
    name = item["name"]
    log(f"===== 开始学习: {name} | 类型={item['type']} | 状态={item['status']} =====")
    check_stop(page, name)
    before_tabs = len(context.pages)
    try:
        loc = page.locator("li.unfinished-study__item").filter(has_text=name).first
        loc.click(timeout=8000)
    except Exception as e:
        log(f"点击条目失败: {e}")
        return False
    page.wait_for_timeout(5000)

    if len(context.pages) > before_tabs:
        page = context.pages[-1]
        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(4000)

    # 学习页判断：先按条目类型定模式（课件条目里也可能挂着"继续观看"按钮），
    # 类型不可靠时才嗅探 video。视频是懒加载的（新前端 ai-workspace 要 8~10 秒才挂 <video>），
    # 轮询最多 12 秒，避免误判成课件
    itype = (item.get("type") or "").strip()
    if itype == "图文":
        ok = read_mode(page, name)
    elif itype == "课件":
        ok = ppt_mode(page, dwell, name)
        if not ok:
            try:
                if page.locator("video").count() > 0:
                    log(f"[{name}] 课件模式失败但检测到视频，改走视频播放模式")
                    ok = video_mode(page, name, quick=quick)
            except Exception:
                pass
    else:
        has_video = False
        for _ in range(8):
            try:
                if page.locator("video").count() > 0:
                    has_video = True
                    break
            except Exception:
                pass
            page.wait_for_timeout(1500)

        if has_video:
            ok = video_mode(page, name, quick=quick)
        else:
            ok = ppt_mode(page, dwell, name)
            # 课件模式失败（如 .page 元素不存在）：回头再确认一次是否有 video（懒加载更慢的情况）
            if not ok:
                try:
                    if page.locator("video").count() > 0:
                        log(f"[{name}] 课件模式失败但检测到视频，改走视频播放模式")
                        ok = video_mode(page, name, quick=quick)
                except Exception:
                    pass

    # 返回未完成列表页（SPA 同页跳转，直接 goto 带 tab=unfinished 的 URL 最稳）
    try:
        page.goto(unfinished_url, timeout=60000, wait_until="domcontentloaded")
    except Exception as e:
        log(f"返回列表页失败: {e}")
    page.wait_for_timeout(3000)

    # 图文兜底：返回后该条若仍是「未读」，说明"打开即已读"没生效，再点开滚到底一次
    if itype == "图文":
        try:
            items_now, _ = parse_todo_items(page)
            still_unread = any(it["name"] == name and it["type"] == "图文" and "未" in it["status"]
                               for it in items_now)
        except Exception:
            still_unread = False
        if still_unread:
            check_stop(page, name)
            before_tabs = len(context.pages)
            try:
                page.locator("li.unfinished-study__item").filter(has_text=name).first.click(timeout=8000)
                page.wait_for_timeout(4000)
                if len(context.pages) > before_tabs:
                    page = context.pages[-1]
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    page.wait_for_timeout(2000)
                ok = read_mode(page, name, scroll=True)
            except Exception as e:
                log(f"[{name}] 图文兜底重读失败: {e}")
            try:
                page.goto(unfinished_url, timeout=60000, wait_until="domcontentloaded")
            except Exception:
                pass
            page.wait_for_timeout(3000)
    return ok


def open_course(page, entry):
    """从课程列表页点击进入课程，返回课程名（找不到卡片时关弹窗+刷新重试）"""
    course_name = entry_name(entry)
    log(f"进入课程: {entry['txt'][:60]}")
    card = page.locator("div.lesson-cardS").filter(has_text=course_name).first
    for attempt in range(3):
        try:
            card.click(timeout=8000)
            page.wait_for_timeout(4000)
            return course_name
        except Exception as e:
            log(f"点击课程卡片失败（第 {attempt + 1} 次重试）: {str(e)[:120]}")
            try:
                dismiss_popups(page)
            except Exception:
                pass
            try:
                page.goto(INDEX_URL, timeout=30000, wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
            except Exception:
                pass
            try:
                click_tab(page, "我听的课")
                page.wait_for_timeout(2500)
            except Exception:
                pass
    raise RuntimeError(f"多次重试仍无法进入课程 {course_name}")


def in_scope_item(t, only="all", scored="only", mode=None):
    """单条待办是否在当前范围/口径内可刷（抽成模块级便于自测）。

    only   = all（视频+课件+图文）/ video / ppt / tuwen
    scored = only（只计分）/ all（含不计分）
    图文：计分图文两个口径都算；不计分图文只有「含不计分」才读；只刷图文时不看计分。"""
    mode = scored if mode is None else mode
    ttype = t.get("type")
    if ttype == "图文":
        if only == "tuwen":
            return True
        if only != "all":
            return False
        return bool(t.get("scored")) or mode == "all"
    if ttype in ("视频", "课件"):
        if only == "tuwen":
            return False
        if not (t.get("scored") or mode == "all"):
            return False
        if only == "video":
            return ttype == "视频"
        if only == "ppt":
            return ttype == "课件"
        return True
    return False


def recalc_after_refresh(state_now, done_name, done_ok, targets_old, targets_all_old,
                         items_now, targets_now, in_scope, visited,
                         type_cnt, type_cnt_all, count_types, scored):
    """刷完一条后重载未完成列表，折算新的目标清单与分类型分布。

    state_now == "fail"（列表没读出来）时不做清零：只把刚处理完的那一条从旧清单里去掉，
    分布沿用开刷时的快照。否则「读不到列表」会被当成「范围内剩余 0」，进而误标「已刷完」。
    返回 (targets, targets_all, type_now, n_count, type_all_now, n_count_all)。"""
    if state_now == "fail":
        keep = [x for x in targets_old if not (done_ok and x["name"] == done_name)]
        if done_ok:
            keep_all = [x for x in targets_all_old if x["name"] != done_name]
        else:
            keep_all = list(targets_all_old)
        return (keep, keep_all, dict(type_cnt), sum(type_cnt.values()),
                dict(type_cnt_all), sum(type_cnt_all.values()))
    targets = [x for x in targets_now if in_scope(x) and x["name"] not in visited]
    targets_all = [x for x in targets_now if in_scope(x, "all") and x["name"] not in visited]
    type_now = count_types(items_now, scored)
    type_all_now = count_types(items_now, "all")
    return (targets, targets_all, type_now, sum(type_now.values()),
            type_all_now, sum(type_all_now.values()))


def study_course(page, context, entry, dwell, max_lessons, quick=False, only="all", scored="only"):
    """刷单门课程：进课程 -> 未完成 -> 逐个刷目标。返回 (本次刷完数, 该课剩余目标数, 目标总数, 类型分布, 统计条目数)
    only   = all（视频+课件）/ video（只刷视频）/ ppt（只刷课件）/ tuwen（只刷图文）
    scored = only（只算计分条目）/ all（含不计分：视频、课件、未读图文一起刷）
    only=tuwen 时图文本身大多不计分，scored 自动按 all 处理，免得面板显示 0 目标"""
    if only == "tuwen":
        scored = "all"
    course_name = open_course(page, entry)

    log("点击“未完成”……")
    click_text(page, "未完成")
    page.wait_for_timeout(2500)
    unfinished_url = page.url
    log(f"未完成列表 URL: {unfinished_url}")

    # 解析待办（异步加载，0 条时重试；页面显示“暂无未完成”则直接跳过）
    all_items, targets, state = refresh_todo_list(page)

    def in_scope(t, mode=None):
        """mode：统计/刷课口径，默认用本次运行的 scored；另一口径用来算「含不计分」那套数"""
        return in_scope_item(t, only, scored, mode)

    raw_targets = list(targets)
    targets = [t for t in raw_targets if in_scope(t)]
    targets_only = [t for t in raw_targets if in_scope(t, "only")]
    targets_all = [t for t in raw_targets if in_scope(t, "all")]

    def count_types(items, mode):
        d = {}
        for it in items:
            if mode == "only" and not it.get("scored"):
                continue
            k = it.get("type", "其他") or "其他"
            d[k] = d.get(k, 0) + 1
        return d

    scope_txt = {"all": "全部（视频+课件）" if scored == "only" else "全部（视频+课件+图文）",
                 "video": "只刷视频", "ppt": "只刷课件", "tuwen": "只刷图文"}.get(only, "全部")
    if scored == "all" and only != "tuwen":
        scope_txt += "，含不计分"
    # 统计口径：scored=only 只算计分条目；all 则连不计分一起算（面板"总目标"/"类型分布"用）
    type_cnt = count_types(all_items, scored)
    type_cnt_only = count_types(all_items, "only")
    type_cnt_all = count_types(all_items, "all")
    n_count = sum(type_cnt.values())
    n_count_all = sum(type_cnt_all.values())

    def alt_snapshot(all_target_n):
        """「含不计分」口径快照：切勾选框时面板直接切这套数，无需重跑检查"""
        return {"total": n_count_all, "target": all_target_n,
                "scope_remaining": all_target_n, "type_dist": type_cnt_all}

    cnt_txt = "全部计分" if scored == "only" else "含不计分"
    log(f"[{course_name}] 待办共 {len(all_items)} 条，{cnt_txt} {n_count} 条，范围「{scope_txt}」内可刷目标：{len(targets)} 条")
    if type_cnt:
        dist = " · ".join(f"{k}×{v}" for k, v in type_cnt.items())
        log(f"[{course_name}] 未完成类型分布（{cnt_txt}）：{dist}")
    for i, t in enumerate(targets[:10]):
        log(f"  [{i}] {t['name']} ({t['status']})")
    if len(targets) > 10:
        log(f"  ... 共 {len(targets)} 条")

    n_all = len(targets)  # 未截断的真实目标数（--max-lessons 只限制本次刷几条，不改剩余数口径）
    if max_lessons > 0:
        targets = targets[: max_lessons]
        log(f"本次该课程仅刷前 {len(targets)} 条（--max-lessons）")

    if not targets:
        if state == "empty":
            log(f"[{course_name}] 暂无未完成待办，视为已刷完。")
            save_course_progress(course_name, n_count, 0, type_cnt, target=0, scope=only, scored=scored,
                                 alt=alt_snapshot(0))
            return 0, 0, 0, type_cnt, n_count, alt_snapshot(0)
        if state == "fail":
            log(f"[{course_name}] 多次重试（5 次）后待办仍为空，按无任务处理（之后刷课跳过，下次检查重新评估）。")
            # remaining 返回 None：worker 那边会「跳过、进度记录保持不变」，绝不把进度写成剩余 0
            return 0, None, 0, type_cnt, n_count, None
        log(f"[{course_name}] 范围「{scope_txt}」内没有可刷目标（其他类型可能仍有待办），本课本次跳过。")
        _alt = alt_snapshot(len(targets_all))
        save_course_progress(course_name, n_count, 0, type_cnt, target=0, scope=only, scored=scored, alt=_alt)
        return 0, 0, 0, type_cnt, n_count, _alt  # target=0：GUI 显示"无任务"，不显示残留剩余数

    done = 0
    total = len(targets)
    visited = set()  # 快速模式下：不播放就不会从未完成消失，记已检测过的避免死循环

    if quick:
        # 快速模式 v2：纯列表遍历——连“点击视频”都跳过，只记录有哪些目标
        for i, t in enumerate(targets):
            if t["name"] in visited:
                continue
            visited.add(t["name"])
            done += 1
            log(f"[快速模式] ({i + 1}/{total}) 跳过点击，直接切换: {t['name']}")
        log(f"[{course_name}] 快速模式遍历完成：共检测 {done} 条目标（未点击、未播放）")
        # remaining 保持原目标数（未实际刷，进度不算减少）
        return done, total, total, type_cnt, n_count, alt_snapshot(len(targets_all))

    # 开刷即落盘一次：让面板立刻看到本课的剩余数与类型分布（不必等整门刷完）
    save_course_progress(course_name, n_count, n_all, type_cnt, target=n_all, scope=only, scored=scored,
                         alt=alt_snapshot(len(targets_all)))
    for i, t in enumerate(targets):
        check_stop(page, course_name)
        if t["name"] in visited:
            log(f"跳过已处理过的条目: {t['name']}")
            continue
        log(f"--- {course_name} 进度 {i + 1}/{total} ---")
        ok = False                       # 每条重置：异常时不能让上一条的 True 串到这一条
        try:
            ok = study_one(page, context, t, dwell, unfinished_url)
            if ok:
                done += 1
        except StopRequested:
            raise                      # 结束指令：交给 worker 收尾（落盘 + 关浏览器）
        except Exception as e:
            log(f"条目 {t['name']} 出现异常: {e}")
        # 重新加载未完成列表，更新状态（已完成的条目会消失）
        try:
            page.goto(unfinished_url, timeout=60000, wait_until="domcontentloaded")
            items_now, targets_now, state_now = refresh_todo_list(page)
            if state_now == "fail":
                # 慢加载很常见：再等 10 秒重读一轮，别急着当「没目标了」
                log(f"[{course_name}] 待办列表没读出来，再等 10 秒重读……")
                page.wait_for_timeout(10000)
                items_now, targets_now, state_now = refresh_todo_list(page, retries=2, wait=3000)
            if state_now == "fail":
                # 仍然读不到：绝不能拿空列表把「剩余」清零（那会误标「已刷完」）。
                # 只把刚处理完的那一条从旧清单里去掉，其余沿用上一次已知值，本课本次中止。
                log(f"[{course_name}] 未完成列表始终加载不出来：按已刷 {done} 条估计，"
                    f"本课本次中止（剩余未清零，下次检查会再校准）")
            targets, targets_all, type_now, n_count, type_all_now, n_count_all = \
                recalc_after_refresh(state_now, t["name"], ok, targets, targets_all,
                                     items_now, targets_now, in_scope, visited,
                                     type_cnt, type_cnt_all, count_types, scored)
            save_course_progress(course_name, n_count, len(targets), type_now, target=n_all,
                                 scope=only, scored=scored,
                                 alt={"total": n_count_all, "target": len(targets_all),
                                      "scope_remaining": len(targets_all),
                                      "type_dist": type_all_now})
            log(f"[{course_name}] 已刷 {done} 条，剩 {len(targets)} 条（进度已落盘）")
            if state_now == "fail":
                break                        # 列表不可读：结束本课，别拿空清单继续判完成
            if not targets:
                log(f"[{course_name}] 范围「{scope_txt}」内已无目标条目，本次完成。")
                break
        except StopRequested:
            raise
        except Exception:
            pass

    return done, len(targets), n_all, type_cnt, n_count, {
        "total": n_count_all, "target": len(targets_all),
        "scope_remaining": len(targets_all), "type_dist": type_cnt_all}


def win_toast(title, message):
    """Windows 10+ 系统通知（右下角 toast）。纯 PowerShell + WinRT，无需额外模块。"""
    try:
        import subprocess
        ps = r'''
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastText02"><text id="1"><![CDATA[TITLE]]></text><text id="2"><![CDATA[MSG]]></text></binding></visual></toast>')
$toast = New-Object Windows.UI.Notifications.ToastNotification($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('yuketang-auto').Show($toast)
'''
        title = title.replace("]]>", "]] >")
        message = message.replace("]]>", "]] >")
        ps = ps.replace("TITLE", title).replace("MSG", message)
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps], timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def notify_done(prog, total_done, course_count, quick=False):
    """刷课结束弹窗（PySide6 深色风格，与控制台一致），显示在屏幕顶部居中，并发送 Windows 通知。
    quick=True（检查模式）时文案改成「检查完成」，不谎称刷完了东西。"""
    log("========== 检查结束 ==========" if quick else "========== 刷课结束 ==========")
    try:
        from PySide6.QtCore import Qt, QTimer
        from PySide6.QtGui import QColor, QFont, QGuiApplication
        from PySide6.QtWidgets import (
            QApplication, QDialog, QHBoxLayout, QHeaderView, QLabel,
            QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
        )

        DONE_QSS = """
QDialog { background-color: #1e1f26; color: #e6e6e6; }
QLabel { color: #e6e6e6; }
QTableWidget {
    background-color: #262833; alternate-background-color: #2b2d3a;
    border: 1px solid #3a3d4d; border-radius: 8px;
    gridline-color: #333647; font-size: 13px;
}
QTableWidget::item { padding: 6px 4px; }
QHeaderView::section {
    background-color: #2f3242; color: #c9cdd8; border: none;
    border-bottom: 2px solid #3f4456; padding: 8px 4px; font-size: 13px; font-weight: bold;
}
QPushButton {
    background-color: #5b6ee1; color: white; border: none;
    border-radius: 6px; padding: 8px 22px; font-size: 13px; font-weight: 500;
}
QPushButton:hover { background-color: #6c7fe8; }
QPushButton:pressed { background-color: #4a5bc0; }
"""

        app = QApplication.instance() or QApplication([])
        app.setStyle("Fusion")
        app.setStyleSheet(DONE_QSS)

        dlg = QDialog()
        dlg.setWindowTitle("雨课堂检查完成" if quick else "雨课堂刷课完成")
        dlg.setFixedSize(520, 420)
        # 弹窗显示在屏幕顶部居中（避免 Qt 默认摆到屏幕底部）
        try:
            screen = QGuiApplication.primaryScreen().availableGeometry()
            dlg.move(screen.x() + (screen.width() - 520) // 2, screen.y() + 24)
        except Exception:
            pass

        root = QVBoxLayout(dlg)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)

        courses = prog.get("courses", {})
        title = QLabel("✓ 雨课堂检查完成" if quick else "✓ 雨课堂刷课完成")
        title.setFont(QFont("Microsoft YaHei UI", 16, QFont.Weight.Bold))
        root.addWidget(title)

        if quick:
            n_target = sum(int(v.get("target") or 0) for v in courses.values())
            n_remain = sum(int(v.get("remaining") or 0) for v in courses.values())
            sub_text = (f"本次检查 {course_count} 门课程，面板已刷新：范围内可刷 {n_target} 条、"
                        f"未完成共 {n_remain} 条。浏览器已关闭。")
        else:
            sub_text = f"本次处理 {course_count} 门课程，共刷完 {total_done} 个视频条目。浏览器已关闭。"
        sub = QLabel(sub_text)
        sub.setStyleSheet("color: #9aa0b4; font-size: 12px;")
        sub.setWordWrap(True)
        root.addWidget(sub)

        table = QTableWidget(0, 2)
        table.setHorizontalHeaderLabels(["课程", "状态"])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        hh = table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)

        table.setRowCount(len(courses))
        for row, (name, info) in enumerate(courses.items()):
            item_name = QTableWidgetItem(name)
            item_name.setForeground(QColor("#e6e6e6"))
            table.setItem(row, 0, item_name)

            status, st_color = ("可刷" if quick else "刷课中"), "#d29922"
            if info.get("target", 0) == 0:
                status, st_color = "无任务", "#8a91a8"
            elif info.get("done"):
                status, st_color = "已刷完 ✓", "#2ea043"
            else:
                if quick:
                    status = f"可刷 {info.get('target', 0)} 条"
                else:
                    status = f"剩余 {info.get('remaining', 0)} 条"
            item_st = QTableWidgetItem(status)
            item_st.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_st.setForeground(QColor(st_color))
            table.setItem(row, 1, item_st)
        root.addWidget(table, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        ok_btn = QPushButton("确认")
        ok_btn.clicked.connect(dlg.accept)
        btns.addWidget(ok_btn)
        root.addLayout(btns)

        dlg.show()
        # 同步发一条 Windows 系统通知（右下角 toast）
        win_toast("雨课堂检查完成" if quick else "雨课堂刷课完成", sub_text)
        # 60 秒无操作自动关闭：防止弹窗没人点「确认」时进程一直挂着，
        # GUI 靠 proc.poll() 判断结束会一直显示"刷课中"
        QTimer.singleShot(60000, dlg.accept)
        app.exec()
    except Exception as e:
        # 极端环境下 PySide6 不可用则退回纯文字记录
        log(f"完成弹窗显示失败（已降级为日志提示）: {str(e)[:100]}")


def run_parallel_worker(profile_dir, dwell, max_lessons, quick, headless, q, only="all", scored="only"):
    """并行 worker（独立进程）：从共享任务池动态领取课程，刷完领下一个；
    没有可刷课程时自动关闭本窗口退出。结果 (updates, total_done) 放入队列 q。
    收到结束指令（stop.flag）时抛 StopRequested，在 finally 里兜底落盘并关闭浏览器。"""
    if only == "tuwen":
        scored = "all"
    worker_tag = os.path.basename(profile_dir)
    updates = {}
    total_done = 0
    context = None
    try:
        with sync_playwright() as p:
            log(f"【{worker_tag}】正在启动 Edge（独立窗口，静音）……")
            context = p.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                channel="msedge",
                headless=headless,
                viewport={"width": 1280, "height": 800},
                args=["--mute-audio"],  # 浏览器内核级静音，页面 JS 无法取消
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(INDEX_URL, timeout=60000, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            if not wait_login(page):
                log(f"【{worker_tag}】登录检查未通过（请确认登录态），关闭本窗口。")
                return
            log("点击“我听的课”……")
            click_tab(page, "我听的课")
            page.wait_for_timeout(3000)

            # 动态领取循环：刷完一门 → 领下一门 → 没有可刷的 → 关窗口退出
            while True:
                check_stop(page, worker_tag)
                task = claim_next_task(worker_tag)
                if task is None:
                    log(f"【{worker_tag}】没有可刷的课程了，关闭本窗口退出。")
                    break
                course_name = task["name"]
                log(f"########## 【{worker_tag}】领取课程：{course_name} ##########")
                # name 必须一起带上：课程名可能含空格（Python WEB开发技术），
                # 丢了 name 就只能按空格截断，会点错同名前缀的那门课
                entry = {"txt": task["txt"], "name": task.get("name") or ""}
                try:
                    done, remaining, n_target, type_dist, n_scored, alt = study_course(
                        page, context, entry, dwell, max_lessons, quick=quick, only=only,
                        scored=scored)
                except StopRequested:
                    raise                      # 交给 finally 收尾
                except Exception as e:
                    log(f"[{course_name}] 本门课程出现异常，跳过: {str(e)[:150]}")
                    go_to_my_courses(page)
                    continue
                total_done += done

                # 更新进度记录（只更新本 worker 的课程，带锁合并写盘）
                if remaining is None:
                    log(f"[{course_name}] 待办列表加载失败，本次跳过；进度记录保持不变。")
                    go_to_my_courses(page)
                    continue
                info = updates.get(course_name)
                if info is None:
                    # 第一次写这课：读 progress.json 里已存的总数/分类型基线，避免覆盖丢了
                    saved = {}
                    try:
                        saved = load_progress().get("courses", {}).get(course_name, {}) or {}
                    except Exception:
                        saved = {}
                    same_ctx = ((saved.get("scope") or "all") == only
                                and (saved.get("scored") or "only") == scored)
                    same_cnt = (saved.get("scored") or "only") == scored
                    info = {"scope": only, "scored": scored,
                            "total": (saved.get("total", 0) or 0) if same_cnt else 0,
                            "remaining": 0, "done": False,
                            "target": (saved.get("target", 0) or 0) if same_ctx else 0,
                            "scope_remaining": 0,
                            "type_base": saved.get("type_base") or {},
                            "total_all": saved.get("total_all", 0) or 0,
                            "target_all": saved.get("target_all", 0) or 0,
                            "type_base_all": saved.get("type_base_all") or {}}
                info["scope"] = only
                info["scored"] = scored
                # 总目标/剩余：当前统计口径下的条目数（计分 / 含不计分），同一口径内只增不减
                info["total"] = max(info.get("total", 0), n_scored)
                info["remaining"] = n_scored
                # 完成度用当前范围的：target（范围内目标总数，只增不减）/ scope_remaining
                info["target"] = max(int(info.get("target", 0) or 0), n_target)
                info["scope_remaining"] = remaining
                info["done"] = (remaining == 0)
                # 同口径护栏：分布里还有范围内未完成条目时，不能被记成「已刷完」
                left_in_scope = sum(int(v or 0) for k, v in (type_dist or {}).items()
                                    if k in scope_type_names(only, scored))
                if info["scope_remaining"] <= 0 and left_in_scope > 0:
                    info["scope_remaining"] = left_in_scope
                    info["done"] = False
                info["type_dist"] = type_dist
                # 分类型基线（各类型的"总数"）：只增不减，首次见到该类型时以当时剩余数为基准，
                # 之后 GUI 用 基线 - 当前剩余 得到"该类已刷多少"。页面只给未完成列表，没有基线算不出完成数。
                base = info.get("type_base") or {}
                for k, v in (type_dist or {}).items():
                    base[k] = max(int(base.get(k, 0) or 0), int(v))
                info["type_base"] = base
                # 含不计分口径同份写入：勾选框切换时面板直接用这套数，不重跑检查
                if alt:
                    info["total_all"] = max(int(info.get("total_all", 0) or 0), int(alt.get("total", 0)))
                    info["remaining_all"] = int(alt.get("total", 0) or 0)
                    info["target_all"] = max(int(info.get("target_all", 0) or 0), int(alt.get("target", 0)))
                    info["scope_remaining_all"] = int(alt.get("scope_remaining", 0) or 0)
                    info["type_dist_all"] = alt.get("type_dist") or {}
                    base_all = info.get("type_base_all") or {}
                    for k, v in (alt.get("type_dist") or {}).items():
                        base_all[k] = max(int(base_all.get(k, 0) or 0), int(v))
                    info["type_base_all"] = base_all
                updates[course_name] = info
                save_progress_merge(updates)
                if n_target == 0:
                    status_txt = "无任务（该范围无目标）"
                elif info["done"]:
                    status_txt = "已刷完 ✓"
                else:
                    status_txt = f"剩余 {remaining} 条"
                log(f"[{course_name}] 本次刷完 {done} 条，{status_txt}（进度已记录到 progress.json）")

                # 切回“我听的课”列表，准备领下一门
                go_to_my_courses(page)

            log(f"【{worker_tag}】本窗口刷课结束，正在关闭浏览器……")
    except StopRequested:
        log(f"【{worker_tag}】收到结束指令，停止刷课并保存进度……")
    except Exception as e:
        log(f"【{worker_tag}】异常退出: {str(e)[:200]}")
    finally:
        # 兜底：无论正常结束、被结束、还是出错，都先把本窗口的进度写盘，再关浏览器
        try:
            if updates:
                save_progress_merge(updates)
                log(f"【{worker_tag}】退出前兜底写盘 {len(updates)} 门课程进度")
        except Exception as e:
            log(f"【{worker_tag}】退出前写盘失败: {str(e)[:150]}")
        try:
            if context is not None:
                context.close()
                log(f"【{worker_tag}】浏览器已关闭")
        except Exception:
            pass
        try:
            q.put((updates, total_done))
        except Exception:
            pass


def init_task_pool(entries, skip_no_task=False, only="all", scored="only"):
    """把课程列表写入共享任务池（tasks.json），供并行 worker 动态领取。
    skip_no_task=True（刷课模式）：跳过已确认无任务（target=0）的课程——只在该课的记录
    与当前范围（only）+ 统计口径（scored）都一致时才算"无任务"，避免换了范围/勾了含不计分
    把还有任务的课误跳过；未检查过的课程正常进池，刷课时会现场检查一次（5 次重试仍空则按
    无任务记录，之后跳过）。直到下次检查状态重新评估。"""
    if only == "tuwen":
        scored = "all"
    no_task_names = set()
    if skip_no_task:
        try:
            prog = load_progress()
            courses = prog.get("courses") or {}
        except Exception:
            courses = {}
        no_task_names = {n for n, i in courses.items()
                         if i.get("target", 0) == 0
                         and (i.get("scope") or "all") == only
                         and (i.get("scored") or "only") == scored}
        if no_task_names:
            log(f"跳过 {len(no_task_names)} 门已确认无任务的课程（下次检查状态会重新评估）：")
            for n in sorted(no_task_names):
                log(f"  - {n}")
    tasks = []
    name_count = {}
    for e in entries:
        name = entry_name(e)
        name_count[name] = name_count.get(name, 0) + 1
        if name in no_task_names:
            continue
        tasks.append(
            {"name": name, "txt": e["txt"],
             "status": "pending", "owner": ""}
        )
    dupes = {n: c for n, c in name_count.items() if c > 1}
    if dupes:
        log("注意：课程名重复，这些课可能被混到一起：")
        for n, c in sorted(dupes.items()):
            log(f"  - {n} ×{c}（各卡片原文："
                + "；".join(e["txt"][:50] for e in entries if entry_name(e) == n) + "）")
    try:
        with open(TASKS_FILE, "w", encoding="utf-8") as f:
            json.dump({"updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                       "tasks": tasks}, f, ensure_ascii=False, indent=2)
        log(f"任务池已初始化：{len(tasks)} 门课程待领取。")
    except Exception as e:
        log(f"初始化任务池失败: {e}")


def claim_next_task(worker_tag):
    """带锁领取一个没人刷的课程；没有可刷课程时返回 None（该 worker 应关闭退出）"""
    lock_path = TASKS_FILE + ".lock"
    fd = None
    for _ in range(50):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.2)
    if fd is None:
        # 拿不到锁放弃本次领取：避免无锁裸写导致同一课程被两个窗口重复领
        log("任务领取：锁占用超时（10 秒），本窗口本次放弃领取。")
        return None
    try:
        try:
            with open(TASKS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        for task in data["tasks"]:
            if task["status"] == "pending":
                task["status"] = "running"
                task["owner"] = worker_tag
                try:
                    with open(TASKS_FILE, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=2)
                except Exception as e:
                    log(f"任务领取：写 tasks.json 失败（{e}），放弃该任务，避免重复领取。")
                    return None
                return task
        return None
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.remove(lock_path)
            except Exception:
                pass


def sync_profile_auth(src, dst):
    """把主 profile 的登录态覆盖到副本（cookie + 解密 key + localStorage）。

    Chromium 的 cookie 用 Local State 里的 os_crypt key 加密，两者必须同源，
    所以一起覆盖；Local Storage 的 LevelDB 整目录替换，避免新旧 .ldb 混在一起。
    """
    os.makedirs(dst, exist_ok=True)
    for rel in ("Local State", os.path.join("Default", "Network", "Cookies")):
        s = os.path.join(src, rel)
        d = os.path.join(dst, rel)
        if not os.path.exists(s):
            continue
        os.makedirs(os.path.dirname(d) or dst, exist_ok=True)
        shutil.copy2(s, d)

    src_ls = os.path.join(src, "Default", "Local Storage")
    dst_ls = os.path.join(dst, "Default", "Local Storage")
    if os.path.isdir(src_ls):
        shutil.rmtree(dst_ls, ignore_errors=True)
        shutil.copytree(src_ls, dst_ls, dirs_exist_ok=True)

    # 清掉副本里可能残留的 SQLite 事务日志，否则新库会被旧事务污染
    for name in ("Cookies-journal", "Cookies-wal", "Cookies-shm"):
        p = os.path.join(dst, "Default", "Network", name)
        if os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass


def ensure_parallel_profiles(parallel):
    """并行模式：确保 edge_profile_2/3 的登录态与主 profile 一致。

    注意：副本「已存在」也必须重新同步。早期版本只在副本不存在的第一次复制，
    副本停在三周前的 cookie 上，打开就是登录页，逼着用户重新扫码。
    """
    for i in range(2, parallel + 1):
        dst = f"{PROFILE_DIR}_{i}"
        if not os.path.exists(dst):
            log(f"【profile】首次创建登录态副本 → {os.path.basename(dst)} ……")
            try:
                time.sleep(1)  # 等主 profile 的 Edge 完全释放
                shutil.copytree(
                    PROFILE_DIR, dst,
                    ignore=shutil.ignore_patterns("Singleton*", "*.lock", "lockfile"),
                )
            except Exception as e:
                log(f"【profile】复制失败: {str(e)[:150]}")
                continue
        try:
            sync_profile_auth(PROFILE_DIR, dst)
            log(f"【profile】{os.path.basename(dst)} 登录态已与主 profile 同步（无需重新扫码）")
        except Exception as e:
            log(f"【profile】{os.path.basename(dst)} 同步失败: {str(e)[:150]}")


def cleanup_stale_locks():
    """启动时清理残留的 .lock 文件（GUI「结束」强杀 worker 的瞬间可能残留，
    不清理会导致之后所有写盘都拿不到锁、降级为放弃写入）；同时清掉上次遗留的结束标记"""
    for p in (PROGRESS_FILE + ".lock", TASKS_FILE + ".lock", STOP_FILE):
        try:
            if os.path.exists(p):
                os.remove(p)
                log(f"已清理残留文件: {os.path.basename(p)}")
        except Exception:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="雨课堂自动刷课（跨课程，视频+计分+未完成）")
    ap.add_argument("--course", default=None, help="课程名（模糊匹配），只刷该课程；不填则刷所有课程")
    ap.add_argument("--dwell", type=int, default=3, help="课件每页停留秒数（默认 3，视频用不到）")
    ap.add_argument("--max-lessons", type=int, default=0, help="每门课程最多刷几个条目（0=全部）")
    ap.add_argument("--headless", action="store_true", help="无头模式，不显示浏览器窗口")
    ap.add_argument("--all-semesters", action="store_true", help="刷全部学期的课程（默认只刷最新学期）")
    ap.add_argument("--quick", action="store_true", help="检查模式：遍历目标列表，不点击不播放")
    ap.add_argument("--parallel", type=int, default=1, choices=[1, 2, 3],
                    help="同时刷课的课程数（最多 3，默认 1）")
    ap.add_argument("--only", default="all", choices=["all", "video", "ppt", "tuwen"],
                    help="刷课范围：all=视频+课件（默认），video=只刷视频，ppt=只刷课件，tuwen=只刷图文")
    ap.add_argument("--scored", default="only", choices=["only", "all"],
                    help="计分口径：only=只刷计分条目（默认），all=含不计分（视频/课件/未读图文一起刷）")
    ap.add_argument("--status", action="store_true", help="只查看进度记录，不刷课")
    if argv is None:
        argv = sys.argv[1:]
    argv = [a for a in argv if a != "--auto-cli"]  # 单文件模式：剔除自身 CLI 标记
    args = ap.parse_args(argv)

    log("=== 雨课堂自动刷课脚本 v7 启动 ===")
    cleanup_stale_locks()

    prog = load_progress()
    if args.status:
        print_progress_summary(prog)
        return

    # 1) 用主 profile 启动 Edge 解析课程列表
    with sync_playwright() as p:
        log("正在启动 Edge（独立 profile，可最小化窗口，脚本照常运行）……")
        context = p.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            channel="msedge",
            headless=args.headless,
            viewport={"width": 1280, "height": 800},
            args=["--mute-audio"],  # 浏览器内核级静音，页面 JS 无法取消
        )
        page = context.pages[0] if context.pages else context.new_page()

        page.goto(INDEX_URL, timeout=60000, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        if not wait_login(page):
            context.close()
            return

        log("点击“我听的课”……")
        click_tab(page, "我听的课")
        page.wait_for_timeout(3000)

        entries = find_course_entries(page)
        for attempt in range(3):
            if entries:
                break
            log(f"未识别到课程卡片（第 {attempt + 1} 次重试）……")
            dismiss_popups(page)
            click_tab(page, "我听的课")
            page.wait_for_timeout(3000)
            entries = find_course_entries(page)
        if not entries:
            log("多次重试仍未识别到课程卡片，请检查登录状态或页面是否正常。")
            log("当前页面文本：" + page_text(page, 800).replace("\n", " "))
            context.close()
            return

        if args.course:
            matched = [e for e in entries if args.course in e["txt"]]
            if not matched:
                log(f"未找到课程“{args.course}”，可选课程：")
                for e in entries:
                    log(f"  {e['txt'][:60]}")
                context.close()
                return
            entries = matched
        elif not args.all_semesters:
            semester, entries = filter_latest_semester(entries)
            log(f"默认只刷最新学期【{semester}】的课程（--all-semesters 可刷全部学期）")

        log(f"共识别到 {len(entries)} 门课程：")
        for e in entries:
            log(f"  - {e['txt'][:60]}")
        print_progress_summary(prog)
        # with 退出即关闭解析用的 Edge

    # 2) 并行准备：复制 profile + 初始化共享任务池（worker 动态领取，互不重复）
    parallel = max(1, min(3, args.parallel))
    if args.course:
        parallel = 1  # 指定单门课程时不需要并行
    if args.quick:
        parallel = 1  # 检查模式固定单窗口，不受并行数影响
    if parallel > 1:
        ensure_parallel_profiles(parallel)
    init_task_pool(entries, skip_no_task=not args.quick, only=args.only, scored=args.scored)
    scope_txt = {"all": "视频+课件" if args.scored == "only" else "视频+课件+图文",
                 "video": "只刷视频", "ppt": "只刷课件",
                 "tuwen": "只刷图文"}.get(args.only, "视频+课件")
    if args.scored == "all" and args.only != "tuwen":
        scope_txt += "，含不计分"
    log(f"刷课范围：{scope_txt}")
    log(f"{'并行' if parallel > 1 else '串行'}刷课：{parallel} 个窗口，动态领取课程（同一课程不会被重复领取）。")

    # 3) 启动 worker（并行 = 多进程动态领取；串行 = 单进程同样动态领取）
    mp_ctx = multiprocessing.get_context("spawn")
    q = mp_ctx.Queue()
    jobs = []
    for i in range(parallel):
        profile_dir = PROFILE_DIR if i == 0 else f"{PROFILE_DIR}_{i + 1}"
        jobs.append(mp_ctx.Process(
            target=run_parallel_worker,
            args=(profile_dir, args.dwell, args.max_lessons, args.quick, args.headless, q,
                  args.only, args.scored),
            daemon=True,  # 主进程退出时子进程自动终止，防止结束/停止后残留孤儿进程
        ))
    for j in jobs:
        j.start()
    # 收结果：正常时阻塞等待；收到结束指令后给各窗口限时收尾，避免无限等
    results = []
    grace_deadline = None
    while len(results) < len(jobs):
        try:
            results.append(q.get(True, 2))
            continue
        except queue.Empty:
            pass
        if not any(j.is_alive() for j in jobs):
            log("所有窗口已退出但结果未全部上报，按已收到的结果汇总。")
            break
        if stop_requested():
            if grace_deadline is None:
                grace_deadline = time.time() + 20
                log("已收到结束指令，等待各窗口保存进度并关闭浏览器（最多 20 秒）……")
            elif time.time() > grace_deadline:
                log("窗口未在限期内退出，跳过剩余等待直接汇总。")
                break
    for j in jobs:
        j.join(timeout=15)
    if any(j.is_alive() for j in jobs):
        log("仍有窗口未退出，跳过剩余等待（主进程退出时它们会被一并终止）。")

    # 4) 汇总进度并弹窗
    stopped = stop_requested()  # 用户点的「结束」：不再弹完成窗，让进程立刻退出
    total_done = 0
    final = load_progress()
    for updates, done in results:
        final["courses"].update(updates)
        total_done += done
    save_progress(final)
    try:
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
            log("已清理结束标记 stop.flag")
    except Exception:
        pass
    if stopped:
        log("========== 刷课结束 ==========")
        log("已按「结束」指令退出：进度已保存，跳过完成弹窗。")
    else:
        notify_done(final, total_done, len(entries), quick=args.quick)


if __name__ == "__main__":
    # PyInstaller 打包后 multiprocessing spawn 需要此行，否则并行子进程会重复执行主程序
    multiprocessing.freeze_support()
    main(sys.argv[1:] if len(sys.argv) > 1 else None)
