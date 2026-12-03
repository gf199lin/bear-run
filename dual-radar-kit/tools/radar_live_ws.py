# -*- coding: utf-8 -*-
"""真雷达 → 游戏 WebSocket 桥接器（双雷达分工用）。

把矽典微雷达串口的实时点云，翻译成 Bear Run / 联调台约定的 ws JSON 帧：

    {"ts": 毫秒, "x": -1..1, "height": 0..1, "jump": 0|1, "crouch": 0|1,
     "confidence": 0..1, "raw": {...}}

分工（与 START-HERE.md 一致）：
  --role lr   只负责左右：发 x，jump/crouch/height 恒 0
  --role ud   只负责上下：发 jump/crouch/height，x 恒 0
  --role both 全字段（单雷达 / 自测）

判定来源（不新造算法）：
  左右  → radar-pointcloud/radar_actions.py 的 ActionRecognizer（项目已验收的 xbase 判据）
  上下  → 同一识别器的 JUMP/DUCK 事件，**项目里仍是"候选项"**：
          1T2R 无俯仰角，2T4R 链路 2026-10-16 起在验、结论未出。
          本脚本照原样透出，事件带 gated 标记，日志标 [未验证]。

用法：
  # 第一台：1T2R 管左右
  python radar_live_ws.py --port COM3 --role lr --ws-port 8766
  # 第二台：2T4R 管上下
  python radar_live_ws.py --port COM4 --role ud --ws-port 8767
"""
import argparse
import base64
import hashlib
import json
import math
import os
import socket
import struct
import sys
import threading
import time
import numpy as np

# ---- 复用项目已有的雷达链路模块（radar-pointcloud）--------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.abspath(os.path.join(HERE, '..', '..'))
PIPELINE_DIR = os.path.join(PROJECT, 'radar-pointcloud')
if os.path.isdir(PIPELINE_DIR):
    sys.path.insert(0, PIPELINE_DIR)

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

from radar_source import SerialSource, build_pipeline, BOARD_PROFILES  # noqa: E402
from radar_dsp import PointCloudProcessor                              # noqa: E402
from radar_actions import (ActionRecognizer, LANE_LEFT, LANE_RIGHT,    # noqa: E402
                           JUMP, DUCK, TARGET_LOST, TARGET_BACK)

# 跳蹲逐帧状态机（本仓库 tools/jumpduck_sm.py + jumpduck_fusion.py）：
# 按径向速度段长度判跳/蹲；负段凑够后先观望 2 帧（defer_duck），
# 大跳的落地反冲就不会被当成蹲。96 个样本实测 85.4% → 93.8%。
_TOOLS_DIR = os.path.join(PROJECT, 'tools')
if os.path.isdir(_TOOLS_DIR) and _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

# 车道电平：游戏 enterThreshold=0.36 / exitThreshold=0.22，±0.6 留足余量
LANE_X = {'LEFT': -0.6, 'CENTER': 0.0, 'RIGHT': 0.6}


# ------------------------------------------------------------------ ws 服务端
def read_request(conn):
    data = b''
    while b'\r\n\r\n' not in data and len(data) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        data += chunk
    return data


def do_handshake(conn, req):
    key = None
    for line in req.decode('latin-1').split('\r\n'):
        if line.lower().startswith('sec-websocket-key:'):
            key = line.split(':', 1)[1].strip()
    if not key:
        return False
    accept = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode('ascii')
    conn.sendall(('HTTP/1.1 101 Switching Protocols\r\n'
                  'Upgrade: websocket\r\n'
                  'Connection: Upgrade\r\n'
                  'Sec-WebSocket-Accept: %s\r\n\r\n' % accept).encode('latin-1'))
    return True


def ws_frame(text):
    payload = text.encode('utf-8')
    n = len(payload)
    if n < 126:
        return struct.pack('!BB', 0x81, n) + payload
    if n < 65536:
        return struct.pack('!BBH', 0x81, 126, n) + payload
    return struct.pack('!BBQ', 0x81, 127, n) + payload


class Hub(object):
    """把同一路帧广播给所有已连接的浏览器。"""

    def __init__(self):
        self.clients = set()
        self.lock = threading.Lock()
        # 空闲自退用：只有「页面真的连上过」之后才允许按空闲计时退出，
        # 否则刚启动还没点连接就会被误杀。
        self.seen_client = False
        self.last_client_at = None

    def add(self, conn, addr):
        with self.lock:
            self.clients.add(conn)
            self.seen_client = True
            self.last_client_at = time.time()
            n = len(self.clients)
        log('  [+] %s 接入（当前 %d 个客户端）' % (addr[0], n))

    def drop(self, conn, addr):
        with self.lock:
            self.clients.discard(conn)
            self.last_client_at = time.time()
            n = len(self.clients)
        log('  [-] %s 断开（剩 %d 个客户端）' % (addr[0], n))

    def broadcast(self, text):
        if not self.clients:
            return
        data = ws_frame(text)
        dead = []
        with self.lock:
            targets = list(self.clients)
        for c in targets:
            try:
                c.sendall(data)
            except Exception:
                dead.append(c)
        for c in dead:
            try:
                c.close()
            except Exception:
                pass
            with self.lock:
                self.clients.discard(c)

    def count(self):
        with self.lock:
            return len(self.clients)

    def idle_seconds(self):
        """连续没有客户端的秒数。

        还有客户端时返回 0；从来没连过客户端时返回 -1（不参与空闲判定）。
        """
        with self.lock:
            if self.clients:
                return 0.0
            if not self.seen_client or self.last_client_at is None:
                return -1.0
            return time.time() - self.last_client_at


def idle_watch(hub, idle_sec, lonely_sec, started_at, on_quit):
    """页面关掉（或压根没连上）后自动释放端口。

    现场最常见的坑：关掉浏览器标签，桥接进程还挂在 8766/8767 上，
    下次点「启动」就报端口被占用。两条规则：
      - idle_sec：曾经连上过、现在全断开了，连续这么久就退出；
      - lonely_sec：启动后一直没有任何页面连上来（跳转失败、页面没开），这么久也退出，
        否则端口会被一个没人用的进程永远占着。
    """
    if idle_sec <= 0 and lonely_sec <= 0:
        return
    while True:
        time.sleep(1.0)
        if lonely_sec > 0 and not hub.seen_client:
            age = time.time() - started_at
            if age >= lonely_sec:
                log('启动 %.0f 秒仍没有任何页面连接（阈值 %.0f 秒）→ 自动退出并释放端口'
                    % (age, lonely_sec))
                on_quit()
                return
            continue
        if idle_sec > 0:
            idle = hub.idle_seconds()
            if idle >= idle_sec:
                log('客户端已全部断开 %.0f 秒（阈值 %.0f 秒）→ 自动退出并释放端口'
                    % (idle, idle_sec))
                on_quit()
                return


def drain(conn):
    """只推不收；客户端断开即可感知。"""
    try:
        while True:
            if not conn.recv(4096):
                break
    except Exception:
        pass
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


def serve_client(conn, addr, hub):
    added = False
    try:
        conn.settimeout(10)
        req = read_request(conn)
        if not req or not do_handshake(conn, req):
            return
        conn.settimeout(None)
        hub.add(conn, addr)
        added = True
        drain(conn)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
        # 只对真的完成握手的连接记账：端口探测之类的裸 TCP 连接不算客户端，
        # 否则会把空闲计时一直刷新，页面关掉后也退不出去。
        if added:
            hub.drop(conn, addr)


def start_server(host, port, hub):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((host, port))
    except OSError as e:
        srv.close()
        log('!! 端口 %d 绑定失败：%s（换个 --ws-port，或先关掉占用的进程）' % (port, e))
        return None
    srv.listen(8)

    def loop():
        while True:
            try:
                conn, addr = srv.accept()
            except Exception:
                return
            threading.Thread(target=serve_client, args=(conn, addr, hub),
                             daemon=True).start()

    threading.Thread(target=loop, name='ws-accept', daemon=True).start()
    return srv


# ------------------------------------------------------------------ 主逻辑
def log(msg):
    print('[%s] %s' % (time.strftime('%H:%M:%S'), msg), flush=True)


def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def shape_frame(role, pos, height, jump, crouch, fresh, stale_ok, zero_locked):
    """按角色裁剪字段并给出这一帧的置信度。

    只有「水平」这一路要拿角度质量当置信度：它的 x 就是角度，看不到人时
    必须压低置信度让游戏丢掉，否则会乱换道。

    「竖直」这一路的判据是径向速度谱（tools/jumpduck_sm.py），跟角度跟踪
    无关 —— 竖放的板本来就可能看不到人的躯干角，用 fresh 当置信度会把
    跳/蹲帧整帧丢掉（游戏端 conf < minConfidence 直接 return）。所以竖直
    路只要在推流就算可信，事件帧给满。

    返回 (jump, crouch, x, height, confidence)。
    """
    conf = 0.9 if fresh else (0.75 if stale_ok else 0.2)
    if not zero_locked:
        conf = min(conf, 0.5)      # 水平路零点未锁定：低置信，让游戏忽略
        if role == 'ud':
            conf = 0.85            # 竖直路不吃零点，见上

    if role == 'lr':
        return 0.0, 0.0, pos, 0.0, conf
    if role == 'ud':
        return jump, crouch, 0.0, height, (1.0 if (jump or crouch) else 0.85)
    return jump, crouch, pos, height, conf


class ZeroCal(object):
    """滚动零点：最近 `secs` 秒的角度中位数 = "中道"。

    这样定义中道的好处：你站在哪，站够 `min_secs` 秒，那就算中道；
    走开一步的那 1–2 秒只占窗口一小部分，中位数不动 → 偏移立刻被看到。
    比"启动瞬间锁一次"稳，因为你启动时可能在动。
    """

    def __init__(self, secs, min_secs=6.0, max_std=4.5, short_secs=3.0, adapt=False):
        self.secs = secs
        self.min_secs = min_secs
        self.max_std = max_std
        self.short_secs = short_secs
        self.adapt = adapt
        self.buf = []
        self.zero = None

    def push(self, az, now):
        # 默认锁定后不再更新：零点跟着人跑会"吃掉"移动量，行为不可预测。
        if self.zero is not None and not self.adapt:
            return self.zero
        self.buf.append((now, az))
        cut = now - self.secs
        while self.buf and self.buf[0][0] < cut:
            self.buf.pop(0)
        if len(self.buf) < 6:
            return self.zero
        # 判定用"最近 short_secs 秒是否站稳"：快，人一停下来就能判
        short = sorted(v for t, v in self.buf if t >= now - self.short_secs)
        if len(short) < 5:
            return self.zero
        n = len(short)
        mean = sum(short) / n
        std = (sum((v - mean) ** 2 for v in short) / n) ** 0.5
        # 值仍用长窗中位数：站不到长窗一半，零点就不会跟过去，
        # 避免"走一步 → 零点跟过去 → x 回 0 → 角色又弹回中间"。
        if self.zero is None or std <= self.max_std:
            vals = sorted(v for _, v in self.buf)
            self.zero = vals[len(vals) // 2]
        return self.zero


def main():
    ap = argparse.ArgumentParser(description='真雷达 → ws JSON 桥接器（单路）')
    ap.add_argument('--port', default='auto', help='串口，如 COM3；auto=自动识别')
    ap.add_argument('--role', default='lr', choices=['lr', 'ud', 'both'],
                    help='lr=管左右，ud=管上下，both=全字段')
    ap.add_argument('--ws-port', type=int, default=8766, help='推流端口，默认 8766')
    ap.add_argument('--host', default='127.0.0.1', help='监听地址，局域网用 0.0.0.0')
    ap.add_argument('--calib', default=None,
                    help='calib.json；默认用 radar-pointcloud/calib.json（仅 1T2R 有效）')
    ap.add_argument('--band', default=None,
                    help='距离带 r1,r2（米）；不给则用 calib / 板型默认 / auto')
    ap.add_argument('--cfar', type=float, default=2.6)
    ap.add_argument('--clutter-keep', type=float, default=1.0,
                    help='MTI 静态抑制系数：1.0=完全去静止(默认)；0.3=保留70%%静止回波，'
                         '站着不动也能被看到（噪声会变多）')
    ap.add_argument('--exclude-az', default=None,
                    help='丢弃某个方位扇区的点，格式 lo,hi（度）。雷达斜放时另一侧常是'
                         '显示器/主机，完全静止且反射强，取最强点会一直锁到它。'
                         '例：--exclude-az -45,-20')
    ap.add_argument('--min-snr', type=float, default=7.0)
    ap.add_argument('--x-amp', type=float, default=0.6, help='车道电平幅值')
    ap.add_argument('--mode', default='pos', choices=['pos', 'event'],
                    help='pos=瞬时角度出位置电平(低延迟,默认)；event=识别器离散事件(~2s)')
    ap.add_argument('--crit', default=None, choices=['xbase', 'ml', 'delta', 'drift'],
                    help='--mode event 下左右判据（pos 模式不受影响）。'
                         '默认沿用 radar_actions 的 xbase')
    ap.add_argument('--lane-model', default=None,
                    help='crit=ml 的模型 JSON；默认 radar-pointcloud/models/lane_mlp.json')
    ap.add_argument('--no-ml', action='store_true',
                    help='不并行运行 ML 判据。默认并行跑一路 ML，'
                         '这样游戏里能随时切换判据而不用重启桥接')
    ap.add_argument('--scale-deg', type=float, default=20.0,
                    help='位置电平满幅对应的角度(度)：20° 时约 7.2° 触发换道')
    ap.add_argument('--zero-secs', type=float, default=3.0,
                    help='启动后多少秒的角度中位数作为中道零点')
    ap.add_argument('--hold-secs', type=float, default=1.5,
                    help='丢帧后保持最近有效位置的时长（秒）')
    ap.add_argument('--jump-deg', type=float, default=12.0,
                    help='角度跳变超过该值(度)判为换了反射体，需连续3帧确认')
    ap.add_argument('--zero-adapt', action='store_true',
                    help='允许零点在站稳后继续跟随（默认锁定后固定）')
    ap.add_argument('--vertical', action='store_true',
                    help='这块板竖放（测角轴=垂直）：height 用同一角度给出 0..1')
    ap.add_argument('--lr-flip', action='store_true',
                    help='左右镜像：把方位角/车道方向整体取反（游戏里左右反了就加这个）')
    ap.add_argument('--jump-engine', default='legacy', choices=['legacy', 'sm', 'fusion'],
                    help='ud 的跳蹲判据：legacy=ActionRecognizer，sm=径向速度状态机，'
                         'fusion=状态机+观望裁决（默认推荐）')
    ap.add_argument('--defer-duck', type=int, default=2,
                    help='负段凑够 nb_duck 后先观望几帧再判蹲；大跳落地反冲会被救回（0=旧行为）')
    ap.add_argument('--jump-band', default='1,3',
                    help='sm 判据使用的距离 bin 带 lo,hi')
    ap.add_argument('--quiet', action='store_true', help='不打印逐帧日志')
    ap.add_argument('--log', default=None,
                    help='把全部输出追加写进该文件（用 pythonw 后台跑时必填）')
    ap.add_argument('--idle-exit', type=float, default=60.0,
                    help='浏览器全部断开后多少秒自动退出并释放端口（0=不退出，默认 60）')
    ap.add_argument('--lonely-exit', type=float, default=300.0,
                    help='启动后一直没有任何页面连接时，多少秒后自动退出（0=不管，默认 300）')
    ap.add_argument('--pidfile', default=None,
                    help='把自己的 pid 写进该文件、退出时删除；分配台用它回收旧桥接')
    args = ap.parse_args()

    if args.log:
        # pythonw 下 sys.stdout 是 None，先挂文件再打印
        fp = open(args.log, 'a', encoding='utf-8', buffering=1)
        sys.stdout = fp
        sys.stderr = fp

    hub = Hub()
    if start_server(args.host, args.ws_port, hub) is None:
        return 2
    log('ws://%s:%d 已监听（role=%s）' % (args.host, args.ws_port, args.role))
    if args.lr_flip:
        log('左右镜像已开启（--lr-flip）：方位角/车道方向整体取反')

    # 分配台靠这个 pid 文件认出「上一次没关干净的旧桥接」，再回收端口
    pidfile = args.pidfile
    if pidfile:
        try:
            parent = os.path.dirname(pidfile)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(pidfile, 'w', encoding='utf-8') as f:
                f.write(str(os.getpid()))
        except Exception as e:
            log('!! 写 pid 文件失败（不影响推流）：%r' % e)
            pidfile = None

    def cleanup():
        # 顺带删心跳文件，别让分配台读到上一次运行的帧数
        for p in (pidfile, (pidfile + '.hb') if pidfile else None):
            if not p:
                continue
            try:
                os.remove(p)
            except Exception:
                pass

    def quit_now():
        cleanup()
        try:
            sys.stdout.flush()
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=idle_watch,
                     args=(hub, args.idle_exit, args.lonely_exit, time.time(), quit_now),
                     name='idle-exit', daemon=True).start()

    # ---- 数据源：SerialSource 自动按 USB 指纹选板型与波特率 -----------------
    src = SerialSource(args.port, baud=None, retry_delay=1.0)
    _excl = None
    if args.exclude_az:
        try:
            _p = [float(v) for v in args.exclude_az.split(',')]
            if len(_p) == 2 and _p[0] < _p[1]:
                _excl = (_p[0], _p[1])
                log('排除扇区 %.1f° ~ %.1f°' % _excl)
            else:
                log('!! --exclude-az 需要 lo<hi，已忽略：%s' % args.exclude_az)
        except ValueError:
            log('!! --exclude-az 格式应为 lo,hi，已忽略：%s' % args.exclude_az)
    proc = PointCloudProcessor(cfar_scale=args.cfar, min_snr=args.min_snr,
                               remove_clutter=True, clutter_keep=args.clutter_keep,
                               exclude_az=_excl)

    # ---- 动作识别器 --------------------------------------------------------
    band = None
    if args.band:
        lo, hi = [float(v) for v in args.band.split(',')]
        band = (lo, hi)
    calib = args.calib
    if calib is None:
        cand = os.path.join(PIPELINE_DIR, 'calib.json')
        calib = cand if os.path.isfile(cand) else None
    rec_kw = {}
    if band is not None:
        rec_kw['band'] = band
    elif args.calib is None and calib:
        # 默认 calib.json 是 1T2R 实测（band 0.681~1.363 m）；
        # 2T4R 距离分辨率不同（0.15 m），不能套用同一距离带 → 走 auto
        rec_kw['band'] = 'auto'
    rec_main_kw = dict(rec_kw)
    if args.crit:
        rec_main_kw['crit'] = args.crit
        if args.crit == 'ml':
            _m = args.lane_model or os.path.join(PIPELINE_DIR, 'models', 'lane_mlp.json')
            rec_main_kw['lane_model'] = _m
    rec = ActionRecognizer(calib=calib, **rec_main_kw)
    log('识别器：crit=%s band=%s calib=%s'
        % (getattr(rec, 'crit', '?'),
           rec.band if hasattr(rec, 'band') else 'auto',
           os.path.basename(calib) if calib else '无'))

    # ---- ML 判据旁路（2026-12-03）--------------------------------------
    # 与主识别器吃同一批点云、各自维护状态，只额外算一路。
    # 目的：游戏里点「判据」或按 M 就能在阈值/ML 之间切，**不重启桥接**，
    # 现场对比不用管线重连（重连会丢零点，两边的体验就不公平了）。
    rec_ml = None
    if args.role in ('lr', 'both') and not args.no_ml:
        try:
            # 与 radar_actions.py 的 main() 用同一份导出权重（12 KB）。
            _ml_model = args.lane_model or os.path.join(
                PIPELINE_DIR, 'models', 'lane_mlp.json')
            if not os.path.isfile(_ml_model):
                raise FileNotFoundError(_ml_model)
            rec_ml = ActionRecognizer(calib=calib, crit='ml',
                                      lane_model=_ml_model, **rec_kw)
            log('ML 判据：并行启用 thr=%.2f release=%.2f（游戏里按 M 切换）'
                % (rec_ml.ml_thr, rec_ml.ml_release))
        except Exception as _e:
            rec_ml = None
            log('!! ML 判据启用失败，游戏里只剩阈值判据：%r' % (_e,))

    state = {'lane': 'CENTER', 'jump': 0.0, 'crouch': 0.0, 'n': 0, 'sm': None}

    # ---- 可观测性：心跳 + 无数据告警 ---------------------------------------
    # --quiet 只关逐帧日志，但最容易出事的恰恰是"串口打开了、一帧都解析不出来"
    # —— 没有报错、进程也不退出，页面上只看到「已连接、游戏不动」。
    # 这里单独盯：帧数写心跳文件给分配台看，超时无帧直接进日志。
    def heartbeat_loop():
        hb = (pidfile + '.hb') if pidfile else None
        while True:
            if hb:
                try:
                    tmp_hb = hb + '.tmp'
                    with open(tmp_hb, 'w', encoding='utf-8') as f:
                        json.dump({'pid': os.getpid(), 'frames': state['n'],
                                   't': time.time()}, f)
                    os.replace(tmp_hb, hb)
                except Exception:
                    pass
            time.sleep(2.0)

    def nodata_watch():
        last = 0.0
        for mark in (8, 25, 60):
            time.sleep(mark - last)
            last = mark
            if state['n'] > 0:
                return
            log('!! %d 秒内一帧都没收到（串口 %s 已打开）：检查波特率/接线/板型，'
                '或该串口被别的程序占用' % (mark, args.port))

    threading.Thread(target=heartbeat_loop, name='heartbeat', daemon=True).start()
    threading.Thread(target=nodata_watch, name='nodata-watch', daemon=True).start()


    sm = None
    if args.jump_engine == 'sm':
        from jumpduck_sm import JumpDuckSM
        from vguide_1t2r import frame_feats as _jdfeat
        sm = JumpDuckSM(defer_duck=args.defer_duck)
        _sm_band = tuple(int(x) for x in args.jump_band.split(','))
        log('跳蹲判据：径向速度状态机 band=%s defer_duck=%d'
            % (_sm_band, args.defer_duck))
    elif args.jump_engine == 'fusion':
        from jumpduck_fusion import JumpDuckFusion
        from vguide_1t2r import frame_feats as _jdfeat
        sm = JumpDuckFusion(defer_duck=args.defer_duck)
        _sm_band = tuple(int(x) for x in args.jump_band.split(','))
        log('跳蹲判据：速度状态机 + 观望裁决 band=%s defer_duck=%d'
            % (_sm_band, args.defer_duck))
    zcal = ZeroCal(args.zero_secs, adapt=args.zero_adapt)

    def emit(rec_out, ts_ms, board, py_val, n_pts, extra, az_hint=None):
        """把一帧识别结果转成 ws 帧并按 role 裁剪。

        mode=pos ：用**瞬时角度**直接出位置电平，游戏端唯一的迟滞判定层生效，
                   端到端延迟 ≈ 1 帧（130 ms）。
                   （识别器的 xbase 判据自带 1.8 s 中位延迟，只适合离线判动作，
                    不适合当实时输入 —— 见 radar_actions.py L269-L270。）
        mode=event：保留识别器的离散 lane/事件，延迟 ~2 s，用于对照。
        """
        lane = rec_out.get('lane') or 'CENTER'
        feat = rec_out.get('features') or {}
        px = float(feat.get('px') or 0.0)
        py = float(feat.get('py') or 0.0)
        npts = feat.get('n') or 0
        # 无目标帧的 px/py 是无意义的 0，不能拿去当"角度 0"用
        # 角度来源优先级：跟踪器从点云直接选出的目标（az_hint）> 识别器的加权平均。
        # 识别器的 px/py 是"所有点按能量加权平均"，墙面/门框会把人拉偏，
        # 所以有跟踪结果时一律以跟踪值为准。
        is_target = az_hint is not None or (bool(rec_out.get('target')) and npts >= 2 and py > 0.3)
        if az_hint is not None:
            az = az_hint
        else:
            az = math.degrees(math.atan2(px, py)) if is_target else None

        if az is not None:
            if az_hint is not None:
                state['az_ema'] = az          # 跟踪器已平滑，不再叠一层 EMA
            else:
                # 平滑必须按**时间**算，不能按帧算。
                # 原来的 0.55/0.45 时间常数约 1.67 帧：1T2R(130ms)→216ms 还行，
                # 但 2T4R(527ms)→880ms，等于凭空多出大半秒延迟。
                # 这里固定时间常数 80ms：帧越慢平滑越少（慢帧本来就没抖动可压）。
                prev = state.get('az_ema')
                _now = time.time()
                _dt = _now - state.get('az_t', _now - 0.13)
                _alpha = 1.0 - math.exp(-_dt / 0.08) if _dt > 0 else 0.45
                _alpha = max(0.45, min(1.0, _alpha))
                state['az_ema'] = (az if prev is None
                                   else ((1.0 - _alpha) * prev + _alpha * az))
                state['az_t'] = _now
            zero = zcal.push(state['az_ema'], time.time())
            state['last_t'] = time.time()
        else:
            zero = zcal.zero
        az_use = state.get('az_ema') if az is not None else None

        sign = -1.0 if args.lr_flip else 1.0
        if args.mode == 'pos' and zero is not None and az_use is not None:
            pos = clamp((az_use - zero) / args.scale_deg, -1.0, 1.0) * sign
            state['last_pos'] = pos
        elif args.mode == 'pos':
            pos = state.get('last_pos', 0.0)   # 目标丢失：保持最后位置，不发假 0
        else:
            pos = LANE_X.get(lane, 0.0) * sign * (args.x_amp / 0.6)

        # 稀疏传感器：短时丢帧用"最近有效位置"续帧，游戏端才能连续判定；
        # 超过 --hold-secs 才降为低置信（角色就地保持，不乱动）。
        age = time.time() - state.get('last_t', 0.0)
        fresh = is_target
        stale_ok = (not fresh) and age <= args.hold_secs and state.get('last_pos') is not None

        jump = state['jump']
        crouch = state['crouch']
        # 竖放时 px 不再是"横向偏移"而是"高度方向偏移"，所以 height 用同一个 pos；
        # 横放时这块板测不出高度 → 只把原始角度透出来，不伪造 height。
        height = clamp(0.5 + 0.5 * pos, 0.0, 1.0) if args.vertical else 0.0

        jj, cc, px_out, hh_out, conf = shape_frame(
            args.role, pos, height, jump, crouch,
            fresh, stale_ok, (zero is not None) or args.mode != 'pos')
        frame = {
            'ts': ts_ms,
            'x': round(px_out, 4),
            'height': round(hh_out, 4),
            'jump': jj,
            'crouch': cc,
            'confidence': conf,
            'raw': {
                'src': 'radar', 'board': board, 'role': args.role,
                'lane': lane, 'n': npts, 'py': round(py_val, 3),
                'az': (round(az_use, 2) if az_use is not None else None),
                'zero': (round(zero, 2) if zero is not None else None),
                'features': feat,
            },
        }
        frame['raw'].update(extra)
        hub.broadcast(json.dumps(frame, ensure_ascii=False))
        return frame

    trk = {'ok': False, 'r': 1.0, 'deg': 0.0, 'miss': 0}

    def track_az(pts):
        """从点云里挑出"跟得住"的人体目标，返回它平滑后的角度。

        每帧点云按能量降序，直接取最强点会在人体/墙面之间来回跳，
        所以用「能量 / 距离偏离」打分做最近邻关联；
        跳变超过 --jump-deg 时先按住不动，连续 3 帧都指向同处才认新目标。
        """
        cand = [q for q in pts if 0.5 <= q['r'] <= 2.2]
        if not cand:
            trk['miss'] += 1
            return None
        if not trk['ok']:
            q = max(cand, key=lambda q: q['p'])
            trk.update(ok=True, r=q['r'], deg=q['deg'], miss=0)
            return trk['deg']
        q = max(cand, key=lambda q: q['p'] / (
            1.0 + 3.0 * (abs(q['r'] - trk['r']) + 0.02 * abs(q['deg'] - trk['deg']))))
        jumped = abs(q['deg'] - trk['deg']) > args.jump_deg and abs(q['r'] - trk['r']) > 0.3
        if jumped:
            trk['miss'] += 1
            if trk['miss'] < 3:
                return trk['deg']          # 疑似跳到别的反射体：先按住，别乱换道
            trk.update(r=q['r'], deg=q['deg'], miss=0)
            return trk['deg']
        trk.update(r=0.65 * trk['r'] + 0.35 * q['r'],
                   deg=0.65 * trk['deg'] + 0.35 * q['deg'], miss=0)
        return trk['deg']

    def on_frame(z0, z1, stats):
        pts, _noise = proc.process(z0, z1)
        now = time.time()
        out = rec.push(pts, t=now)
        # ML 旁路：同一帧、同一时间戳。失败只降级，不影响主判据。
        out_ml = None
        if rec_ml is not None:
            try:
                out_ml = rec_ml.push(pts, t=now)
            except Exception as _e:
                if state['n'] % 200 == 0:
                    log('ml 异常: %r' % (_e,))
        az_hint = track_az(pts)
        state['n'] += 1

        # 事件 → 一次性脉冲（游戏只看上升沿）
        state['jump'] = 0.0
        state['crouch'] = 0.0
        fired = []

        if sm is not None and args.role in ('ud', 'both'):
            try:
                _zz = np.stack([z0, z1]).astype('complex64')
                _f = _jdfeat(_zz, _sm_band)
                _ev, _d, _ms = sm.push(_f)
                if _f:
                    # 现场排错用：静息时 nz 应 < 0.30，动作时 v_r 会翻符号
                    state['sm'] = {'v_r': round(_f['v_r'], 3),
                                   'nz': round(_f['nz_share'], 3),
                                   'w': round(_f['doppler_width'], 3)}
            except Exception as _e:
                _ev = None
                if state['n'] % 50 == 1:
                    log('sm 异常: %r' % (_e,))
            if _ev == 'jump':
                state['jump'] = 1.0
                fired.append('JUMP[sm]')
            elif _ev == 'duck':
                state['crouch'] = 1.0
                fired.append('DUCK[sm]')
        for e in out.get('events') or []:
            name = e.get('name')
            if name in (JUMP, DUCK):
                # 走状态机时不再叠加 ActionRecognizer 的跳蹲：
                # 那套判据在静息时误报率很高（见 docs/），两套一起用会互相打架。
                if sm is not None:
                    continue
                state['jump' if name == JUMP else 'crouch'] = 1.0
                fired.append('%s%s' % (name, '[未验证]' if e.get('gated') else ''))
            elif name in (LANE_LEFT, LANE_RIGHT):
                fired.append(name)
            elif name in (TARGET_LOST, TARGET_BACK):
                fired.append(name)

        if args.lr_flip and fired:
            _swap = {LANE_LEFT: LANE_RIGHT, LANE_RIGHT: LANE_LEFT}
            fired = [_swap.get(x, x) for x in fired]
        feat = out.get('features') or {}
        board = src.board or '?'
        extra = {'events': fired}
        if state.get('sm') is not None:
            extra['sm'] = state['sm']
        # ML 判据结果：游戏端 laneMode='ml' 时直接用它，'thr' 时忽略。
        # valid=None 表示长窗还没凑够（热身中），游戏端应保持不动而不是当成 CENTER。
        if out_ml is not None:
            mf = out_ml.get('features') or {}
            mp = mf.get('ml_p') or [None, None]
            extra['ml'] = {
                'lane': out_ml.get('lane') or 'CENTER',
                'valid': mf.get('ml_valid'),
                'p_left': mp[0],
                'p_right': mp[1],
                'samples': len(rec_ml._mlbuf),
                'thr': rec_ml.ml_thr,
                'release': rec_ml.ml_release,
            }
        f = emit(out, int(time.time() * 1000), board, float(feat.get('py') or 0.0),
                 int(feat.get('n') or 0), extra, az_hint=az_hint)

        if not args.quiet:
            fps = stats.get('fps')
            fps = float(fps) if fps is not None else 0.0
            if fired or state['n'] % 10 == 1:
                _m = f['raw'].get('ml')
                _mtxt = ''
                if _m:
                    _flag = 'ok' if _m['valid'] else ('warm' if _m['valid'] is None else 'no')
                    _mtxt = ' ml=%s/%s' % (_m['lane'], _flag)
                log('帧%d fps=%.1f az=%s zero=%s x=%.2f h=%.2f r=%.2f n=%s c=%.2f 客户端=%d%s %s'
                    % (state['n'], fps, f['raw'].get('az'), f['raw'].get('zero'),
                       f['x'], f['height'], float(feat.get('py') or 0.0),
                       feat.get('n'), f['confidence'], hub.count(), _mtxt,
                       ('事件:' + ','.join(fired)) if fired else ''))

    stop = threading.Event()
    try:
        build_pipeline(src, on_frame, stop)
    except KeyboardInterrupt:
        stop.set()
    log('退出。共处理 %d 帧' % state['n'])
    cleanup()
    return 0


if __name__ == '__main__':
    sys.exit(main())
