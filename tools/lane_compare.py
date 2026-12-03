# -*- coding: utf-8 -*-
r"""采完就能用：同一批 .bin 上跑产线 xbase 与 ML，并扫 ML 门限。

为什么要有这个脚本
------------------
2026-12-03 上机后体感是「两个都不太准」，但体感没法区分是
  1) 数据本身分不开，2) 规则门限不对，3) ML 门限（0.60/0.35）不对，
  4) 还是站位/零点偏了。
`eval_lane_ml_runtime.py` 只认 compare_lane_models.FILES 里写死的旧文件，
新采的数据进不去，也不扫门限。这里补上：

  - `--dir` 任意目录（可多个），自动配对 `<stem>.bin` + `<stem>.labels.jsonl`；
  - 跑真产线链路（ActionRecognizer.push + analyze_file 的取数方式），
    口径与 lane_eval.py 一致：命中窗口 [t_start-0.5, t_end+0.5]、
    延迟 = 段内首个同向事件 - t_start、误报 = 不落在任何窗口内的事件；
  - `--sweep` 扫 (thr, release) 网格，按「准确率 > 延迟 > 误报」排序给推荐值。

性能要点（2026-12-03 实测踩过的坑）
-----------------------------------
单文件跑一次 `analyze_file` 要 ~82 s，瓶颈是 `PointCloudProcessor`（CFAR），
不是识别器。若扫 21 组门限就重跑 21 次 DSP，要半小时。
这里改成：**每个文件只做一次 DSP**，把逐帧点云缓存成 stream；
之后每种 crit / 每组门限只做 `rec.push()` 重放（~1–2 s）。
重放走的是同一个 `ActionRecognizer`，所以状态机、确认帧、最短间隔、
TARGET_LOST 复位都和产线一致，不是另写一套。

距离带
------
**不要用 labels 里的 `_meta.band`。** `segment_capture --auto-band` 取的是
lead 段 r 的 5–95 分位，1.0 m 站位会算成 ~[1.30, 2.50]，正好丢掉 1.02 那个
bin（AGENTS 记的「检出率 47%、RIGHT 只剩 31 帧」就是这个）。默认用覆盖
1.02 / 1.70 两个 bin 的宽带 (0.8, 2.6)。

只读，不改模型、不改采集数据。产物：
  outputs/lane-eval/lane-compare-<时间戳>.json
  outputs/lane-eval/lane-compare-<时间戳>.md

用法
----
    python tools/lane_compare.py                      # data/lane-cmp-* 全部
    python tools/lane_compare.py --dir data/lr3c      # 指定目录
    python tools/lane_compare.py --dir data/a --dir data/b --sweep
"""
import argparse
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..'))
sys.path.insert(0, os.path.join(ROOT, 'radar-pointcloud'))
sys.path.insert(0, HERE)

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='gbk', errors='replace')

import radar_source as rs  # noqa: E402

# 裸帧嗅探会把 1T2R 误判成 2T4R，产线脚本都钉死这一处。
rs.sniff_board_from_file = lambda path, scan=262144: '1t2r'

import lane_model as lm  # noqa: E402
from radar_actions import ActionRecognizer  # noqa: E402
from radar_dsp import PointCloudProcessor  # noqa: E402
from compare_lane_models import evaluate, labels_of  # noqa: E402

MODEL = os.path.join(ROOT, 'radar-pointcloud', 'models', 'lane_mlp.json')
OUTDIR = os.path.join(ROOT, 'outputs', 'lane-eval')
DEFAULT_GLOB = 'data/lane-cmp-*'
# 覆盖 1.02 / 1.70 两个 bin。固定带才能复现 11-25 的 70.5% 口径。
DEF_BAND = (0.8, 2.6)
PROC_KW = dict(cfar_scale=2.6, min_snr=7.0, min_range=0.681)
LANE_EV = ('LANE_LEFT', 'LANE_RIGHT')


def collect(dirs):
    pairs = []
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, '**', '*.bin'), recursive=True)):
            if os.path.exists(os.path.splitext(p)[0] + '.labels.jsonl'):
                pairs.append(os.path.abspath(p))
    seen, uniq = set(), []
    for p in pairs:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def load_stream(path, board='1t2r'):
    """一次 DSP，返回 [(t, pts), ...]。

    取数与 analyze_file 完全相同：读块 → parser.feed → asm.push →
    proc.process(pair[0], pair[1]) → t = 帧号 × 帧周期。
    """
    fp = rs.frame_period(board)
    parser, asm = rs.make_protocol(board)
    proc = PointCloudProcessor(**PROC_KW)
    stream = []
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            for rf in parser.feed(chunk):
                pair = asm.push(rf)
                if pair is None:
                    continue
                pts, _ = proc.process(pair[0], pair[1])
                stream.append((asm.frames * fp, pts))
    return stream


def replay(stream, band, crit, model=None, thr=None, release=None):
    """在缓存的点云上重放产线识别器，返回 [(t, side), ...]。"""
    kw = {}
    if crit == 'ml':
        kw = dict(lane_model=model)
        if thr is not None:
            kw['ml_thr'] = thr
        if release is not None:
            kw['ml_release'] = release
    rec = ActionRecognizer(band=band, crit=crit, top_k=1, min_pts=1, **kw)
    evs = []
    for t, pts in stream:
        r = rec.push(pts, t)
        for e in r['events']:
            n = e['name']
            if n == 'LANE_LEFT':
                evs.append((t, 'LEFT'))
            elif n == 'LANE_RIGHT':
                evs.append((t, 'RIGHT'))
    return evs


def score(items, crit, band, model=None, thr=None, release=None):
    """items: [(path, stream), ...]"""
    hit = {'LEFT': 0, 'RIGHT': 0}
    tot = {'LEFT': 0, 'RIGHT': 0}
    lat, fp, span_all = [], 0, 0.0
    rows = []
    for path, stream in items:
        if not stream:
            continue
        evs = replay(stream, band, crit, model, thr, release)
        span = stream[-1][0]
        r = evaluate(evs, labels_of(path), span)
        hit['LEFT'] += r['hit']['LEFT']
        hit['RIGHT'] += r['hit']['RIGHT']
        tot['LEFT'] += r['tot']['LEFT']
        tot['RIGHT'] += r['tot']['RIGHT']
        lat += r['lat']
        fp += r['fp']
        span_all += span
        rows.append(dict(
            file=os.path.relpath(path, ROOT).replace(os.sep, '/'),
            hit=r['hit']['LEFT'] + r['hit']['RIGHT'],
            tot=r['tot']['LEFT'] + r['tot']['RIGHT'],
            left='%d/%d' % (r['hit']['LEFT'], r['tot']['LEFT']),
            right='%d/%d' % (r['hit']['RIGHT'], r['tot']['RIGHT']),
            fp=r['fp'], fp_per_min=round(r['fp_per_min'], 2),
            minutes=round(span / 60.0, 2),
            lat=[round(x, 3) for x in r['lat']],
        ))
    n = hit['LEFT'] + hit['RIGHT']
    m = tot['LEFT'] + tot['RIGHT']
    srt = sorted(lat)
    if crit == 'ml' and model is not None:
        thr = model.thr if thr is None else thr
        release = model.release if release is None else release
    return dict(
        crit=crit, thr=thr, release=release,
        hit=hit, tot=tot, n=n, m=m, acc=round(n / max(m, 1), 4),
        lat_median=round(float(srt[len(srt) // 2]), 3) if srt else None,
        lat_p90=round(float(srt[int(len(srt) * 0.9)]), 3) if srt else None,
        fp=fp, fp_per_min=round(fp / max(span_all / 60.0, 1e-6), 2),
        minutes=round(span_all / 60.0, 2), rows=rows)


def pct(s):
    return '%d/%d = %.1f%%' % (s['n'], s['m'], 100.0 * s['n'] / max(s['m'], 1))


def rank_key(s):
    # 准确率优先；同准确率要更快的；再要更少误报
    return (-s['acc'], s['lat_median'] if s['lat_median'] is not None else 9.9,
            s['fp_per_min'])


def fmt_num(x, nd=2):
    return '-' if x is None else ('%.*f' % (nd, x))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description='左右移：规则 vs ML（同一批数据、上线口径），并扫 ML 门限')
    ap.add_argument('--dir', action='append', default=[],
                    help='数据目录，可多次；默认 data/lane-cmp-*')
    ap.add_argument('--sweep', action='store_true', help='扫 thr/release 网格')
    ap.add_argument('--thr-grid', default='0.45,0.50,0.55,0.60,0.65,0.70')
    ap.add_argument('--release-grid', default='0.25,0.35')
    ap.add_argument('--band', default='%.2f,%.2f' % DEF_BAND,
                    help='距离带 lo,hi，默认覆盖双 bin 的 %s' % (DEF_BAND,))
    ap.add_argument('--model', default=MODEL)
    ap.add_argument('--max-fp', type=float, default=None,
                    help='推荐门限的误报上限（次/分钟）；默认 = 规则的误报率')
    ap.add_argument('--tag', default=None, help='输出文件名标签，默认时间戳')
    a = ap.parse_args(argv)

    bob = tuple(float(x) for x in a.band.split(','))

    dirs = a.dir or glob.glob(os.path.join(ROOT, DEFAULT_GLOB))
    dirs = [d for d in dirs if os.path.isdir(d)]
    if not dirs:
        print('没找到数据目录。先跑采集（双击 启动-左右对比采集.cmd），')
        print('或用 --dir 指向含 *.bin + *.labels.jsonl 的目录。')
        return 1
    paths = collect(dirs)
    if not paths:
        print('目录里没有配对成功的 .bin + .labels.jsonl：')
        for d in dirs:
            print('  %s' % os.path.relpath(d, ROOT))
        return 2
    if not os.path.isfile(a.model):
        print('模型不存在：%s' % a.model)
        return 3

    model = lm.LaneModel.from_file(a.model)
    print('数据：%d 个文件，%d 个目录' % (len(paths), len(dirs)))
    for d in dirs:
        print('  %s' % os.path.relpath(d, ROOT))
    print('模型：%s  thr=%.2f release=%.2f  band=%.2f,%.2f'
          % (os.path.relpath(a.model, ROOT).replace(os.sep, '/'),
             model.thr, model.release, bob[0], bob[1]))

    t0 = time.time()
    items = []
    for p in paths:
        s = load_stream(p)
        print('  DSP %-46s %d 帧' % (os.path.relpath(p, ROOT), len(s)))
        items.append((p, s))
    t_dsp = time.time() - t0
    print('DSP 合计 %.1f s\n' % t_dsp)

    base_rule = score(items, 'xbase', bob)
    print('规则 xbase        %-18s 延迟 %s s  误报 %d (%.1f/min)'
          % (pct(base_rule), fmt_num(base_rule['lat_median']),
             base_rule['fp'], base_rule['fp_per_min']))
    base_ml = score(items, 'ml', bob, model)
    print('ML %.2f/%.2f        %-18s 延迟 %s s  误报 %d (%.1f/min)'
          % (model.thr, model.release, pct(base_ml),
             fmt_num(base_ml['lat_median']), base_ml['fp'], base_ml['fp_per_min']))
    d = (base_ml['acc'] - base_rule['acc']) * 100
    print('ML - 规则 = %+.1f 个百分点' % d)

    sweep = []
    if a.sweep:
        thrs = [float(x) for x in a.thr_grid.split(',') if x.strip()]
        rels = [float(x) for x in a.release_grid.split(',') if x.strip()]
        combos = [(t, r) for t in thrs for r in rels if 0.0 < r <= t]
        print('\n扫门限：%d 组（只重放识别器，不重跑 DSP）' % len(combos))
        for i, (t, r) in enumerate(combos, 1):
            s = score(items, 'ml', bob, model, t, r)
            sweep.append(s)
            print('  [%2d/%2d] thr=%.2f release=%.2f  %-18s 延迟 %s s  误报 %.1f/min'
                  % (i, len(combos), t, r, pct(s), fmt_num(s['lat_median']),
                     s['fp_per_min']))
        sweep.sort(key=rank_key)

    print('\n用时 %.1f s（DSP %.1f s）' % (time.time() - t0, t_dsp))

    # ---------------- 结论 ----------------
    # 只用准确率排序会选到 thr=0.45（命中高 1 段，但误报 9/min：游戏里每 7 秒
    # 假换道一次）。所以先卡误报上限，再比准确率/延迟。
    if sweep:
        cap = a.max_fp if a.max_fp is not None else base_rule['fp_per_min']
        ok = [s for s in sweep if s['fp_per_min'] <= cap + 1e-9]
        if ok:
            best = sorted(ok, key=rank_key)[0]
            best_note = '误报 ≤ %.1f/min' % cap
        else:
            best = sorted(sweep, key=lambda s: (s['fp_per_min'], -s['acc']))[0]
            best_note = '没有组合满足误报 ≤ %.1f/min，取误报最低' % cap
        best_acc = sweep[0]
        best_fp = sorted(sweep, key=lambda s: (s['fp_per_min'], -s['acc']))[0]
    else:
        best = best_acc = best_fp = base_ml
        best_note = '未扫参，用模型自带门限'
    L = []
    L.append('# 左右移：规则 vs ML（上线口径）\n')
    L.append('生成：%s  \n数据：%d 个文件，共 %.1f 分钟  \n'
             '模型：`%s`  \n距离带：%.2f–%.2f m（固定，覆盖 1.02 / 1.70 两 bin）\n'
             % (time.strftime('%Y-%m-%d %H:%M:%S'), len(paths),
                base_rule['minutes'],
                os.path.relpath(a.model, ROOT).replace(os.sep, '/'),
                bob[0], bob[1]))
    L.append('\n## 基线对比\n')
    L.append('| 判据 | 命中 | 准确率 | 延迟中位 | 延迟 P90 | 误报 | 误报/分钟 |')
    L.append('|---|---|---|---|---|---|---|')
    for name, s in (('规则 xbase', base_rule),
                    ('ML %.2f/%.2f' % (model.thr, model.release), base_ml)):
        L.append('| %s | %s | %.1f%% | %s s | %s s | %d | %.1f |'
                 % (name, pct(s), 100.0 * s['acc'],
                    fmt_num(s['lat_median']), fmt_num(s['lat_p90']),
                    s['fp'], s['fp_per_min']))
    L.append('\n**ML - 规则 = %+.1f 个百分点**\n' % d)

    if sweep:
        L.append('\n## 门限扫参（按准确率 > 延迟 > 误报排序）\n')
        L.append('| thr | release | 命中 | 准确率 | 延迟中位 | 误报/分钟 |')
        L.append('|---|---|---|---|---|---|')
        for s in sweep[:12]:
            L.append('| %.2f | %.2f | %s | %.1f%% | %s s | %.1f |'
                     % (s['thr'], s['release'], pct(s), 100.0 * s['acc'],
                        fmt_num(s['lat_median']), s['fp_per_min']))
        L.append('\n### 三个候选\n')
        L.append('| 用途 | thr | release | 命中 | 延迟中位 | 误报/分钟 |')
        L.append('|---|---|---|---|---|---|')
        for nm, s in (('平衡点（默认）', best), ('最高命中', best_acc),
                      ('最低误报', best_fp)):
            L.append('| %s | %.2f | %.2f | %s | %s s | %.1f |'
                     % (nm, s['thr'], s['release'], pct(s),
                        fmt_num(s['lat_median']), s['fp_per_min']))
        L.append('\n**推荐：thr=%.2f release=%.2f**（%s）—— %s，延迟 %s s，误报 %.1f/min\n'
                 % (best['thr'], best['release'], best_note, pct(best),
                    fmt_num(best['lat_median']), best['fp_per_min']))

    L.append('\n## 逐文件\n')
    L.append('| 文件 | 规则 L/R | 规则误报 | ML L/R | ML 误报 | ML 延迟 |')
    L.append('|---|---|---|---|---|---|')
    for rr, mm in zip(base_rule['rows'], base_ml['rows']):
        L.append('| %s | %s / %s | %d | %s / %s | %d | %s |'
                 % (rr['file'], rr['left'], rr['right'], rr['fp'],
                    mm['left'], mm['right'], mm['fp'],
                    mm['lat'][0] if mm['lat'] else '-'))

    L.append('\n## 怎么看这份结论\n')
    if best['acc'] - base_rule['acc'] >= 0.03:
        L.append('- 推荐门限比规则高 %.1f 个百分点，且同一批数据、同一条产线链路 → 值得用 ML。'
                 % ((best['acc'] - base_rule['acc']) * 100))
    elif abs(best['acc'] - base_rule['acc']) < 0.03:
        L.append('- 两者准确率差在 ±3 个百分点内。先看延迟和误报：若 ML 更快/更少误报，'
                 '仍可用 ML；否则没有理由换。')
    else:
        L.append('- 规则仍高于 ML（差 %.1f 个百分点）→ 这批数据上不要切 ML。'
                 % ((base_rule['acc'] - best['acc']) * 100))
    L.append('- 若规则也低于 70%%，问题多半不在门限：检查中线（+9°）、`--exclude-az` '
             '是否切到人、以及每次动作是否真的横移 ≥0.3 m。')
    L.append('- ML 判据需要先站定 5–6 s 热身（40 帧），热身期不计命中。')

    os.makedirs(OUTDIR, exist_ok=True)
    tag = a.tag or time.strftime('%Y%m%d-%H%M%S')
    jp = os.path.join(OUTDIR, 'lane-compare-%s.json' % tag)
    mp = os.path.join(OUTDIR, 'lane-compare-%s.md' % tag)
    with open(jp, 'w', encoding='utf-8') as f:
        json.dump(dict(
            generated=time.strftime('%Y-%m-%d %H:%M:%S'),
            dirs=[os.path.relpath(x, ROOT).replace(os.sep, '/') for x in dirs],
            files=[os.path.relpath(p, ROOT).replace(os.sep, '/') for p in paths],
            model=os.path.relpath(a.model, ROOT).replace(os.sep, '/'),
            band=list(bob), rule=base_rule, ml_baseline=base_ml,
            ml_sweep=sweep, recommended=(dict(thr=best['thr'], release=best['release'])
                                         if sweep else None),
        ), f, ensure_ascii=False, indent=1)
    with open(mp, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L))

    print('\n' + '=' * 74)
    print('%s thr=%.2f release=%.2f  ->  %s  延迟 %s s  误报 %.1f/min'
          % ('推荐' if sweep else '当前', best['thr'], best['release'], pct(best),
             fmt_num(best['lat_median']), best['fp_per_min']))
    if sweep:
        print('   最高命中 thr=%.2f/%.2f -> %s (%.1f/min)'
              % (best_acc['thr'], best_acc['release'], pct(best_acc),
                 best_acc['fp_per_min']))
        print('   最低误报 thr=%.2f/%.2f -> %s (%.1f/min)'
              % (best_fp['thr'], best_fp['release'], pct(best_fp),
                 best_fp['fp_per_min']))
    print('报告：%s' % os.path.relpath(mp, ROOT))
    print('      %s' % os.path.relpath(jp, ROOT))
    print('=' * 74)
    print('\n应用推荐门限（二选一，都要重启桥接）：')
    print('  A. 临时：tools/dual_radar_manager.py 的 LR_ARGS 加')
    print('       --ml-thr %.2f --ml-release %.2f' % (best['thr'], best['release']))
    print('  B. 固化：改 radar-pointcloud/models/lane_mlp.json 的 thr/release')
    return 0


if __name__ == '__main__':
    sys.exit(main())
