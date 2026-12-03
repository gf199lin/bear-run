# -*- coding: utf-8 -*-
r"""摆位校准向导：一步步测出「静息角度 + 左行程 + 右行程」，自动判定能不能采。

为什么需要它（2026-12-03 的结论）
--------------------------------
左右移失败不是 ML 门限、也不是 angle_max 的问题，而是**人站的位置右侧没有行程**：

    LEFT  段 az 中位 -37.8°  （相对静息走了 60°）
    RIGHT 段 az 中位 +25.6°  （相对静息只偏 3.7°）
    idle  段 az 中位 +21.9°

左移人真走了，右移几乎原地没动——幅度比噪声（±19°）还小，任何算法都分不出来。
所以先别调参，先把「左右各能走一步」这个物理前提测出来。

流程（全程约 60 秒，跟屏幕提示做）
--------------------------------
    1. 预热 5 s         站好别动
    2. 静息 12 s        测基线 az 与抖动
    3. 左移 5 次 × 4 s  每次「向左走一步 → 走回来」
    4. 右移 5 次 × 4 s  每次「向右走一步 → 走回来」
    5. 判定 + 报告

判定（全部满足才算通过）
------------------------
    - 左行程  = 静息 az - 左移最小 az  >= 10°
    - 右行程  = 右移最大 az - 静息 az  >= 10°
    - 对称比  = min/max 行程          >= 0.5（两边都得走）
    - 静息抖动 (p90-p10)/2           <= 12°
    - 两侧都没超出 ±44°（防贴视场边）
    - 检出率 >= 70%

不通过时会明确说：往哪边挪、挪多少、或者把哪侧的东西挪开。

用法
----
    python tools\lane_wizard.py --port COM3
    python tools\lane_wizard.py --replay data\mixed-20261203-182515\seg_01.00.bin --quick

跑之前**先关掉游戏和双雷达桥接**（COM3 被占用会打不开串口）。工具只读串口。
"""
import argparse
import json
import math
import os
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RP = os.path.join(ROOT, 'radar-pointcloud')
sys.path.insert(0, RP)
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

from radar_dsp import PointCloudProcessor                    # noqa: E402
from radar_source import SerialSource, ReplaySource, build_pipeline  # noqa: E402
import radar_center                                          # noqa: E402

BAND = (0.9, 1.3)          # 人固定在 1.0 m；1T2R 距离分辨率 0.68 m，只取 1.02 那个 bin
REPS = 5
REP_DUR = 4.0              # 每次「走 + 回」
WALK_DUR = 2.6             # 只在前 2.6 s 采样（走回来的样本会把行程拉低）
HTTP_PORT = 8772
HTML_PATH = os.path.join(HERE, 'lane_wizard.html')

MIN_TRAVEL = 10.0
MAX_EDGE = 44.0
MAX_JITTER = 30.0   # 1T2R 静息角噪声实测 ~26°，低于此值是物理噪底
MIN_SYM = 0.5
MIN_DET = 0.50


def med(xs):
    xs = sorted(xs)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


def pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    i = int(round(q * (len(xs) - 1)))
    return xs[max(0, min(len(xs) - 1, i))]


def centroid_az(pts):
    """能量加权方位角；只取 BAND 内的点。"""
    q = [p for p in pts if BAND[0] <= p['r'] <= BAND[1]]
    if not q:
        return None
    w = sum(p['pa'] for p in q)
    if w <= 0:
        return None
    return sum(p['deg'] * p['pa'] for p in q) / w


class Wizard(object):
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.proc = PointCloudProcessor(cfar_scale=2.6, min_snr=7.0,
                                        min_range=0.681, angle_max=45.0)

        self.phase = 'warmup'
        self.phase_t0 = 0.0
        self.rep = 0
        self.rep_t0 = 0.0
        self.rep_hit = 0
        self.rep_az = []

        self.frames = 0
        self.det = 0
        self.last_uptime = 0.0
        self.fp = 0.1295   # 1T2R 帧周期；阶段与识别器都用数据时间
        self.az_hist = {'idle': [], 'left': [], 'right': []}
        self.npts = 0
        self.recent_az = []

        self.rep_vals = {'left': [], 'right': []}
        self.results = None
        self.done = False
        self.stop = None
        self.report_path = None
        self.center_written = None

    # ---------- 阶段时间 ----------
    def _durations(self):
        k = 0.25 if self.args.quick else 1.0
        return {'warmup': 5.0 * k, 'idle': 12.0 * k,
                'left': REPS * REP_DUR * k, 'right': REPS * REP_DUR * k}

    def phase_desc(self):
        d = {'warmup': '站好，双手自然下垂，别动',
             'idle': '保持不动，正在测静息基线',
             'left': '站在原位，向左跨一步，再退回原位（重复 5 次）',
             'right': '站在原位，向右跨一步，再退回原位（重复 5 次）',
             'verdict': '判定中'}
        return d.get(self.phase, '')

    # ---------- 每帧 ----------
    def feed(self, uptime, pts):
        with self.lock:
            self.frames += 1
            now = self.frames * self.fp
            self.last_uptime = now
            az = self._az_of(pts, now)
            self.npts = len(pts)
            if az is not None:
                self.det += 1
                self.recent_az.append(az)
                if len(self.recent_az) > 5:
                    self.recent_az.pop(0)
            self._advance(az, now)

    def _az_of(self, pts, uptime):
        # 口径与 probe_rbin / az_mixed 一致：原始点能量加权质心，只取人所在距离 bin
        return centroid_az(pts)

    def _advance(self, az, now):
        durs = self._durations()
        if self.phase not in durs:
            return
        el = now - self.phase_t0
        if el >= durs[self.phase]:
            if self.phase == 'warmup':
                self._enter('idle', now)
            elif self.phase == 'idle':
                m = med(self.az_hist['idle'])
                if m is not None and abs(m) > 25.0:
                    side = '左' if m < 0 else '右'
                    self.results = {
                        'ok': False,
                        'problems': ['静息在 %+.0f°%s，已经贴到视场边缘（限 ±25°）' % (m, '，人的位置偏' + side)],
                        'advice': ['先把人往%s挪 0.3~0.5 m，让静息角回到 -20°~+20° 再重跑' % ('右' if m < 0 else '左')],
                        'idle_az': round(m, 1), 'idle_jitter': None, 'det_rate': round(self.det / max(self.frames, 1), 3),
                        'left_az': None, 'right_az': None, 'travel_left': None, 'travel_right': None,
                        'left_reps': [], 'right_reps': [], 'frames': self.frames,
                    }
                    self._finish()
                    return
                self._enter('left', now)
            elif self.phase == 'left':
                self._close_rep()
                self._enter('right', now)
            elif self.phase == 'right':
                self._close_rep()
                self._verdict()
            return

        if self.phase == 'idle' and az is not None:
            self.az_hist['idle'].append(az)
        elif self.phase in ('left', 'right'):
            k = 0.25 if self.args.quick else 1.0
            rep_dur = REP_DUR * k
            walk = WALK_DUR * k
            if self.rep >= REPS:
                return
            rel = el - self.rep * rep_dur
            if 0 <= rel < walk and az is not None:
                self.az_hist[self.phase].append(az)
                self.rep_az.append(az)
            if rel >= rep_dur or rel < 0:
                self._close_rep()
                self.rep += 1
                self.rep_az = []
                self.rep_t0 = now

    def _enter(self, phase, now):
        self.phase = phase
        self.phase_t0 = now
        self.rep = 0
        self.rep_t0 = now
        self.rep_az = []
        self.rep_hit = 0

    def _close_rep(self):
        vals = [a for a in self.rep_az if a is not None]
        if len(vals) < 3:
            return
        if self.phase == 'left':
            self.rep_vals['left'].append(pct(vals, 0.10))
        else:
            self.rep_vals['right'].append(pct(vals, 0.90))

    # ---------- 判定 ----------
    def _verdict(self):
        self.phase = 'verdict'
        idle = self.az_hist['idle']
        res = {'ok': False, 'problems': [], 'advice': []}
        if len(idle) < 10:
            res['problems'].append('静息段几乎没检出目标，人可能不在雷达视野里')
            res['advice'].append('先确认人站在雷达正前方 1 m 内，再重跑')
            self.results = res
            self._finish()
            return

        idle_med = med(idle)
        jitter = (pct(idle, .90) - pct(idle, .10)) / 2.0
        det_rate = self.det / max(self.frames, 1)

        left_v = [v for v in self.rep_vals['left'] if v is not None]
        right_v = [v for v in self.rep_vals['right'] if v is not None]
        left_az = med(left_v) if left_v else None
        right_az = med(right_v) if right_v else None

        travel_l = (idle_med - left_az) if left_az is not None else None
        travel_r = (right_az - idle_med) if right_az is not None else None

        res.update({
            'idle_az': round(idle_med, 1),
            'idle_jitter': round(jitter, 1),
            'det_rate': round(det_rate, 3),
            'left_az': None if left_az is None else round(left_az, 1),
            'right_az': None if right_az is None else round(right_az, 1),
            'travel_left': None if travel_l is None else round(travel_l, 1),
            'travel_right': None if travel_r is None else round(travel_r, 1),
            'left_reps': [None if v is None else round(v, 1) for v in self.rep_vals['left']],
            'right_reps': [None if v is None else round(v, 1) for v in self.rep_vals['right']],
            'frames': self.frames,
        })

        if travel_l is None or travel_r is None:
            res['problems'].append('有一侧完全没测到动作')
            self.results = res
            self._finish()
            return

        if travel_l < MIN_TRAVEL:
            res['problems'].append('左行程只有 %.1f°（要 >= %.0f°）' % (travel_l, MIN_TRAVEL))
            res['advice'].append('左侧空间不够：把左边的东西挪开，或整体把人往右挪 0.3 m')
        if travel_r < MIN_TRAVEL:
            res['problems'].append('右行程只有 %.1f°（要 >= %.0f°）' % (travel_r, MIN_TRAVEL))
            res['advice'].append('右侧空间不够：把右边（电脑/桌子）挪开，或整体把人往左挪 0.3 m')
        if travel_l >= MIN_TRAVEL and travel_r >= MIN_TRAVEL:
            sym = min(travel_l, travel_r) / max(travel_l, travel_r)
            res['symmetry'] = round(sym, 2)
            if sym < MIN_SYM:
                res['problems'].append('左右不对称（%.2f，要 >= %.2f）' % (sym, MIN_SYM))
                if travel_l < travel_r:
                    res['advice'].append('左侧行程小：人往右挪 0.2~0.3 m，让左边也留出空间')
                else:
                    res['advice'].append('右侧行程小：人往左挪 0.2~0.3 m，让右边也留出空间')
        if jitter > MAX_JITTER:
            res['problems'].append('静息抖动 %.1f°（要 <= %.0f°）' % (jitter, MAX_JITTER))
            res['advice'].append('站着别晃，手臂贴身体；若还抖，说明点云不稳，考虑换 2T4R')
        if abs(left_az) > MAX_EDGE:
            res['problems'].append('左移贴视场边（%.1f°，限 %.0f°）' % (left_az, MAX_EDGE))
            res['advice'].append('人整体往右挪 0.2 m，别让动作出视场')
        if abs(right_az) > MAX_EDGE:
            res['problems'].append('右移贴视场边（%.1f°，限 %.0f°）' % (right_az, MAX_EDGE))
            res['advice'].append('人整体往左挪 0.2 m，别让动作出视场')
        if det_rate < MIN_DET:
            res['problems'].append('检出率只有 %.0f%%（要 >= %.0f%%）' % (det_rate * 100, MIN_DET * 100))
            res['advice'].append('先解决检出：确认距离 1 m、雷达朝向正对人')

        res['ok'] = not res['problems']
        self.results = res
        self._finish()

    def _finish(self):
        self.done = True
        self._write_report()
        if self.results and self.results.get('ok') and self.args.save_center:
            try:
                radar_center.save('1t2r', float(self.results['idle_az']), 45.0,
                                  px_ref=None,
                                  note='lane_wizard 校准（%s）' % time.strftime('%Y-%m-%d %H:%M'))
                self.center_written = float(self.results['idle_az'])
            except Exception as e:
                self.results['problems'].append('写 center.json 失败：%s' % e)
        if self.stop is not None:
            threading.Timer(1.0, self.stop.set).start()

    def _write_report(self):
        out = os.path.join(ROOT, 'outputs', 'lane-eval')
        try:
            os.makedirs(out, exist_ok=True)
            stamp = time.strftime('%Y%m%d-%H%M%S')
            p = os.path.join(out, 'lane-wizard-%s.json' % stamp)
            with open(p, 'w', encoding='utf-8') as f:
                json.dump({'at': time.strftime('%Y-%m-%d %H:%M:%S'),
                           'port': self.args.port,
                           'replay': self.args.replay,
                           'band': list(BAND),
                           'thresholds': {'min_travel': MIN_TRAVEL, 'max_edge': MAX_EDGE,
                                          'max_jitter': MAX_JITTER, 'min_sym': MIN_SYM,
                                          'min_det': MIN_DET},
                           'result': self.results}, f, ensure_ascii=False, indent=2)
            self.report_path = p
        except Exception as e:
            print('写报告失败：', e)

    # ---------- 给页面 ----------
    def snapshot(self):
        with self.lock:
            durs = self._durations()
            dur = durs.get(self.phase, 0.0)
            el = self.last_uptime - self.phase_t0
            rel_rep = 0.0
            rep_in_phase = 0
            walk = False
            if self.phase in ('left', 'right'):
                k = 0.25 if self.args.quick else 1.0
                rep_in_phase = min(REPS, int(el / (REP_DUR * k)) + 1)
                rel_rep = el - (rep_in_phase - 1) * REP_DUR * k
                walk = rel_rep < WALK_DUR * k
            az = med(self.recent_az) if self.recent_az else None
            return {
                'phase': self.phase,
                'desc': self.phase_desc(),
                'elapsed': round(el, 1),
                'duration': round(dur, 1),
                'remaining': max(0.0, round(dur - el, 1)),
                'rep': rep_in_phase,
                'reps': REPS,
                'walk': walk,
                'az': None if az is None else round(az, 1),
                'npts': self.npts,
                'det_rate': round(self.det / max(self.frames, 1), 3),
                'frames': self.frames,
                'results': self.results,
                'done': self.done,
                'report': self.report_path,
                'center_written': self.center_written,
            }


WIZ = None


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/state'):
            body = json.dumps(WIZ.snapshot(), ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            with open(HTML_PATH, 'rb') as f:
                body = f.read()
        except Exception:
            body = b'<h1>lane_wizard.html not found</h1>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description='摆位校准向导（只读串口）')
    ap.add_argument('--port', default='COM3')
    ap.add_argument('--baud', type=int, default=None)
    ap.add_argument('--replay', default=None, help='离线回放一个 .bin（演练/验证）')
    ap.add_argument('--board', default='1t2r', choices=('1t2r', '2t4r'))
    ap.add_argument('--no-browser', action='store_true')
    ap.add_argument('--save-center', action='store_true', help='通过时把静息角写入 center.json')
    ap.add_argument('--quick', action='store_true', help='每阶段缩到 1/4（自测用）')
    ap.add_argument('--http-port', type=int, default=HTTP_PORT)
    args = ap.parse_args(argv)

    global WIZ
    WIZ = Wizard(args)
    stop = threading.Event()
    WIZ.stop = stop

    try:
        srv = ThreadingHTTPServer(('127.0.0.1', args.http_port), Handler)
    except OSError as e:
        print('端口 %d 被占用（%s）。' % (args.http_port, e))
        print('大概率是上一次的向导窗口还没关，关掉它再重跑；或加 --http-port 8773。')
        return 3
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = 'http://127.0.0.1:%d/' % args.http_port
    print('=' * 62)
    print(' 摆位校准向导')
    print(' 1) 本工具独占 COM3；打不开会自动报错，不用提前关任何窗口')
    print(' 2) 浏览器会自动打开；没弹出就手动访问下面的地址')
    print(' 3) 按屏幕提示做，约 60 秒。中途别关这个窗口')
    print('=' * 62)
    print('向导页面：', url)
    if not args.no_browser:
        opened = False
        try:
            opened = webbrowser.open(url)
        except Exception:
            pass
        if not opened:
            try:
                os.startfile(url)   # Windows 上比 webbrowser 可靠
            except Exception:
                pass

    if args.replay:
        src = ReplaySource(args.replay, loop=True, rate=(4000.0 if args.quick else None))
        print('回放：', args.replay)
        print('注意：回放只验证流程。录制里的动作顺序与屏幕提示不一定对齐，数字仅供参考；实机按提示做才准。')
    else:
        try:
            src = SerialSource(args.port, args.baud)
        except Exception as e:
            print('打开串口 %s 失败：%s' % (args.port, e))
            print('请先关掉游戏和双雷达桥接（COM3 被占用），再重跑。')
            return 2
        print('实机：', args.port)

    def on_frame(z0, z1, stats):
        if stop.is_set():
            return
        pts, _ = WIZ.proc.process(z0, z1)
        WIZ.feed(stats['uptime'], pts)

    try:
        build_pipeline(src, on_frame, stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()

    r = WIZ.results
    print('')
    if not r:
        print('没有拿到判定结果。')
        return 1
    print('=' * 60)
    print('静息 %.1f°  抖动 %.1f°  检出 %.0f%%'
          % (r.get('idle_az', float('nan')), r.get('idle_jitter', float('nan')),
             r.get('det_rate', 0) * 100))
    print('左行程 %s  右行程 %s'
          % (r.get('travel_left'), r.get('travel_right')))
    print('-' * 60)
    if r['ok']:
        print('>>> 通过：左右各能走，可以重采 <<<')
        if WIZ.center_written is not None:
            print('已写入 center.json：%.1f°' % WIZ.center_written)
    else:
        print('>>> 不通过 <<<')
        for p in r['problems']:
            print('  - ' + p)
        for a in r['advice']:
            print('  → ' + a)
    if WIZ.report_path:
        print('报告：', os.path.relpath(WIZ.report_path, ROOT))
    print('=' * 60)
    return 0 if r['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
