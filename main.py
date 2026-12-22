"""康复训练督导（rehab_coach）| 板端单文件应用
端侧：YOLO11-Pose（17 关键点）→ 关节角 → 回差状态机计次 → 质量提示；
云端：仅在训练结束后由用户点击生成小结（MiniCPM-V-4.7-35B-A3B）。
产品边界：训练督导与记录工具，不做诊断或治疗决策。
"""
import array
import contextlib
import json
import math
import os
import queue
import signal
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_ID = 'rehab_coach'
ORIGIN = 'https://api.modelbest.cn'
VISION_MODEL = 'MiniCPM-V-4.7-35B-A3B'
FONT = '/maixapp/share/font/SourceHanSansCN-Regular.otf'
POSE_MODEL = os.environ.get('REHAB_POSE_MODEL', '/root/models/yolo11n_pose.mud')
BUSY = Path('/maixapp/modelbest/run/busy')
KEY_PATHS = (Path('/run/rehab_coach/key'), Path('/root/.config/rehab_coach/key'))
SESSION_DIR = Path('/root/rehab_coach/sessions')
PRESCRIPTION_PATH = Path('/root/.config/rehab_coach/prescription.json')
DEBUG_IMAGES = os.environ.get('MAIXPY_DEBUG_IMAGES') == '1'

# ---------- 动作模板（治疗师可用 prescription.json 覆盖同名字段） ----------
MOVEMENT_ORDER = ('sit_stand', 'seated_knee_ext', 'shoulder_flexion')
MOVEMENTS = {
    'sit_stand': {
        'name': '坐-站转移', 'short': '椅子坐站', 'metric': 'knee', 'metric_label': '膝角',
        'guide': '侧对镜头、全身入镜：坐稳后起身站直，再慢慢坐回',
        'start_label': '坐位', 'target_label': '站直',
        'start_max': 115.0, 'target_min': 160.0,
        'hold_ms': 220, 'target_hold_ms': 0, 'min_cycle_ms': 1500, 'loss_ms': 700,
        'trunk_lean_max': 55.0, 'target_reps': 10, 'side': 'auto',
        'start_hint': '坐稳（膝角≤115°）', 'target_hint': '起身站直（膝角≥160°）',
    },
    'seated_knee_ext': {
        'name': '坐位伸膝', 'short': '坐姿踢腿', 'metric': 'knee', 'metric_label': '膝角',
        'guide': '侧对镜头坐着：小腿抬起伸直并保持，再慢慢放下',
        'start_label': '屈膝', 'target_label': '伸直',
        'start_max': 110.0, 'target_min': 160.0,
        'hold_ms': 220, 'target_hold_ms': 1000, 'min_cycle_ms': 1800, 'loss_ms': 700,
        'trunk_lean_max': 30.0, 'target_reps': 10, 'side': 'auto',
        'start_hint': '屈膝坐好（膝角≤110°）', 'target_hint': '伸直保持 1 秒（膝角≥160°）',
    },
    'shoulder_flexion': {
        'name': '肩前屈上举', 'short': '前伸直臂上举', 'metric': 'shoulder', 'metric_label': '肩角',
        'guide': '侧对镜头：手臂伸直向前上方抬起，再慢慢放下',
        'start_label': '下垂', 'target_label': '上举',
        'start_max': 25.0, 'target_min': 140.0,
        'hold_ms': 220, 'target_hold_ms': 500, 'min_cycle_ms': 1500, 'loss_ms': 700,
        'trunk_lean_max': 20.0, 'elbow_min': 150.0, 'target_reps': 10, 'side': 'auto',
        'start_hint': '手臂下垂（肩角≤25°）', 'target_hint': '直臂上举（肩角≥140°）',
    },
}
ALLOWED_OVERRIDES = {'target_reps', 'start_max', 'target_min', 'hold_ms', 'target_hold_ms',
                     'min_cycle_ms', 'loss_ms', 'trunk_lean_max', 'elbow_min', 'side'}
FLAG_TEXT = {
    'hold_short': '保持时间不足',
    'too_fast': '动作偏快',
    'lean': '躯干晃动或后仰',
    'elbow_bent': '手臂未伸直',
}
STOP_TEXT = {'normal': '正常结束', 'pain': '不适停止', 'exit': '中途退出', 'estop': '急停'}
CLOUD_PROMPT = (
    '请根据下面的训练数据写一份简短中文训练小结，给治疗师查看。严格要求：\n'
    '1) 只依据数据，不编造；2) 不做诊断，不提出加量或修改处方；3) 不使用 Markdown 标题；\n'
    '4) 分 4 行输出：完成情况：… / 动作质量：… / 需关注：… / 建议咨询治疗师：…；\n'
    '5) 最后单独一行：本小结仅为训练记录整理，不构成医疗建议。'
)

# COCO-17 关键点下标
SIDE_IDX = {
    'left': {'sho': 5, 'elb': 7, 'wri': 9, 'hip': 11, 'knee': 13, 'ank': 15},
    'right': {'sho': 6, 'elb': 8, 'wri': 10, 'hip': 12, 'knee': 14, 'ank': 16},
}


class Notice(Exception):
    """只包含适合在屏幕显示的短句。"""


# ---------- 凭证 / HTTP ----------
def read_key(paths=KEY_PATHS):
    for path in paths:
        path = Path(path)
        try:
            st = path.lstat()
        except OSError:
            continue
        if path.is_symlink() or (st.st_mode & 0o077):
            raise Notice('密钥文件权限有误，请重新配置')
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value and value.isascii() and all(33 <= ord(c) <= 126 for c in value):
            return value
        raise Notice('个人 Key 格式有误，请重新配置')
    raise Notice('未配置个人 Key，请在电脑终端运行 install.py set-key')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_json(endpoint, payload, timeout=45):
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = {'Authorization': 'Bearer ' + read_key(), 'Content-Type': 'application/json'}
    req = urllib.request.Request(ORIGIN + endpoint, data=body, headers=headers, method='POST')
    ctx = ssl.create_default_context()
    client = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=ctx))
    return client.open(req, timeout=timeout)


def friendly(error):
    if isinstance(error, Notice):
        return str(error)
    if isinstance(error, urllib.error.HTTPError):
        if error.code in (401, 403):
            return '请检查个人 Key 和模型权限'
        if error.code == 429:
            return '请检查额度，稍后再试'
        if error.code in (301, 302, 303, 307, 308):
            return '请求被重定向，请换免认证网络'
        return '服务返回 HTTP ' + str(error.code)
    if isinstance(error, (urllib.error.URLError, TimeoutError, ssl.SSLError, ConnectionError)):
        return '网络异常，请检查热点与设备时间'
    return '响应异常，请核对模型与网络'


# ---------- 动作配置 ----------
def load_overrides(path=PRESCRIPTION_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for mid, over in data.items():
        if mid in MOVEMENTS and isinstance(over, dict):
            result[mid] = {k: v for k, v in over.items() if k in ALLOWED_OVERRIDES}
    return result


def movement_spec(mid, overrides=None):
    spec = dict(MOVEMENTS[mid])
    spec.update((overrides or {}).get(mid, {}))
    return spec


# ---------- 角度计算 ----------
def angle_at(points, a, b, c):
    """返回 ∠ABC（度，0..180）；任一点无效（-1）时返回 None。"""
    if points is None or len(points) < 34:
        return None
    ax, ay = points[2 * a], points[2 * a + 1]
    bx, by = points[2 * b], points[2 * b + 1]
    cx, cy = points[2 * c], points[2 * c + 1]
    if min(ax, ay, bx, by, cx, cy) < 0:
        return None
    v1x, v1y = ax - bx, ay - by
    v2x, v2y = cx - bx, cy - by
    n1 = math.hypot(v1x, v1y)
    n2 = math.hypot(v2x, v2y)
    if n1 < 1e-6 or n2 < 1e-6:
        return None
    cosv = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (n1 * n2)))
    return math.degrees(math.acos(cosv))


def trunk_lean_deg(points, side):
    """肩-髋连线相对竖直方向的夹角（度），用于提示明显前倾/后仰。"""
    if points is None or len(points) < 34:
        return None
    idx = SIDE_IDX[side]
    sx, sy = points[2 * idx['sho']], points[2 * idx['sho'] + 1]
    hx, hy = points[2 * idx['hip']], points[2 * idx['hip'] + 1]
    if min(sx, sy, hx, hy) < 0:
        return None
    dx, dy = sx - hx, sy - hy
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return None
    # 图像 y 向下：站立时肩在髋上方 => dy<0
    return abs(math.degrees(math.atan2(dx, -dy)))


def measure(points, spec):
    """从 17 关键点计算主角度与辅助量；无有效侧时 angle=None。"""
    pref = spec.get('side', 'auto')
    order = (pref,) if pref in ('left', 'right') else ('left', 'right')
    for side in order:
        idx = SIDE_IDX[side]
        if spec.get('metric') == 'shoulder':
            ang = angle_at(points, idx['hip'], idx['sho'], idx['elb'])
            elbow = angle_at(points, idx['sho'], idx['elb'], idx['wri'])
        else:
            ang = angle_at(points, idx['hip'], idx['knee'], idx['ank'])
            elbow = None
        if ang is not None:
            return {'angle': ang, 'side': side,
                    'aux': {'trunk_lean': trunk_lean_deg(points, side), 'elbow': elbow}}
    return {'angle': None, 'side': None, 'aux': {}}


# ---------- 计次状态机 ----------
class RepEngine:
    """单动作计次状态机：回差阈值 + 保持时间 + 失人/多人重新武装。纯 Python，可离线回放测试。"""

    def __init__(self, spec):
        self.spec = spec
        self.count = 0
        self.reps = []
        self.manual_delta = 0
        self.corrections = []
        self.seq = 0
        self.paused = False
        self.pause_reason = ''
        self.presence = 'ok'
        self.invalid_since = None
        self._clear_phase()

    def _clear_phase(self):
        self.state = 'idle'
        self.confirmed = None
        self.raw_zone = None
        self.raw_since = 0
        self.armed_since = None
        self.target_since = None
        self.target_exit = None
        self.peak = None
        self.target_trunk_max = None
        self.target_elbow_bent = False

    def total(self):
        return max(0, self.count + self.manual_delta)

    def set_paused(self, reason):
        self.paused = True
        self.pause_reason = reason
        self.invalid_since = None
        self._clear_phase()

    def resume(self):
        self.paused = False
        self.pause_reason = ''
        self.invalid_since = None
        self._clear_phase()

    def manual(self, delta):
        self.manual_delta += int(delta)
        self.corrections.append({'ts': int(time.time() * 1000), 'delta': int(delta), 'kind': 'manual'})
        return self.total()

    def reject_last(self):
        if not self.reps:
            return False
        rep = self.reps.pop()
        self.count = max(0, self.count - 1)
        self.corrections.append({'ts': int(time.time() * 1000), 'delta': -1,
                                 'kind': 'reject_last', 'rep_index': rep['index']})
        return True

    def _track_aux(self, m):
        aux = (m or {}).get('aux') or {}
        tl = aux.get('trunk_lean')
        if tl is not None:
            self.target_trunk_max = tl if self.target_trunk_max is None else max(self.target_trunk_max, tl)
        elbow = aux.get('elbow')
        elbow_min = self.spec.get('elbow_min')
        if elbow is not None and elbow_min and elbow < elbow_min:
            self.target_elbow_bent = True

    def _complete(self, ts_ms):
        dwell = (self.target_exit if self.target_exit is not None else ts_ms) - self.target_since
        cycle = (ts_ms - self.armed_since) if self.armed_since is not None else 0
        flags = []
        if self.spec.get('target_hold_ms', 0) and dwell < self.spec['target_hold_ms']:
            flags.append('hold_short')
        if self.spec.get('min_cycle_ms', 0) and cycle < self.spec['min_cycle_ms']:
            flags.append('too_fast')
        lean_max = self.spec.get('trunk_lean_max')
        if self.target_trunk_max is not None and lean_max is not None and self.target_trunk_max > lean_max:
            flags.append('lean')
        if self.target_elbow_bent:
            flags.append('elbow_bent')
        self.seq += 1
        rep = {'index': self.seq, 'peak': round(self.peak or 0.0, 1), 'dwell_ms': int(dwell),
               'cycle_ms': int(cycle), 'flags': flags}
        self.reps.append(rep)
        self.count += 1
        return rep

    def feed(self, ts_ms, m, person_count):
        """喂入一帧测量结果；返回事件列表 [('rep', rep) | ('disarm', reason) | ('phase', 'target')]。"""
        events = []
        if self.paused:
            return events
        angle = (m or {}).get('angle')
        if person_count > 1:
            self.presence = 'multi'
        elif person_count < 1 or angle is None:
            self.presence = 'lost'
        else:
            self.presence = 'ok'
        if self.presence != 'ok':
            if self.invalid_since is None:
                self.invalid_since = ts_ms
            if self.state != 'idle' and ts_ms - self.invalid_since >= self.spec.get('loss_ms', 700):
                self._clear_phase()
                events.append(('disarm', self.presence))
            return events
        self.invalid_since = None

        zone = None
        if angle <= self.spec['start_max']:
            zone = 'start'
        elif angle >= self.spec['target_min']:
            zone = 'target'
        if zone != self.raw_zone:
            self.raw_zone = zone
            self.raw_since = ts_ms
        if self.state == 'target':
            if self.peak is None or angle > self.peak:
                self.peak = angle
            if zone == 'target':
                self.target_exit = None
            elif self.target_exit is None:
                self.target_exit = ts_ms
            self._track_aux(m)

        if zone is None or zone == self.confirmed or ts_ms - self.raw_since < self.spec.get('hold_ms', 0):
            return events
        self.confirmed = zone
        if zone == 'start':
            if self.state == 'target':
                rep = self._complete(ts_ms)
                events.append(('rep', rep))
            self.state = 'start'
            self.armed_since = self.raw_since
            self.target_since = None
            self.target_exit = None
            self.peak = None
            self.target_trunk_max = None
            self.target_elbow_bent = False
        elif zone == 'target' and self.state == 'start':
            self.state = 'target'
            self.target_since = self.raw_since
            self.target_exit = None
            self.peak = angle
            self.target_trunk_max = None
            self.target_elbow_bent = False
            self._track_aux(m)
            events.append(('phase', 'target'))
        return events


# ---------- 会话与小结 ----------
def build_session(sid, mid, spec, target_reps, engine, duration_s, stop_source, created=None):
    flags = {}
    for rep in engine.reps:
        for flag in rep.get('flags', []):
            flags[flag] = flags.get(flag, 0) + 1
    return {
        'id': sid,
        'created': created or time.strftime('%Y-%m-%d %H:%M:%S'),
        'app': APP_ID, 'movement': mid, 'movement_name': spec['name'],
        'target_reps': int(target_reps),
        'auto_reps': engine.count, 'manual_delta': engine.manual_delta,
        'total_reps': engine.total(),
        'reps': engine.reps, 'corrections': engine.corrections,
        'flags_summary': flags, 'duration_s': int(duration_s),
        'stop_source': stop_source,
        'stop_reason_text': STOP_TEXT.get(stop_source, stop_source),
        'cloud_summary': '', 'cloud_model': VISION_MODEL,
    }


def cloud_stats(session):
    reps = session.get('reps') or []
    return {
        'movement_name': session.get('movement_name'),
        'target_reps': session.get('target_reps'),
        'total_reps': session.get('total_reps'),
        'auto_reps': session.get('auto_reps'),
        'manual_delta': session.get('manual_delta'),
        'duration_s': session.get('duration_s'),
        'stop_reason': session.get('stop_reason_text'),
        'flags_summary': session.get('flags_summary') or {},
        'rep_peaks': [round(r.get('peak', 0), 1) for r in reps],
        'rep_counts': len(reps),
    }


def local_summary(session):
    reps = session.get('reps') or []
    lines = []
    lines.append('动作：%s；完成 %s 次（目标 %s 次）' % (
        session.get('movement_name'), session.get('total_reps'), session.get('target_reps')))
    if reps:
        peaks = [r.get('peak', 0) for r in reps]
        lines.append('峰值角度 %.0f°–%.0f°，平均 %.0f°' % (min(peaks), max(peaks), sum(peaks) / len(peaks)))
    flags = session.get('flags_summary') or {}
    if flags:
        parts = ['%s×%s' % (FLAG_TEXT.get(k, k), v) for k, v in flags.items()]
        lines.append('质量提醒：' + '，'.join(parts))
    else:
        lines.append('质量提醒：未发现明显异常')
    if session.get('manual_delta'):
        lines.append('人工修正：%+d 次' % int(session['manual_delta']))
    lines.append('用时 %s 秒；结束方式：%s' % (session.get('duration_s', 0), session.get('stop_reason_text', '')))
    lines.append('仅为训练记录，不构成医疗诊断或治疗建议。')
    return lines


def clean_cloud_text(text):
    lines = [line.strip() for line in str(text).replace('\r', '').split('\n') if line.strip()]
    return '\n'.join(lines)[:600]


def request_cloud_summary(session, model=VISION_MODEL, timeout=50):
    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': '你是康复训练记录助手，只整理训练数据，不做诊断，不编造。'},
            {'role': 'user', 'content': CLOUD_PROMPT + '\n训练数据(JSON)：' + json.dumps(cloud_stats(session), ensure_ascii=False)},
        ],
        'stream': False,
    }
    with post_json('/v1/chat/completions', payload, timeout=timeout) as response:
        data = json.loads(response.read(512 * 1024))
    answer = data['choices'][0]['message']['content']
    if isinstance(answer, list):
        answer = ''.join(part.get('text', '') for part in answer if isinstance(part, dict))
    if not isinstance(answer, str) or not answer.strip():
        raise Notice('云端未返回文字，请重试')
    return clean_cloud_text(answer)


def session_path(session, base=SESSION_DIR):
    sid = ''.join(ch for ch in str(session.get('id', 'session')) if ch.isalnum() or ch in '_-')
    return Path(base) / (sid + '.json')


def save_session(session, base=SESSION_DIR):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    path = session_path(session, base)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(session, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, path)
    return path


def load_sessions(base=SESSION_DIR, limit=20):
    base = Path(base)
    if not base.is_dir():
        return []
    items = []
    for path in sorted(base.glob('*.json'), reverse=True):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except Exception:
            continue
        if isinstance(data, dict) and 'total_reps' in data:
            items.append(data)
        if len(items) >= limit:
            break
    return items


NO_LINE_START = '，。；：、！？）》」』'


def wrap_cn(text, units=24):
    lines, cur, width = [], '', 0.0
    for ch in str(text):
        if ch == '\n':
            lines.append(cur)
            cur, width = '', 0.0
            continue
        cw = 0.55 if ord(ch) < 128 else 1.0
        if width + cw > units and cur and ch not in NO_LINE_START:
            lines.append(cur)
            cur, width = '', 0.0
        cur += ch
        width += cw
    if cur or not lines:
        lines.append(cur)
    return lines


# ---------- 提示音 ----------
_PCM_CACHE = {}
_TONES = {
    'count': [(1000, 0.06)],
    'go': [(880, 0.08), (0, 0.04), (1175, 0.10)],
    'stop': [(392, 0.16), (0, 0.06), (330, 0.22)],
}


def pcm_tone(kind):
    if kind in _PCM_CACHE:
        return _PCM_CACHE[kind]
    out = bytearray()
    for freq, dur in _TONES.get(kind, _TONES['count']):
        n = int(16000 * dur)
        if freq <= 0:
            out.extend(bytes(n * 2))
            continue
        samples = array.array('h', (
            int(9000 * math.sin(2 * math.pi * freq * i / 16000) * min(1.0, i / 80.0) * min(1.0, (n - i) / 80.0))
            for i in range(n)))
        out.extend(samples.tobytes())
    _PCM_CACHE[kind] = bytes(out)
    return _PCM_CACHE[kind]


class Tones:
    def __init__(self):
        self.proc = None

    def play(self, kind, force=False):
        if self.proc is not None and self.proc.poll() is None:
            if not force:
                return
            with contextlib.suppress(Exception):
                self.proc.kill()
                self.proc.wait()
        try:
            fd = os.memfd_create('rehab_tone')
            with os.fdopen(fd, 'w+b') as buf:
                buf.write(pcm_tone(kind))
                buf.seek(0)
                self.proc = subprocess.Popen(
                    ['aplay', '-q', '-D', 'plughw:0,1', '-t', 'raw', '-f', 'S16_LE', '-r', '16000', '-c', '1'],
                    stdin=buf, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, AttributeError, ValueError):
            self.proc = None

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.kill()
                self.proc.wait()
        self.proc = None


@contextlib.contextmanager
def in_use():
    pid = str(os.getpid())
    claimed = False
    if BUSY.parent.parent.is_dir():
        BUSY.parent.mkdir(exist_ok=True)
        try:
            with BUSY.open('x') as file:
                file.write(pid)
            claimed = True
        except FileExistsError:
            raise Notice('设备忙，请退出其他应用再开')
    try:
        yield
    finally:
        if claimed:
            try:
                if BUSY.read_text().strip() == pid:
                    BUSY.unlink()
            except OSError:
                pass


def save_debug(img, name):
    if not DEBUG_IMAGES:
        return
    try:
        folder = os.environ.get('MAIXPY_SKILL_RUN_DIR', '/tmp/maixpy_skill/manual') + '/artifacts'
        os.makedirs(folder, exist_ok=True)
        path = folder + '/' + name
        img.save(path)
        print('MAIXPY_SKILL_IMAGE', path, flush=True)
    except Exception:
        pass


# ---------- 界面 ----------
INK = (16, 31, 38)
PANEL = (28, 46, 56)
PAPER = (248, 249, 244)
ACCENT = (231, 67, 40)
GREY = (60, 81, 91)
TEAL = (103, 220, 197)
AMBER = (245, 180, 70)
RED_DARK = (120, 40, 30)

EXIT_BOX = (544, 4, 88, 38)
HOME_HISTORY_BOX = (24, 356, 200, 52)
READY_START_BOX = (24, 404, 300, 60)
READY_BACK_BOX = (344, 404, 150, 60)
RUN_PAUSE_BOX = (16, 402, 100, 62)
RUN_PLUS_BOX = (124, 402, 82, 62)
RUN_MINUS_BOX = (214, 402, 82, 62)
RUN_REJECT_BOX = (304, 402, 136, 62)
RUN_STOP_BOX = (448, 402, 176, 62)
PAUSE_RESUME_BOX = (16, 402, 150, 62)
PAUSE_END_BOX = (176, 402, 170, 62)
PAUSE_STOP_BOX = (356, 402, 268, 62)
STOP_END_BOX = (24, 404, 280, 60)
STOP_HOME_BOX = (320, 404, 180, 60)
SUM_CLOUD_BOX = (16, 404, 216, 60)
SUM_AGAIN_BOX = (240, 404, 164, 60)
SUM_HOME_BOX = (412, 404, 208, 60)
HIST_BACK_BOX = (24, 404, 160, 60)
DETAIL_BACK_BOX = (24, 404, 160, 60)


def hit(x, y, box):
    bx, by, bw, bh = box
    return bx <= x < bx + bw and by <= y < by + bh


class RehabApp:
    def __init__(self):
        self.state = 'home'
        self.quit = False
        self.note = ''
        self.mid = None
        self.spec = None
        self.target_reps = 10
        self.engine = None
        self.cam = None
        self.detector = None
        self.frozen = None
        self.live_measure = {'angle': None, 'side': None, 'aux': {}}
        self.live_points = None
        self.live_box = None
        self.person_count = 0
        self.pressed = False
        self.started_ms = 0
        self.session = None
        self.cloud_state = 'idle'
        self.cloud_text = ''
        self.cloud_error = ''
        self.cloud_q = queue.Queue()
        self.thread = None
        self.history = []
        self.detail = None
        self.last_flag_hint = ''
        self.hint_until = 0
        self.session_wall = ''
        self.audio = None
        self.app = self.camera = self.image = self.nn = None
        self.screen = self.touch = None
        self._debug_state = None

    # ----- 纯界面绘制辅助 -----
    def col(self, rgb):
        return self.image.Color.from_rgb(*rgb)

    def rect(self, c, x, y, w, h, rgb):
        c.draw_rect(x, y, w, h, self.col(rgb), thickness=-1)

    def text(self, c, x, y, s, rgb=PAPER, scale=1.0):
        c.draw_string(x, y, s, self.col(rgb), scale=scale)

    def button(self, c, box, label, bg=GREY, fg=PAPER):
        x, y, w, h = box
        self.rect(c, x, y, w, h, bg)
        tw = self.image.string_size(label).width()
        self.text(c, x + max(2, (w - tw) // 2), y + (h - 24) // 2, label, fg)

    def topbar(self, c, title):
        self.rect(c, 0, 0, 640, 44, INK)
        self.text(c, 16, 10, title, PAPER, 1.0)
        self.button(c, EXIT_BOX, '退出', GREY)

    def canvas(self):
        return self.image.Image(640, 480, self.image.Format.FMT_RGB888, bg=self.col(INK))

    def overlay_note(self, c, text, y=176, bg=RED_DARK):
        lines = wrap_cn(text, 24)
        h = 20 + 24 * len(lines)
        self.rect(c, 130, y, 380, h, bg)
        for i, line in enumerate(lines):
            self.text(c, 146, y + 8 + i * 24, line, PAPER, 0.85)

    # ----- 生命周期 -----
    def run(self):
        from maix import app, camera, display, image, touchscreen, nn
        self.app, self.camera, self.image, self.nn = app, camera, image, nn
        screen = touch = None
        try:
            image.load_font('cn', FONT, size=22)
            image.set_default_font('cn')
            self.audio = Tones()
            screen = display.Display()
            touch = touchscreen.TouchScreen()
            if (screen.width(), screen.height()) != (640, 480):
                raise Notice('应用需要 640×480 横屏')
            self.screen, self.touch = screen, touch
            while not app.need_exit() and not self.quit:
                self.advance()
                frame = None
                if self.state in ('ready', 'running'):
                    frame = self.step_camera()
                self.poll_touch(touch, frame)
                if self.state in ('ready', 'running'):
                    canvas = frame.copy() if frame is not None else self.canvas()
                    self.draw_live(canvas)
                else:
                    canvas = self.draw_static()
                if canvas is not None:
                    screen.show(canvas)
                    if self.state != self._debug_state:
                        self._debug_state = self.state
                        save_debug(canvas, 'state_%s.jpg' % self.state)
                if self.state not in ('ready', 'running'):
                    time.sleep(0.02)
        finally:
            if self.audio is not None:
                self.audio.close()
            self.close_camera()
            for obj in (touch, screen):
                if obj is not None:
                    with contextlib.suppress(Exception):
                        obj.close()

    def advance(self):
        try:
            kind, value = self.cloud_q.get_nowait()
        except queue.Empty:
            return
        if kind == 'ok' and self.session is not None:
            self.cloud_text = value
            self.cloud_state = 'done'
            self.session['cloud_summary'] = value
            self.session['cloud_model'] = VISION_MODEL
            with contextlib.suppress(OSError):
                save_session(self.session)
        else:
            self.cloud_state = 'error'
            self.cloud_error = value

    # ----- 摄像头 / 模型 -----
    def ensure_hardware(self):
        try:
            if self.cam is None:
                self.cam = self.camera.Camera(640, 480, self.image.Format.FMT_RGB888)
            if self.detector is None:
                self.detector = self.nn.YOLO11(model=POSE_MODEL, dual_buff=True)
            return True
        except Exception as exc:
            self.note = '相机或姿态模型不可用（%s）' % type(exc).__name__
            self.close_camera()
            return False

    def close_camera(self):
        if self.cam is not None:
            with contextlib.suppress(Exception):
                self.cam.close()
            self.cam = None

    def step_camera(self):
        if not self.ensure_hardware():
            self.state = 'home'
            return None
        try:
            frame = self.cam.read()
        except Exception:
            self.note = '没有收到相机画面，请退出并重试'
            self.state = 'home'
            self.close_camera()
            return None
        objs = []
        scale_x = scale_y = 1.0
        self.live_points = None
        self.live_box = None
        try:
            iw, ih = self.detector.input_width(), self.detector.input_height()
            if (iw, ih) == (640, 480):
                objs = self.detector.detect(frame, conf_th=0.5, iou_th=0.45, keypoint_th=0.5) or []
            else:
                scale_x, scale_y = 640.0 / iw, 480.0 / ih
                small = frame.resize(iw, ih)
                objs = self.detector.detect(small, conf_th=0.5, iou_th=0.45, keypoint_th=0.5) or []
                for obj in objs:
                    pts = []
                    for i, val in enumerate(list(obj.points)):
                        if val < 0:
                            pts.append(-1)
                        else:
                            pts.append(int(val * (scale_x if i % 2 == 0 else scale_y)))
                    obj.points = pts
        except Exception:
            self.note = '姿态推理失败，请重试'
            objs = []
        self.person_count = len(objs)
        points = None
        if objs:
            obj = max(objs, key=lambda o: o.w * o.h)
            points = list(obj.points)
            self.live_points = points
            self.live_box = (int(obj.x * scale_x), int(obj.y * scale_y),
                             int(obj.w * scale_x), int(obj.h * scale_y))
        if self.state == 'running' and self.engine is not None:
            if points is not None and len(points) == 34 and self.person_count == 1:
                m = measure(points, self.spec)
            else:
                m = {'angle': None, 'side': None, 'aux': {}}
            self.live_measure = m
            events = self.engine.feed(int(time.monotonic() * 1000), m, self.person_count)
            for kind, payload in events:
                if kind == 'rep' and self.audio is not None:
                    self.audio.play('count')
                    flags = payload.get('flags') or []
                    if flags:
                        self.last_flag_hint = '、'.join(FLAG_TEXT.get(f, f) for f in flags)
                        self.hint_until = time.monotonic() + 3.0
                elif kind == 'disarm':
                    self.last_flag_hint = '已暂停计数：回到起始姿势后自动继续'
                    self.hint_until = time.monotonic() + 2.5
        elif self.state == 'ready':
            self.live_measure = measure(points, self.spec) if points is not None else {'angle': None, 'side': None, 'aux': {}}
        return frame

    # ----- 触屏 -----
    def poll_touch(self, touch, frame):
        try:
            x, y, down = touch.read()
        except Exception:
            return
        tap = down and not self.pressed
        self.pressed = bool(down)
        if not tap:
            return
        if hit(x, y, EXIT_BOX):
            if self.state in ('running', 'paused') and self.engine is not None:
                self.end_session('exit')
                self.quit = True
            elif self.state == 'stopped' and self.session is None:
                self.end_session('pain')
                self.quit = True
            else:
                self.quit = True
            return
        if self.state == 'home':
            self.tap_home(x, y)
        elif self.state == 'ready':
            if hit(x, y, READY_START_BOX):
                self.start_session()
            elif hit(x, y, READY_BACK_BOX):
                self.go_home()
        elif self.state == 'running':
            self.tap_running(x, y, frame)
        elif self.state == 'paused':
            if hit(x, y, PAUSE_RESUME_BOX):
                self.engine.resume()
                self.state = 'running'
                self.frozen = None
                if self.audio is not None:
                    self.audio.play('go')
            elif hit(x, y, PAUSE_END_BOX):
                self.end_session('normal')
            elif hit(x, y, PAUSE_STOP_BOX):
                self.stop_for_pain(frame)
        elif self.state == 'stopped':
            if hit(x, y, STOP_END_BOX):
                self.end_session('pain')
            elif hit(x, y, STOP_HOME_BOX):
                self.end_session('pain')
                self.go_home()
        elif self.state == 'summary':
            if hit(x, y, SUM_CLOUD_BOX):
                self.start_cloud()
            elif hit(x, y, SUM_AGAIN_BOX):
                self.choose_movement(self.mid)
            elif hit(x, y, SUM_HOME_BOX):
                self.go_home()
        elif self.state == 'history':
            if hit(x, y, HIST_BACK_BOX):
                self.state = 'home'
                return
            for i, item in enumerate(self.history[:7]):
                if hit(x, y, (16, 56 + i * 44, 608, 40)):
                    self.detail = item
                    self.state = 'detail'
                    break
        elif self.state == 'detail':
            if hit(x, y, DETAIL_BACK_BOX):
                self.state = 'history'

    def tap_home(self, x, y):
        for i, mid in enumerate(MOVEMENT_ORDER):
            if hit(x, y, (24, 96 + i * 84, 592, 72)):
                self.choose_movement(mid)
                return
        if hit(x, y, HOME_HISTORY_BOX):
            self.history = load_sessions(SESSION_DIR, 7)
            self.state = 'history'

    def tap_running(self, x, y, frame):
        if hit(x, y, RUN_PAUSE_BOX):
            self.engine.set_paused('手动暂停')
            self.frozen = frame.copy() if frame is not None else self.frozen
            self.state = 'paused'
            if self.audio is not None:
                self.audio.play('stop')
        elif hit(x, y, RUN_PLUS_BOX):
            self.engine.manual(1)
        elif hit(x, y, RUN_MINUS_BOX):
            self.engine.manual(-1)
        elif hit(x, y, RUN_REJECT_BOX):
            if self.engine.reject_last():
                self.last_flag_hint = '已把最近一次标记为不计'
            else:
                self.last_flag_hint = '当前没有可撤销的计数'
            self.hint_until = time.monotonic() + 2.5
        elif hit(x, y, RUN_STOP_BOX):
            self.stop_for_pain(frame)

    def stop_for_pain(self, frame):
        if self.engine is not None:
            self.engine.set_paused('不适停止')
        self.frozen = frame.copy() if frame is not None else self.frozen
        self.state = 'stopped'
        if self.audio is not None:
            self.audio.play('stop', force=True)

    # ----- 状态切换 -----
    def choose_movement(self, mid):
        self.note = ''
        self.mid = mid
        self.spec = movement_spec(mid, load_overrides(PRESCRIPTION_PATH))
        try:
            self.target_reps = max(1, int(self.spec.get('target_reps', 10)))
        except (TypeError, ValueError):
            self.target_reps = 10
        self.engine = None
        self.session = None
        self.cloud_state = 'idle'
        self.cloud_text = ''
        self.cloud_error = ''
        self.last_flag_hint = ''
        self.frozen = None
        self.state = 'ready'

    def start_session(self):
        self.engine = RepEngine(self.spec)
        self.started_ms = time.monotonic()
        self.session_wall = time.strftime('%Y-%m-%d %H:%M:%S')
        self.last_flag_hint = ''
        self.frozen = None
        self.state = 'running'
        if self.audio is not None:
            self.audio.play('go')

    def end_session(self, stop_source):
        if self.engine is None or self.spec is None:
            self.go_home()
            return
        duration = int(max(0, time.monotonic() - self.started_ms))
        sid = time.strftime('%Y%m%d_%H%M%S') + '_' + str(os.getpid() % 1000)
        session = build_session(sid, self.mid, self.spec, self.target_reps, self.engine,
                                duration, stop_source, created=self.session_wall or None)
        self.session = session
        try:
            save_session(session)
        except OSError:
            self.note = '训练记录保存失败，请检查存储'
        self.cloud_state = 'idle'
        self.cloud_text = ''
        self.cloud_error = ''
        self.frozen = None
        self.close_camera()
        self.state = 'summary'

    def go_home(self):
        self.close_camera()
        self.frozen = None
        self.engine = None
        self.spec = None
        self.mid = None
        self.session = None
        self.detail = None
        self.last_flag_hint = ''
        self.state = 'home'

    def start_cloud(self):
        if self.cloud_state == 'asking' or self.session is None:
            return
        try:
            read_key()
        except Notice as exc:
            self.cloud_state = 'error'
            self.cloud_error = str(exc)
            return
        self.cloud_state = 'asking'
        self.cloud_error = ''

        def work():
            try:
                self.cloud_q.put(('ok', request_cloud_summary(self.session)))
            except Exception as exc:
                self.cloud_q.put(('err', friendly(exc)))

        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()

    # ----- 绘制：实时画面（ready / running） -----
    def draw_pose_overlay(self, c):
        if self.live_points:
            with contextlib.suppress(Exception):
                self.detector.draw_pose(c, self.live_points, radius=4, color=self.image.COLOR_RED)
        if self.live_box:
            with contextlib.suppress(Exception):
                bx, by, bw, bh = self.live_box
                c.draw_rect(bx, by, bw, bh, self.col(ACCENT), thickness=2)

    def draw_live(self, c):
        self.draw_pose_overlay(c)
        if self.state == 'ready':
            self.draw_ready(c)
        else:
            self.draw_running(c)

    def draw_ready(self, c):
        self.topbar(c, self.spec['name'] + ' · 准备')
        self.rect(c, 0, 356, 640, 124, INK)
        self.text(c, 16, 364, self.spec['guide'][:30], PAPER, 0.85)
        self.button(c, READY_START_BOX, '开始训练', ACCENT)
        self.button(c, READY_BACK_BOX, '返回', GREY)
        if self.person_count == 0:
            self.overlay_note(c, '未检测到人：请站到画面中，全身入镜', 170)
        elif self.person_count > 1:
            self.overlay_note(c, '检测到多人：请保持单人入镜', 170)

    def draw_running(self, c):
        eng = self.engine
        self.topbar(c, self.spec['name'] + ' · 训练中')
        # 计数器
        self.rect(c, 16, 56, 214, 108, INK)
        self.text(c, 28, 64, '完成', TEAL, 0.8)
        self.text(c, 40, 86, str(eng.total()), PAPER, 2.4)
        self.text(c, 150, 132, '/ %d' % self.target_reps, TEAL, 0.95)
        if eng.manual_delta:
            self.text(c, 170, 66, '%+d' % eng.manual_delta, AMBER, 0.8)
        # 角度与阶段
        self.rect(c, 410, 56, 214, 108, INK)
        angle = self.live_measure.get('angle')
        if angle is None:
            self.text(c, 424, 66, self.spec['metric_label'] + ' --', PAPER, 1.1)
        else:
            self.text(c, 424, 66, '%s %.0f°' % (self.spec['metric_label'], angle), PAPER, 1.1)
        if eng.presence == 'multi':
            phase = '多人入镜'
        elif eng.presence == 'lost':
            phase = '未检测到人'
        elif eng.state == 'start':
            phase = self.spec['start_label']
        elif eng.state == 'target':
            phase = self.spec['target_label']
        else:
            phase = '等待' + self.spec['start_label']
        self.text(c, 424, 104, '状态：' + phase, TEAL, 0.9)
        self.text(c, 424, 132, self.spec['start_hint'][:14], PAPER, 0.72)
        # 提示条
        now = time.monotonic()
        if self.last_flag_hint and now < self.hint_until:
            self.rect(c, 16, 174, 388, 38, (92, 62, 20))
            self.text(c, 24, 182, self.last_flag_hint[:20], PAPER, 0.85)
        if eng.presence != 'ok':
            msg = '检测到多人：已暂停计数，请保持单人入镜' if eng.presence == 'multi' else '未检测到人：请回到画面中'
            self.overlay_note(c, msg, 226)
        elif eng.state == 'idle':
            self.overlay_note(c, '请先回到起始姿势（%s），再开始动作' % self.spec['start_label'], 226, PANEL)
        # 底栏
        self.rect(c, 0, 362, 640, 118, INK)
        self.text(c, 14, 368, '目标：' + self.spec['target_hint'], PAPER, 0.8)
        self.button(c, RUN_PAUSE_BOX, '暂停', GREY)
        self.button(c, RUN_PLUS_BOX, '+1', PANEL)
        self.button(c, RUN_MINUS_BOX, '-1', PANEL)
        self.button(c, RUN_REJECT_BOX, '本次不计', PANEL)
        self.button(c, RUN_STOP_BOX, '不适/停止', ACCENT)

    # ----- 绘制：静态页面 -----
    def draw_static(self):
        c = self.canvas()
        if self.state == 'home':
            self.draw_home(c)
        elif self.state in ('paused', 'stopped'):
            if self.frozen is not None:
                c.draw_image(0, 0, self.frozen)
            if self.state == 'paused':
                self.draw_paused(c)
            else:
                self.draw_stopped(c)
        elif self.state == 'summary':
            self.draw_summary(c)
        elif self.state == 'history':
            self.draw_history(c)
        elif self.state == 'detail':
            self.draw_detail(c)
        return c

    def draw_home(self, c):
        self.topbar(c, '康复训练督导')
        self.text(c, 24, 54, '单人 · 侧面机位 · 选择动作开始', TEAL, 0.9)
        overrides = load_overrides(PRESCRIPTION_PATH)
        for i, mid in enumerate(MOVEMENT_ORDER):
            spec = movement_spec(mid, overrides)
            y = 96 + i * 84
            self.rect(c, 24, y, 592, 72, PANEL)
            self.text(c, 40, y + 10, spec['name'], PAPER, 1.1)
            self.text(c, 40, y + 42, spec['short'] + ' · ' + spec['target_hint'], TEAL, 0.78)
            self.text(c, 500, y + 24, '目标 %s 次' % spec.get('target_reps', 10), PAPER, 0.85)
        self.button(c, HOME_HISTORY_BOX, '历史记录', GREY)
        if self.note:
            self.text(c, 240, 366, self.note[:20], AMBER, 0.85)
            if len(self.note) > 20:
                self.text(c, 240, 390, self.note[20:40], AMBER, 0.85)
        self.text(c, 24, 428, '仅为训练督导与记录，不构成医疗诊断或治疗建议', (150, 165, 170), 0.8)
        self.text(c, 24, 452, '如感不适请立即停止并联系治疗师', (150, 165, 170), 0.8)

    def draw_paused(self, c):
        self.rect(c, 0, 0, 640, 44, INK)
        self.text(c, 16, 10, '康复训练督导 · 已暂停', PAPER, 1.0)
        self.button(c, EXIT_BOX, '退出', GREY)
        self.rect(c, 70, 140, 500, 150, INK)
        self.text(c, 96, 156, '已暂停', PAPER, 1.4)
        self.text(c, 96, 206, '原因：' + (self.engine.pause_reason if self.engine else ''), AMBER, 0.95)
        self.text(c, 96, 242, '继续后请先回到起始姿势，再开始动作', TEAL, 0.85)
        self.rect(c, 0, 362, 640, 118, INK)
        self.text(c, 14, 368, '当前计数：%d / %d' % (self.engine.total() if self.engine else 0, self.target_reps), PAPER, 0.85)
        self.button(c, PAUSE_RESUME_BOX, '继续', ACCENT)
        self.button(c, PAUSE_END_BOX, '结束训练', GREY)
        self.button(c, PAUSE_STOP_BOX, '不适/停止', ACCENT)

    def draw_stopped(self, c):
        self.rect(c, 0, 0, 640, 44, INK)
        self.text(c, 16, 10, '康复训练督导 · 已停止', PAPER, 1.0)
        self.button(c, EXIT_BOX, '退出', GREY)
        self.rect(c, 40, 100, 560, 240, INK)
        self.text(c, 64, 116, '已停止训练', ACCENT, 1.5)
        lines = ['请先坐下或扶稳休息。',
                 '如持续不适，请联系治疗师；如胸痛、头晕、明显气促，请立即就医。',
                 '本次已计 %d 次（含人工修正 %+d）。' % (
                     self.engine.total() if self.engine else 0,
                     self.engine.manual_delta if self.engine else 0)]
        y = 168
        for line in lines:
            for part in wrap_cn(line, 24):
                self.text(c, 64, y, part, PAPER, 0.95)
                y += 28
            y += 4
        self.button(c, STOP_END_BOX, '结束训练', ACCENT)
        self.button(c, STOP_HOME_BOX, '返回首页', GREY)

    def draw_summary(self, c):
        self.topbar(c, '训练小结')
        session = self.session or {}
        y = 52
        for line in local_summary(session):
            for part in wrap_cn(line, 31):
                if y <= 250:
                    self.text(c, 18, y, part, PAPER, 0.86)
                y += 23
            y += 1
        self.rect(c, 0, 252, 640, 1, GREY)
        self.text(c, 18, 258, '云端小结（%s）' % VISION_MODEL, TEAL, 0.8)
        cy = 282
        if self.cloud_state == 'idle':
            self.text(c, 18, cy, '点下方按钮，仅上传本次结构化统计，不含照片', (165, 178, 182), 0.82)
        elif self.cloud_state == 'asking':
            self.text(c, 18, cy, '正在生成云端小结，请稍等…', AMBER, 0.9)
        elif self.cloud_state == 'error':
            for part in wrap_cn(self.cloud_error, 30)[:3]:
                self.text(c, 18, cy, part, AMBER, 0.86)
                cy += 24
        else:
            for line in (self.cloud_text or '').split('\n'):
                for part in wrap_cn(line, 31):
                    if cy <= 390:
                        self.text(c, 18, cy, part, PAPER, 0.84)
                    cy += 22
        if self.note:
            self.text(c, 380, 262, self.note[:18], AMBER, 0.78)
        if self.cloud_state == 'asking':
            self.button(c, SUM_CLOUD_BOX, '生成中…', (90, 100, 105))
        elif self.cloud_state == 'error':
            self.button(c, SUM_CLOUD_BOX, '重试云端总结', ACCENT)
        elif self.cloud_state == 'done':
            self.button(c, SUM_CLOUD_BOX, '重新生成', GREY)
        else:
            self.button(c, SUM_CLOUD_BOX, '生成云端总结', ACCENT)
        self.button(c, SUM_AGAIN_BOX, '再练一次', GREY)
        self.button(c, SUM_HOME_BOX, '返回首页', GREY)

    def draw_history(self, c):
        self.topbar(c, '历史记录')
        if not self.history:
            self.text(c, 24, 90, '暂无训练记录', (165, 178, 182), 0.95)
        for i, item in enumerate(self.history[:7]):
            y = 56 + i * 44
            self.rect(c, 16, y, 608, 40, PANEL)
            created = str(item.get('created', ''))
            when = created[5:16] if len(created) >= 16 else created
            line = '%s  %s  %s 次 / 目标 %s' % (
                when, item.get('movement_name', ''), item.get('total_reps', 0), item.get('target_reps', 0))
            self.text(c, 28, y + 8, line, PAPER, 0.9)
            if item.get('cloud_summary'):
                self.text(c, 570, y + 8, '云', TEAL, 0.8)
        self.button(c, HIST_BACK_BOX, '返回', GREY)

    def draw_detail(self, c):
        self.topbar(c, '记录详情')
        item = self.detail or {}
        y = 52
        for line in local_summary(item):
            for part in wrap_cn(line, 31):
                if y <= 250:
                    self.text(c, 18, y, part, PAPER, 0.86)
                y += 23
            y += 1
        self.rect(c, 0, 252, 640, 1, GREY)
        self.text(c, 18, 258, '云端小结', TEAL, 0.8)
        cy = 282
        cloud = item.get('cloud_summary') or ''
        if cloud:
            for line in cloud.split('\n'):
                for part in wrap_cn(line, 31):
                    if cy <= 390:
                        self.text(c, 18, cy, part, PAPER, 0.84)
                    cy += 22
        else:
            self.text(c, 18, cy, '该记录未生成云端小结', (165, 178, 182), 0.85)
        self.button(c, DETAIL_BACK_BOX, '返回', GREY)


def stop_on_timeout(signum, current_frame):
    raise SystemExit(128 + signum)


def main():
    signal.signal(signal.SIGTERM, stop_on_timeout)
    try:
        with in_use():
            RehabApp().run()
    except Notice as exc:
        print(str(exc))
        raise SystemExit(2) from None
    except Exception as exc:
        print('rehab_coach 提前结束：', type(exc).__name__, str(exc)[:160])
        raise SystemExit(1)


if __name__ == '__main__':
    main()