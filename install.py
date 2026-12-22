"""电脑端：只读检查 + 离线自测 + 安装 + 持久 Key 管理（沿用 pinecam_shopper / guide_card 约定）。

用法（在开发包根目录执行）：
  python -B rehab_coach/install.py check      # 只读核对本地文件、id 与语法（不连设备）
  python -B rehab_coach/install.py selftest   # 跑 test_local.py 离线逻辑测试（不连设备、不联网）
  python -B rehab_coach/install.py install    # 先 mode enter 或 cli run；核对后输入 yes 安装并刷新首页
  python -B rehab_coach/install.py set-key    # 写入个人 MAP Key 到 /root/.config/rehab_coach/key（云端小结需要）
  python -B rehab_coach/install.py clear-key  # 清除持久 MAP Key
"""
import base64
import json
import shlex
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / 'skills/maixpy/scripts'))

APP_ID = 'rehab_coach'
APP_NAME = '康复训练督导'

PRE = r'''
import base64, json, sys, os, pathlib, platform, stat, subprocess, time
from pathlib import Path
apps = Path('/maixapp/apps')
refresh = apps / 'gen_app_info.py'
app = apps / '__APP_ID__'
busy = Path('/maixapp/modelbest/run/busy')
def check(ok, msg):
    if not ok:
        raise SystemExit(msg)
check(platform.machine() == 'aarch64' and apps.is_dir() and os.geteuid() == 0,
      '目标不是预期的 PineaCAM，或未用 root 登录。未执行操作。')
'''.replace('__APP_ID__', APP_ID)

STATUS = r'''
print('目标为 aarch64，已找到 /maixapp/apps。')
print('首页刷新脚本', '可用' if refresh.is_file() else '未找到')
print('应用目录', '已存在，未覆盖' if app.exists() or app.is_symlink() else '可新建')
print('资源标记', '已占用，请先结束其他应用' if busy.exists() else '无')
'''

INSTALL = r'''
check(refresh.is_file(), '缺少首页刷新脚本，已停止。')
check(not app.exists() and not app.is_symlink(), '同名目录已存在，未覆盖。请先确认旧版本，必要时手动备份移出。')
check(not busy.exists(), '设备忙，请先退出其他程序。')
data = json.load(sys.stdin)
names = {'main.py', 'icon.png', 'app.yaml'}
check(set(data) == names, '文件清单不匹配。')
files = {name: base64.b64decode(data[name], validate=True) for name in names}
check(files['app.yaml'].splitlines()[0] == b'id: __APP_ID__', '元数据不匹配。')
check(files['icon.png'].startswith(b'\x89PNG'), '图标不是 PNG。')
compile(files['main.py'], 'main.py', 'exec')
def rebuild():
    result = subprocess.run([sys.executable, str(refresh)], cwd=apps, capture_output=True, timeout=30)
    return result.returncode == 0
app.mkdir(mode=0o755)
try:
    for name, chunk in files.items():
        with (app / name).open('xb') as f:
            f.write(chunk)
        check((app / name).read_bytes() == chunk, '文件写入校验失败。')
    check(rebuild(), '首页刷新失败，撤回本次安装。')
except BaseException:
    for name in names:
        path = app / name
        if path.is_file() and not path.is_symlink() and path.read_bytes() == files[name]:
            path.unlink()
    try:
        app.rmdir()
    except OSError:
        pass
    try:
        rebuild()
    except Exception:
        pass
    raise
print('已新建 __APP_ID__（main.py / app.yaml / icon.png），核对文件并刷新首页列表。')
'''.replace('__APP_ID__', APP_ID)

KEY_TEMPLATE = r'''
check(not Path('/root/.config').is_symlink(), '配置目录异常，停止。')
cfg = Path('/root/.config/__APP_ID__')
key = cfg / '__FILE__'
check(not cfg.is_symlink() and not key.is_symlink(), '路径异常，停止。')
cfg.parent.mkdir(mode=0o700, exist_ok=True)
if not cfg.exists():
    cfg.mkdir(mode=0o700)
st = cfg.stat()
check(cfg.is_dir() and st.st_uid == 0, '密钥目录所有者不符。')
os.chmod(cfg, 0o700)
secret = sys.stdin.buffer.read(4097).strip()
check(0 < len(secret) <= 4096 and all(33 <= c <= 126 for c in secret), '输入为空或格式错误。')
tmp = cfg / ('__FILE__.tmp.' + str(os.getpid()))
try:
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
except FileExistsError:
    raise SystemExit('临时文件已存在，未写入。')
with os.fdopen(fd, 'wb') as out:
    out.write(secret)
os.chmod(tmp, 0o600)
os.replace(tmp, key)
st = key.stat()
check(not key.is_symlink() and st.st_uid == 0 and not (st.st_mode & 0o077), '权限校验失败。')
check(key.read_bytes() == secret, '写入校验失败。')
print('__DONE__')
'''.replace('__APP_ID__', APP_ID)

CLEAR_TEMPLATE = r'''
cfg = Path('/root/.config/__APP_ID__')
key = cfg / '__FILE__'
check(not cfg.is_symlink() and not key.is_symlink(), '路径异常，停止。')
if cfg.exists():
    check(cfg.is_dir() and cfg.stat().st_uid == 0, '目录所有者不符。')
if key.is_file():
    check(key.stat().st_uid == 0, '文件所有者不符。')
    key.unlink()
    print('__DONE__')
else:
    print('__NONE__')
'''.replace('__APP_ID__', APP_ID)


def key_script(filename, done):
    return KEY_TEMPLATE.replace('__FILE__', filename).replace('__DONE__', done)


def clear_script(filename, done, none):
    return (CLEAR_TEMPLATE.replace('__FILE__', filename)
            .replace('__DONE__', done).replace('__NONE__', none))


def package():
    files = {}
    for name in ('main.py', 'app.yaml', 'icon.png'):
        path = HERE / name
        if path.is_symlink() or not path.is_file():
            sys.exit('缺少 %s，三件套不完整。' % name)
        raw = path.read_bytes()
        if name == 'main.py':
            compile(raw, 'main.py', 'exec')
        elif name == 'app.yaml':
            meta = raw.decode('utf-8').splitlines()
            ids = [s for s in meta if s.strip().startswith('id:')]
            if not meta or meta[0] != ('id: ' + APP_ID) or ids != ['id: ' + APP_ID] or 'icon: icon.png' not in meta:
                sys.exit('app.yaml 的 id 或图标不匹配。')
        elif name == 'icon.png':
            if len(raw) < 24 or not raw.startswith(b'\x89PNG\r\n\x1a\n') or 0 in struct.unpack('>II', raw[16:24]):
                sys.exit('icon.png 不是有效 PNG。')
        files[name] = base64.b64encode(raw).decode('ascii')
    return json.dumps(files).encode()


def call(dev, script, data=b''):
    from maixpy_skill.ssh import ssh_command, command_env
    args = ssh_command(dev, 'python3 -c ' + shlex.quote(PRE + script))
    args = ['StrictHostKeyChecking=yes' if a == 'StrictHostKeyChecking=accept-new' else a for a in args]
    result = subprocess.run(args, input=data, env=command_env(dev), timeout=90)
    if result.returncode:
        sys.exit('未完成，请检查上面的提示。')


def set_key(dev):
    from getpass import getpass
    print('将写入 /root/.config/%s/key（目录 0700，文件 0600，重启保留）。' % APP_ID)
    secret = getpass('请输入个人 API Key（输入时不显示，不会写入日志）: ').strip()
    if not secret:
        sys.exit('输入为空，已取消。')
    if len(secret) > 4096 or not secret.isascii() or not all(33 <= ord(c) <= 126 for c in secret):
        sys.exit('Key 格式不符，已取消。')
    call(dev, key_script('key', '已写入持久 Key：/root/.config/%s/key（目录 0700，文件 0600，重启保留）' % APP_ID),
         secret.encode('ascii'))


def clear_key(dev):
    call(dev, clear_script('key', '已清除持久 Key：/root/.config/%s/key' % APP_ID,
                           '持久 Key 不存在，无需清除。'))


def selftest():
    result = subprocess.run([sys.executable, '-B', str(HERE / 'test_local.py')])
    if result.returncode:
        sys.exit('selftest 失败，请查看上面的输出。')
    print('selftest OK：离线逻辑测试全部通过（电脑端，未连设备、未联网）。')


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else 'check'
    if action == 'selftest':
        selftest()
        return
    if action == 'check':
        package()
        print('已核对 main.py / app.yaml / icon.png，id、PNG 文件头与 Python 语法检查通过。仅检查电脑文件。')
        return
    if action not in ('install', 'set-key', 'clear-key'):
        sys.exit('用法: install.py check|selftest|install|set-key|clear-key')
    from maixpy_skill.config import get_device, ConfigError
    try:
        dev = get_device(cwd=ROOT)
    except ConfigError:
        sys.exit('请先在开发包根目录配置设备。')
    if dev.device_class != 'maixcam2' or dev.user != 'root':
        sys.exit('请选择 root 用户和 maixcam2 机型。')
    print('目标设备', dev.host, flush=True)
    call(dev, STATUS)
    if action == 'set-key':
        set_key(dev)
        return
    if action == 'clear-key':
        clear_key(dev)
        return
    if '--yes' not in sys.argv:
        if input('新增应用 %s（%s）并刷新首页，核对目标后输入 yes 继续 ' % (APP_NAME, APP_ID)).strip() != 'yes':
            sys.exit('已取消。')
    call(dev, INSTALL, package())


if __name__ == '__main__':
    main()