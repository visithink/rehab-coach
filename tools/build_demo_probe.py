"""演示视频的板上记录探针生成器（透明起见随仓库提供，不属于应用本体）。

把 main.py 与 DemoApp 探针拼成单文件 tools/probe_rehab_demo.py，用 maixpy skill 的 cli.py run 上板运行：
探针用脚本化关键点序列（SIT_PTS / STAND_PTS，见下）驱动真实的 measure() / RepEngine / 绘制 / 提示音代码路径，
并把每一屏 640×480 canvas 存到 run artifacts，再离线合成 docs/demo.mp4。

注意：关键点是演示脚本按“坐 → 站 → 坐”时间线输入的示意数据，不是摄像头对真人的检测结果。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = "if __name__ == '__main__':\n    main()"

DRIVER = r'''

# ===== 开发期板上探针：演示录制（脚本关键点序列 → 真实测量/计次/渲染，逐帧截屏） =====
SIT_PTS = [296, 152, 286, 144, 288, 142, 272, 146, 276, 144,
           270, 190, 262, 192, 286, 240, 272, 242, 322, 268, 304, 270,
           262, 292, 252, 294, 356, 288, 346, 292, 358, 424, 346, 426]
STAND_PTS = [352, 76, 344, 68, 346, 66, 330, 70, 334, 68,
             326, 118, 318, 120, 330, 186, 318, 188, 334, 250, 320, 252,
             318, 252, 308, 254, 322, 342, 310, 344, 324, 432, 310, 434]


def _smooth(u):
    u = 0.0 if u < 0.0 else (1.0 if u > 1.0 else u)
    return u * u * (3.0 - 2.0 * u)


def demo_pose(phase_t):
    """训练页姿态进度：0=坐位（膝角约 88°），1=站直（约 179°）。周期 4.2 s。"""
    ph = phase_t % 4.2
    if ph < 0.7:
        p = 0.0
    elif ph < 2.3:
        p = _smooth((ph - 0.7) / 1.6)
    elif ph < 3.0:
        p = 1.0
    else:
        p = 1.0 - _smooth((ph - 3.0) / 1.2)
    return [int(round(SIT_PTS[i] + (STAND_PTS[i] - SIT_PTS[i]) * p)) for i in range(34)]


class DemoApp(RehabApp):
    T_HOME = 2.6
    T_READY = 3.2
    T_RUN_MAX = 13.4
    T_STOPPED = 2.6
    T_SUMMARY = 4.4

    def __init__(self):
        super().__init__()
        self._t0 = None
        self._step = 0
        self._t_run = 0.0
        self._t_stop = 0.0
        self._t_sum = 0.0
        self._bg = None
        self._bg_tried = False
        self._last_frame = None
        self._last_grab = None
        self._idx = 0
        run_dir = os.environ.get('MAIXPY_SKILL_RUN_DIR', '/tmp/maixpy_skill/manual')
        self._art_dir = run_dir + '/artifacts'
        try:
            os.makedirs(self._art_dir, exist_ok=True)
        except OSError:
            pass

    # --- 硬件：只加载姿态模型（骨架绘制用）；画面底为纯色 canvas（室内已关灯，摄像头为噪声） ---
    def ensure_hardware(self):
        if self.detector is None:
            try:
                self.detector = self.nn.YOLO11(model=POSE_MODEL, dual_buff=True)
                print('DEMO detector ready', flush=True)
            except Exception as exc:
                self.note = '姿态模型不可用（%s）' % type(exc).__name__
                return False
        return True

    def _pose(self):
        if self.state != 'running' or self.engine is None:
            return list(STAND_PTS)
        return demo_pose(time.monotonic() - self._t_run)

    def _box(self, pts):
        xs = pts[0::2]
        ys = pts[1::2]
        x0 = max(0, min(xs) - 24)
        y0 = max(0, min(ys) - 26)
        x1 = min(640, max(xs) + 24)
        y1 = min(480, max(ys) + 26)
        return (x0, y0, x1 - x0, y1 - y0)

    def step_camera(self):
        if not self.ensure_hardware():
            self.state = 'home'
            return None
        frame = self.canvas()
        pts = self._pose()
        self.person_count = 1
        self.live_points = pts
        self.live_box = self._box(pts)
        self._last_frame = frame
        if self.state == 'running' and self.engine is not None:
            m = measure(pts, self.spec)
            self.live_measure = m
            events = self.engine.feed(int(time.monotonic() * 1000), m, 1)
            for kind, payload in events:
                if kind == 'rep':
                    print('DEMO_REP %s' % json.dumps(payload, ensure_ascii=False), flush=True)
                    if self.audio is not None:
                        self.audio.play('count')
                elif kind == 'disarm':
                    self.last_flag_hint = '已暂停计数：回到起始姿势后自动继续'
                    self.hint_until = time.monotonic() + 2.5
        elif self.state == 'ready':
            self.live_measure = measure(pts, self.spec)
        time.sleep(0.015)
        return frame

    # --- 截屏 ---
    def _grab(self, canvas):
        try:
            if self._t0 is None:
                return
            now = time.monotonic()
            gap = 0.085 if self.state in ('ready', 'running') else 0.2
            if self._last_grab is not None and now - self._last_grab < gap:
                return
            self._last_grab = now
            self._idx += 1
            name = 'f_%04d.jpg' % self._idx
            canvas.save(self._art_dir + '/' + name)
            ang = self.live_measure.get('angle') if self.live_measure else None
            cnt = self.engine.total() if self.engine is not None else 0
            print('DEMO_FRAME %s %.3f %s %s %d' % (
                name, now - self._t0, self.state, ('%.1f' % ang) if ang is not None else '-', cnt), flush=True)
        except Exception as exc:
            print('DEMO grab err', type(exc).__name__, str(exc)[:60], flush=True)

    def draw_live(self, c):
        super().draw_live(c)
        self._grab(c)

    def draw_static(self):
        c = super().draw_static()
        self._grab(c)
        return c

    # --- 时间线 ---
    def advance(self):
        super().advance()
        if self._t0 is None:
            self._t0 = time.monotonic()
        t = time.monotonic() - self._t0
        if self._step == 0 and t >= self.T_HOME:
            self._step = 1
            self.choose_movement('sit_stand')
            print('DEMO state=%s t=%.2f' % (self.state, t), flush=True)
        elif self._step == 1 and t >= self.T_HOME + self.T_READY:
            self._step = 2
            self._t_run = time.monotonic()
            self.start_session()
            print('DEMO state=%s t=%.2f' % (self.state, t), flush=True)
        elif self._step == 2 and self.engine is not None:
            rep_t = time.monotonic() - self._t_run
            if (self.engine.total() >= 3 and rep_t >= 12.9) or rep_t >= self.T_RUN_MAX:
                self._step = 3
                self._t_stop = time.monotonic()
                print('DEMO stop request total=%d t=%.2f' % (self.engine.total(), rep_t), flush=True)
                self.stop_for_pain(self._last_frame)
                print('DEMO state=%s t=%.2f' % (self.state, t), flush=True)
        elif self._step == 3:
            if time.monotonic() - self._t_stop >= self.T_STOPPED:
                self._step = 4
                self._t_sum = time.monotonic()
                self.end_session('pain')
                print('DEMO state=%s reps=%s dur=%s' % (
                    self.state, self.session.get('total_reps'), self.session.get('duration_s')), flush=True)
        elif self._step == 4:
            if time.monotonic() - self._t_sum >= self.T_SUMMARY:
                self._step = 5
                try:
                    if self.session is not None:
                        p = session_path(self.session)
                        if p.is_file():
                            p.unlink()
                            print('DEMO cleaned', p.name, flush=True)
                except Exception as exc:
                    print('DEMO cleanup skipped', type(exc).__name__, flush=True)
                print('DEMO done frames=%d' % self._idx, flush=True)
                self.quit = True

    def poll_touch(self, touch, frame):
        pass


def probe_main():
    signal.signal(signal.SIGTERM, stop_on_timeout)
    with in_use():
        DemoApp().run()


if __name__ == '__main__':
    probe_main()
'''


def build():
    src = (ROOT / 'main.py').read_text(encoding='utf-8')
    if GUARD not in src:
        raise SystemExit('未找到 main() 守卫，无法拼装探针')
    body = src.rsplit(GUARD, 1)[0]
    out = ROOT / 'tools' / 'probe_rehab_demo.py'
    out.write_text(body + DRIVER, encoding='utf-8')
    print('wrote', out, out.stat().st_size, 'bytes')


if __name__ == '__main__':
    build()