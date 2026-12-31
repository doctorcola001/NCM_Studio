# -*- coding: utf-8 -*-
"""
NCM Studio · Android 端（Kivy）

相对交接版的改动：
  * 输出目录不再写回源目录。Android 上源文件常在 /storage 只读或受限位置，
    直接写回会 Permission denied —— 这是交接版在真机上必然踩的坑。
    现在默认写到「Music/NCM Studio」，拿不到权限时退回应用私有目录。
  * 运行时申请存储权限（API 33 要 READ_MEDIA_AUDIO，旧版要 READ/WRITE_EXTERNAL_STORAGE）
  * 逐文件进度 + 失败原因可见（交接版 except 里直接 pass，失败等于静默消失）
  * 支持取消；转换跑在后台线程，界面不卡
  * 中文文件名、非法字符都已由 core.safe_stem 处理

buildozer 需要 Linux 环境，见 README。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
from pathlib import Path
from threading import Thread
from urllib.parse import unquote
from uuid import uuid4

from kivy.animation import Animation
from kivy.app import App
from kivy.base import ExceptionHandler, ExceptionManager
from kivy.clock import Clock
from kivy.core.image import Image as CoreImage
from kivy.core.window import Window
from kivy.graphics import Color, Line, Rectangle, RoundedRectangle
from kivy.logger import Logger
from kivy.metrics import dp
from kivy.properties import NumericProperty
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.checkbox import CheckBox
from kivy.uix.filechooser import FileChooserListView
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.progressbar import ProgressBar
from kivy.uix.scrollview import ScrollView
from kivy.uix.widget import Widget
from kivy.utils import platform

from ncmdump import NCMError, dump, read_info

IS_ANDROID = platform == 'android'
FONT_DIR = Path(__file__).resolve().parent / 'fonts'
ASSETS_DIR = Path(__file__).resolve().parent / 'assets'

# Gemini 4 Neon 主题色：深紫黑底 + 粉紫霓虹点缀
BG = (0.063, 0.043, 0.122, 1)              # #100B1F
CARD = (0.115, 0.085, 0.21, 0.88)          # 半透明卡片，让背景羽化图微微透出
CARD_SOLID = (0.125, 0.09, 0.23, 1)
ACCENT = (0.76, 0.46, 1.0, 1)              # 薰衣草紫
PINK = (1.0, 0.44, 0.85, 1)                # 霓虹粉
TEXT = (0.95, 0.93, 1.0, 1)
MUTED = (0.72, 0.65, 0.84, 1)


def register_fonts() -> bool:
    """
    用内置思源黑体顶掉 Kivy 默认的 Roboto。

    必须做：Roboto 不含 CJK 字形，不换字体的话所有中文都是方框。
    字体已按 GB2312 全集子集化（约 1.9 MB/个），常规 + 粗体共 3.8 MB。
    """
    regular = FONT_DIR / 'NotoSansSC-Regular.otf'
    bold = FONT_DIR / 'NotoSansSC-Bold.otf'
    if not regular.is_file():
        return False
    from kivy.core.text import LabelBase
    b = bold if bold.is_file() else regular
    LabelBase.register(name='Roboto', fn_regular=str(regular), fn_bold=str(b),
                       fn_italic=str(regular), fn_bolditalic=str(b))
    return True


register_fonts()


# --------------------------------------------------------------------------- #
# UI 回调异常兜底：Kivy 主循环里的未捕获异常默认会直接退出 Python 进程
# （Android 上表现为「闪退」+ exit-info status=255）。这里记录异常并保持运行，
# 避免单个按钮回调写错就把整个应用带走。
# --------------------------------------------------------------------------- #
class _KeepAliveExceptionHandler(ExceptionHandler):
    def handle_exception(self, inst):
        Logger.exception('Unhandled callback exception (kept app alive)')
        try:
            app = App.get_running_app()
            if app is not None and hasattr(app, 'status'):
                app.status.text = f'操作出错（已保持运行）：{inst}'
        except Exception:
            pass
        return ExceptionManager.PASS


ExceptionManager.add_handler(_KeepAliveExceptionHandler())


def ncm_display_name(display_name: str, last_segment: str = '') -> str:
    """从 SAF 文件名或 URI 最后一段里挑出合法的 .ncm 文件名，挑不到返回空串。

    部分 OEM 选择器对多选 URI 返回的 _display_name 不带扩展名，而 lastPathSegment
    （如 "primary:Download/xxx.ncm"）里仍带完整文件名，因此做两层兜底。
    """
    for raw in (display_name, unquote(last_segment or '')):
        name = (raw or '').replace('\\', '/').rsplit('/', 1)[-1].strip()
        if name.lower().endswith('.ncm') and len(name) > 4:
            return name
    return ''


def _collect_picker_uri_strings(intent) -> list[str]:
    """从系统选择器返回的 Intent 里尽量收齐 URI 字符串。

    标准行为在 ClipData（多选）或 getData()（单选）里；部分 OEM 文件管理器会把
    选中项放在 extras 的列表/数组或单个 Uri 里，这里一并兜底。转成字符串是为了
    安全跨线程传给后台复制线程。
    """
    found = []

    def add(raw):
        try:
            s = str(raw)
        except Exception:
            return
        if s and (s.startswith('content://') or s.startswith('file://')) and s not in found:
            found.append(s)

    try:
        clips = intent.getClipData()
        if clips is not None:
            for index in range(int(clips.getItemCount())):
                try:
                    item = clips.getItemAt(index)
                    uri = item.getUri() if item is not None else None
                    if uri is not None:
                        add(uri.toString())
                except Exception as exc:
                    Logger.warning(f'SAF ClipData item {index} error: {exc}')
    except Exception as exc:
        Logger.warning(f'SAF getClipData error: {exc}')

    try:
        data_uri = intent.getData()
        if data_uri is not None:
            add(data_uri.toString())
    except Exception as exc:
        Logger.warning(f'SAF getData error: {exc}')

    if not found:
        try:
            extras = intent.getExtras()
            if extras is not None:
                keys = extras.keySet().toArray()
                for key_obj in keys:
                    key = str(key_obj)
                    try:
                        val = extras.get(key)
                    except Exception:
                        continue
                    if val is None:
                        continue
                    if isinstance(val, str):
                        add(val)
                    else:
                        try:
                            n = int(val.size()) if hasattr(val, 'size') else len(val)
                            for i in range(n):
                                v = val.get(i) if hasattr(val, 'get') else val[i]
                                add(getattr(v, 'toString', lambda: v)())
                        except Exception:
                            pass
        except Exception as exc:
            Logger.warning(f'SAF extras scan error: {exc}')
    return found


# --------------------------------------------------------------------------- #
# 路径与权限（纯逻辑，不依赖 Kivy 组件，便于在桌面上测试）
# --------------------------------------------------------------------------- #
def output_root() -> Path:
    """默认输出目录：Android 走公共音乐目录，失败再退回应用私有目录。"""
    if IS_ANDROID:
        try:
            from android.storage import primary_external_storage_path
            return Path(primary_external_storage_path()) / 'Music' / 'NCM Studio'
        except Exception:
            from android.storage import app_storage_path
            return Path(app_storage_path()) / 'output'
    return Path.home() / 'NCMStudio'


def start_dir() -> str:
    """文件选择器的起始目录。"""
    for cand in (
        '/storage/emulated/0/Download',
        '/storage/emulated/0/Music',
        '/sdcard/Download',
    ):
        if Path(cand).is_dir():
            return cand
    if IS_ANDROID:
        try:
            from android.storage import primary_external_storage_path
            return primary_external_storage_path()
        except Exception:
            return '/'
    return str(Path.home())


def request_storage_permissions() -> None:
    """旧版 Android 写公共音乐目录需要传统存储权限。"""
    if not IS_ANDROID:
        return
    try:
        from jnius import autoclass
        if int(autoclass('android.os.Build$VERSION').SDK_INT) >= 29:
            return
        from android.permissions import Permission, request_permissions
        request_permissions([Permission.READ_EXTERNAL_STORAGE,
                             Permission.WRITE_EXTERNAL_STORAGE])
    except Exception:
        pass


def _android_sdk() -> int:
    from jnius import autoclass
    return int(autoclass('android.os.Build$VERSION').SDK_INT)


def _uri_display_name(resolver, uri) -> str:
    cursor = resolver.query(uri, None, None, None, None)
    if cursor is None:
        return ''
    try:
        if not cursor.moveToFirst():
            return ''
        column = cursor.getColumnIndex('_display_name')
        if column < 0:
            column = cursor.getColumnIndex('display_name')
        return str(cursor.getString(column)) if column >= 0 else ''
    finally:
        cursor.close()


def _open_content_uri_fd(resolver, uri) -> int:
    """Open a SAF-granted URI and return a duplicated OS file descriptor."""
    descriptor = resolver.openFileDescriptor(uri, 'r')
    if descriptor is None:
        raise OSError('无法打开所选文件')
    fd = os.dup(int(descriptor.getFd()))
    descriptor.close()
    return fd


def _publish_media_store(local_file: Path, skip: bool) -> tuple[str, bool]:
    """Publish converted audio under Music/NCM Studio using scoped storage."""
    from jnius import autoclass

    Media = autoclass('android.provider.MediaStore$Audio$Media')
    ContentValues = autoclass('android.content.ContentValues')
    ContentUris = autoclass('android.content.ContentUris')
    Integer = autoclass('java.lang.Integer')
    PythonActivity = autoclass('org.kivy.android.PythonActivity')
    resolver = PythonActivity.mActivity.getContentResolver()
    collection = Media.EXTERNAL_CONTENT_URI
    display_name = local_file.name
    relative_path = 'Music/NCM Studio/'

    cursor = resolver.query(collection, None,
                            '_display_name=? AND relative_path=?',
                            [display_name, relative_path], None)
    previous = []
    if cursor is not None:
        try:
            id_column = cursor.getColumnIndex('_id')
            while cursor.moveToNext():
                if id_column >= 0:
                    previous.append(ContentUris.withAppendedId(
                        collection, cursor.getLong(id_column)))
        finally:
            cursor.close()
    if previous and skip:
        return display_name, True

    values = ContentValues()
    values.put('_display_name', display_name)
    values.put('mime_type', 'audio/flac' if local_file.suffix.lower() == '.flac'
               else 'audio/mpeg')
    values.put('relative_path', relative_path)
    values.put('is_pending', Integer(1))
    uri = resolver.insert(collection, values)
    if uri is None:
        raise OSError('无法创建音乐文件')
    try:
        descriptor = resolver.openFileDescriptor(uri, 'rwt')
        if descriptor is None:
            raise OSError('无法写入音乐文件')
        fd = os.dup(int(descriptor.getFd()))
        descriptor.close()
        with os.fdopen(fd, 'wb') as target, local_file.open('rb') as source:
            shutil.copyfileobj(source, target, 1024 * 1024)
        ready = ContentValues()
        ready.put('is_pending', Integer(0))
        resolver.update(uri, ready, None, None)
    except Exception:
        resolver.delete(uri, None, None)
        raise

    for old_uri in previous:
        resolver.delete(old_uri, None, None)
    return f'Music/NCM Studio/{display_name}', False


def collect_ncm(paths) -> list[str]:
    """把文件和目录展开成 .ncm 列表，去重保序。"""
    seen, out = set(), []
    for raw in paths:
        p = Path(raw)
        items = sorted(p.rglob('*.ncm')) if p.is_dir() else [p]
        for f in items:
            if f.suffix.lower() != '.ncm' or not f.is_file():
                continue
            key = str(f.resolve()) if f.exists() else str(f)
            if key in seen:
                continue
            seen.add(key)
            out.append(str(f))
    return out


def convert_batch(files, out_dir=None, use_title=True, skip=True,
                  on_progress=None, on_file_done=None, should_cancel=None):
    """
    批量转换（纯逻辑，无 UI 依赖）。

    on_progress(index, done_bytes, total_bytes)
    on_file_done(index, state, detail)   state ∈ 完成/已跳过/失败/已取消
    should_cancel() 返回 True 时中断
    返回 (ok, skipped, failed)
    """
    ok = skipped = failed = 0
    for idx, path in enumerate(files):
        if should_cancel and should_cancel():
            if on_file_done:
                on_file_done(idx, '已取消', '')
            continue
        try:
            cb = None
            if on_progress:
                cb = (lambda d, t, i=idx: on_progress(i, d, t))
            out = dump(path, out_dir=out_dir, use_title=use_title, skip=skip, progress=cb)
            if out is None:
                skipped += 1
                if on_file_done:
                    on_file_done(idx, '已跳过', '目标已存在')
            else:
                ok += 1
                if on_file_done:
                    on_file_done(idx, '完成', str(out))
        except Exception as exc:
            if should_cancel and should_cancel():
                if on_file_done:
                    on_file_done(idx, '已取消', '')
                continue
            failed += 1
            detail = str(exc) if isinstance(exc, NCMError) else f'{type(exc).__name__}: {exc}'
            if on_file_done:
                on_file_done(idx, '失败', detail)
    return ok, skipped, failed


# --------------------------------------------------------------------------- #
# 圆角方形 UI 组件 + Gemini 羽化背景
# --------------------------------------------------------------------------- #
_TEX_CACHE: dict = {}


def _load_tex(filename: str):
    """加载素材纹理并缓存引用（防止被 GC 回收后纹理丢失）。"""
    if filename not in _TEX_CACHE:
        path = ASSETS_DIR / filename
        tex = CoreImage(str(path)).texture if path.is_file() else None
        _TEX_CACHE[filename] = tex
    return _TEX_CACHE[filename]


class RoundedButton(Button):
    """圆角方形按钮：按下平滑变色，primary 走粉紫渐变交叉淡入。"""

    press_t = NumericProperty(0.0)

    def __init__(self, text='', variant='secondary', radius=dp(14), **kw):
        super().__init__(text=text, **kw)
        self.background_normal = ''
        self.background_down = ''
        self.background_color = (0, 0, 0, 0)
        self.variant = variant
        self.radius = radius
        self.color = TEXT
        self.font_size = '14sp'
        if variant == 'primary':
            self.bold = True
            self._press_target = None      # 使用第二张渐变纹理交叉淡入
            self._border_normal = (1.0, 1.0, 1.0, 0.28)
            self._border_press = (1.0, 0.75, 0.92, 0.85)
        elif variant == 'danger':
            self._press_target = (0.82, 0.24, 0.56)
            self._border_normal = (1.0, 0.42, 0.72, 0.30)
            self._border_press = (1.0, 0.50, 0.78, 0.75)
            self._base_rgba = (0.25, 0.12, 0.24, 0.94)
        else:
            self._press_target = (0.48, 0.25, 0.88)   # 按下变成霓虹紫
            self._border_normal = (0.68, 0.44, 1.0, 0.34)
            self._border_press = (0.95, 0.62, 1.0, 0.85)
            self._base_rgba = (0.13, 0.09, 0.25, 0.92)
        if variant == 'primary':
            self._base_rgba = (1.0, 1.0, 1.0, 1.0)

        with self.canvas.before:
            self._c_base = Color(*self._base_rgba)
            self._rect = RoundedRectangle(
                pos=self.pos, size=self.size, radius=[self.radius])
            if variant == 'primary':
                self._rect.texture = _load_tex('btn_gradient.png')
            self._c_press = Color(0, 0, 0, 0)
            self._rect_press = RoundedRectangle(
                pos=self.pos, size=self.size, radius=[self.radius])
            if variant == 'primary':
                self._rect_press.texture = _load_tex('btn_gradient_press.png')
            self._c_border = Color(*self._border_normal)
            self._line = Line(
                rounded_rectangle=(self.x, self.y, self.width, self.height, self.radius),
                width=dp(1.2))
        self.bind(pos=self._sync_canvas, size=self._sync_canvas,
                  state=self._update_state, disabled=self._update_state)
        self._sync_canvas()
        self._update_state()

    def _sync_canvas(self, *_):
        self._rect.pos = self.pos
        self._rect.size = self.size
        self._rect_press.pos = self.pos
        self._rect_press.size = self.size
        self._line.rounded_rectangle = (self.x, self.y, self.width, self.height, self.radius)

    def on_press_t(self, *_):
        t = self.press_t
        if self.variant == 'primary':
            # 底层渐变保持不变，上层按下渐变的透明度从 0 -> 1 淡入
            self._c_press.rgba = (1.0, 1.0, 1.0, t)
        else:
            r, g, b = self._press_target
            self._c_press.rgba = (r, g, b, t)

    def _update_state(self, *_):
        Animation.cancel_all(self, 'press_t')
        down = self.state == 'down' and not self.disabled
        Animation(press_t=1.0 if down else 0.0, duration=0.13, t='out_cubic').start(self)
        self.opacity = 0.45 if self.disabled else 1.0
        bc = self._border_press if down else self._border_normal
        self._c_border.rgba = bc


class RoundedCard(BoxLayout):
    """圆角卡片容器，半透明底色 + 细霓虹描边，叠在 Gemini 背景上方。"""

    def __init__(self, bg_rgba=CARD, border_rgba=(0.68, 0.44, 1.0, 0.22),
                 radius=dp(16), **kw):
        super().__init__(**kw)
        self.radius = radius
        with self.canvas.before:
            Color(*bg_rgba)
            self._rr = RoundedRectangle(pos=self.pos, size=self.size,
                                        radius=[self.radius])
            Color(*border_rgba)
            self._ln = Line(rounded_rectangle=(self.x, self.y, self.width,
                                              self.height, self.radius),
                            width=dp(1))
        self.bind(pos=self._sync_card, size=self._sync_card)

    def _sync_card(self, *_):
        self._rr.pos = self.pos
        self._rr.size = self.size
        self._ln.rounded_rectangle = (self.x, self.y, self.width, self.height, self.radius)


class GeminiBackdrop(Widget):
    """底层羽化 Gemini 背景：保持宽高比居中偏下放置，绝不遮挡交互。"""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.tex = _load_tex('gemini_bg.png')
        with self.canvas.before:
            Color(1, 1, 1, 1)
            self._rect = Rectangle(pos=(0, 0), size=(1, 1), texture=self.tex)
        self.bind(pos=self._layout_bg, size=self._layout_bg)
        self._layout_bg()

    def _layout_bg(self, *_):
        if not self.tex or not self.width or not self.height:
            return
        tex_w, tex_h = self.tex.size
        ratio = tex_h / tex_w if tex_w else 1.34
        w = min(self.width * 0.98, self.height * 0.66)
        h = w * ratio
        if h > self.height * 0.78:
            h = self.height * 0.78
            w = h / ratio
        # 居中略偏下，顶部标题区保持干净
        x = self.x + (self.width - w) / 2
        y = self.y + self.height * 0.40 - h / 2
        self._rect.pos = (x, max(self.y, y))
        self._rect.size = (w, h)


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
class NCMApp(App):
    title = 'NCM Studio'

    def build(self):
        Window.clearcolor = BG
        self._cancel = False
        self.files: list[str] = []
        if IS_ANDROID:
            self._android_user_data_dir = Path(self.user_data_dir)
            from android import activity
            activity.bind(on_activity_result=self._on_picker_result)
            self._picker_bound = True

        content = BoxLayout(orientation='vertical', padding=dp(16), spacing=dp(10))

        title_row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(46))
        title = Label(text='NCM Studio', font_size='28sp', bold=True, color=TEXT,
                      size_hint_x=1, halign='left', valign='middle')
        title.bind(size=lambda *_: setattr(title, 'text_size', (title.width, None)))
        tag = Label(text='NEON', font_size='11sp', bold=True, color=PINK,
                    size_hint_x=None, width=dp(52), halign='right', valign='middle')
        title_row.add_widget(title)
        title_row.add_widget(tag)
        content.add_widget(title_row)

        sub = Label(text='选择 .ncm 文件，转换为原始 MP3 / FLAC（保留封面与标签）',
                    font_size='12sp', color=MUTED, size_hint_y=None, height=dp(22),
                    halign='left', valign='middle')
        sub.bind(size=lambda *_: setattr(sub, 'text_size', (sub.width, None)))
        content.add_widget(sub)

        if IS_ANDROID:
            choose_card = RoundedCard(size_hint_y=None, height=dp(58), padding=dp(5))
            choose = RoundedButton(text='从设备选择 .ncm 文件', variant='primary',
                                   radius=dp(12), size_hint_y=1)
            choose.bind(on_release=self.choose_android_files)
            choose_card.add_widget(choose)
            content.add_widget(choose_card)

            sel_card = RoundedCard(size_hint_y=None, height=dp(76), padding=dp(10),
                                   orientation='vertical')
            self.selection_label = Label(text='尚未选择文件', font_size='12sp',
                                         color=MUTED, halign='left', valign='middle',
                                         size_hint_y=1)
            self.selection_label.bind(size=lambda *_: setattr(
                self.selection_label, 'text_size', (self.selection_label.width, None)))
            self.count_label = Label(text='未选择文件', font_size='13sp', bold=True,
                                     color=ACCENT, size_hint_y=None, height=dp(22),
                                     halign='left', valign='middle')
            self.count_label.bind(size=lambda *_: setattr(
                self.count_label, 'text_size', (self.count_label.width, None)))
            sel_card.add_widget(self.selection_label)
            sel_card.add_widget(self.count_label)
            content.add_widget(sel_card)
        else:
            chooser_card = RoundedCard(size_hint_y=1, padding=dp(4))
            self.chooser = FileChooserListView(path=start_dir(), filters=['*.ncm'],
                                               multiselect=True, size_hint_y=1)
            self.chooser.bind(selection=self.on_selection)
            chooser_card.add_widget(self.chooser)
            content.add_widget(chooser_card)
            self.count_label = Label(text='未选择文件', font_size='13sp', color=MUTED,
                                     size_hint_y=None, height=dp(22))

        content.add_widget(self._option_row('用歌名命名文件', True, 'opt_title'))
        content.add_widget(self._option_row('跳过已存在的文件', True, 'opt_skip'))

        self.progress = ProgressBar(max=1, value=0, size_hint_y=None, height=dp(8))
        content.add_widget(self.progress)

        info_card = RoundedCard(orientation='vertical', size_hint_y=1,
                                minimum_height=dp(110), padding=dp(10), spacing=dp(4))
        self.status = Label(text='就绪', font_size='13sp', bold=True, color=TEXT,
                            size_hint_y=None, height=dp(24), halign='left', valign='middle')
        self.status.bind(size=lambda *_: setattr(self.status, 'text_size', (self.status.width, None)))
        info_card.add_widget(self.status)

        self.log_label = Label(text='', font_size='11sp', color=MUTED, size_hint_y=None,
                               halign='left', valign='top')
        self.log_label.bind(width=lambda *_: setattr(self.log_label, 'text_size',
                                                     (self.log_label.width, None)))
        self.log_label.bind(texture_size=lambda *_: setattr(self.log_label, 'height',
                                                            self.log_label.texture_size[1]))
        scroll = ScrollView(size_hint_y=1)
        scroll.add_widget(self.log_label)
        info_card.add_widget(scroll)
        content.add_widget(info_card)

        row = BoxLayout(size_hint_y=None, height=dp(52), spacing=dp(10))
        self.btn_go = RoundedButton(text='开始转换', variant='primary')
        self.btn_go.bind(on_release=self.start)
        self.btn_cancel = RoundedButton(text='取消', variant='danger', disabled=True)
        self.btn_cancel.bind(on_release=self.cancel)
        btn_out = self.btn_out = RoundedButton(text='输出目录', variant='secondary')
        btn_out.bind(on_release=self.show_out_dir)
        row.add_widget(btn_out)
        row.add_widget(self.btn_cancel)
        row.add_widget(self.btn_go)
        content.add_widget(row)

        # 底层放羽化 Gemini 背景，上层放内容卡片
        root = FloatLayout()
        root.add_widget(GeminiBackdrop(size_hint=(1, 1), pos=(0, 0)))
        root.add_widget(content)
        content.size_hint = (1, 1)
        content.pos_hint = {'x': 0, 'y': 0}

        Clock.schedule_once(lambda *_: request_storage_permissions(), 0.5)
        return root

    def _option_row(self, text, active, attr):
        card = RoundedCard(size_hint_y=None, height=dp(38), padding=(dp(8), dp(0), dp(12), dp(0)),
                           spacing=dp(8), radius=dp(12),
                           bg_rgba=(0.11, 0.08, 0.20, 0.80))
        cb = CheckBox(active=active, size_hint_x=None, width=dp(36),
                      color=PINK)
        setattr(self, attr, cb)
        lb = Label(text=text, font_size='13sp', color=TEXT, halign='left', valign='middle')
        lb.bind(size=lambda *_: setattr(lb, 'text_size', (lb.width, None)))
        card.add_widget(cb)
        card.add_widget(lb)
        return card

    # ---- 选择 ----
    def choose_android_files(self, *_):
        try:
            from jnius import autoclass
            Intent = autoclass('android.content.Intent')
            intent = Intent(Intent.ACTION_OPEN_DOCUMENT)
            intent.addCategory(Intent.CATEGORY_OPENABLE)
            intent.setType('*/*')
            intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, True)
            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION |
                            Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
            self._picker_request_code = 9137
            autoclass('org.kivy.android.PythonActivity').mActivity.startActivityForResult(
                intent, self._picker_request_code)
            self.status.text = '请在系统文件选择器中选择 .ncm 文件'
        except Exception as exc:
            self.status.text = f'无法打开文件选择器：{exc}'

    def _on_picker_result(self, request_code, result_code, intent):
        if request_code != getattr(self, '_picker_request_code', None):
            return
        try:
            if result_code != -1 or intent is None:
                self._post(lambda: setattr(self.status, 'text', '已取消选择'))
                return
            uri_strings = _collect_picker_uri_strings(intent)
            Logger.info(f'SAF picker returned {len(uri_strings)} uri(s): {intent}')
            self._import_seq = getattr(self, '_import_seq', 0) + 1
            seq = self._import_seq
            self.status.text = '正在读取所选文件…'
            Thread(target=self._import_saf_uris,
                   args=(uri_strings, seq), daemon=True).start()
        except Exception as exc:
            Logger.exception('Failed to start SAF import')
            self._post(lambda e=exc: setattr(
                self.status, 'text', f'读取所选文件失败：{e}'))

    def _import_saf_uris(self, uri_strings, seq):
        """后台线程读取 SAF URI 并复制到私有目录，避免阻塞主线程触发 ANR。"""
        selected = []
        errors = []
        non_ncm = 0
        try:
            from jnius import autoclass
            Uri = autoclass('android.net.Uri')
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            resolver = PythonActivity.mActivity.getContentResolver()

            import_dir = self._android_user_data_dir / 'selected-inputs'
            import_dir.mkdir(parents=True, exist_ok=True)
            total = len(uri_strings)
            for index, uri_str in enumerate(uri_strings, start=1):
                self._post(lambda i=index, n=total: setattr(
                    self.status, 'text', f'正在导入第 {i}/{n} 个文件…'))
                uri = Uri.parse(uri_str)
                try:
                    display = _uri_display_name(resolver, uri)
                    try:
                        segment = str(uri.getLastPathSegment() or '')
                    except Exception:
                        segment = ''
                    name = ncm_display_name(display, segment)
                    if not name:
                        non_ncm += 1
                        Logger.info(f'SAF skip non-ncm: display={display!r} '
                                    f'segment={segment!r} uri={uri_str}')
                        continue
                    safe_name = Path(name).name
                    destination = import_dir / f'{uuid4().hex}_{safe_name}'
                    fd = None
                    try:
                        fd = _open_content_uri_fd(resolver, uri)
                        with os.fdopen(fd, 'rb') as source:
                            fd = None      # 交由 with 负责关闭
                            with destination.open('wb') as target:
                                shutil.copyfileobj(source, target, 1024 * 1024)
                        selected.append(str(destination))
                    except Exception as exc:
                        Logger.exception(f'SAF import failed for {uri_str}')
                        destination.unlink(missing_ok=True)
                        errors.append(f'{safe_name}: {exc}')
                    finally:
                        if fd is not None:
                            os.close(fd)
                except Exception as exc:
                    Logger.exception(f'SAF open failed for {uri_str}')
                    errors.append(f'{uri_str[-40:]}: {exc}')
            selected_paths = {Path(path) for path in selected}
            for old_path in import_dir.iterdir():
                if old_path.is_file() and old_path not in selected_paths:
                    old_path.unlink(missing_ok=True)
            if errors:
                status = f'有 {len(errors)} 个文件无法读取：{errors[0]}'
            elif selected:
                status = f'选择完成（{len(selected)} 个文件）'
            else:
                status = '未读到 .ncm 文件（请勾选文件后点底部「完成」）'
            if non_ncm and selected:
                status += f' · 跳过 {non_ncm} 个非 .ncm'
            if seq == getattr(self, '_import_seq', 0):
                self._post(lambda s=selected, st=status: self._show_android_selection(s, st))
        except Exception as exc:
            Logger.exception('SAF import worker crashed')
            self._post(lambda e=exc: setattr(
                self.status, 'text', f'复制所选文件失败：{e}'))

    def _show_android_selection(self, selected, status):
        self.files = selected
        self.count_label.text = (f'已选择 {len(selected)} 个文件' if selected
                                 else '未选择 .ncm 文件')
        self.selection_label.text = '\n'.join(
            Path(path).name.split('_', 1)[-1] for path in selected[:3])
        if len(selected) > 3:
            self.selection_label.text += f'\n另有 {len(selected) - 3} 个文件'
        self.status.text = status
        Window.canvas.ask_update()

    def on_selection(self, _chooser, selection):
        self.files = collect_ncm(selection)
        self.count_label.text = f'已选择 {len(self.files)} 个文件' if self.files else '未选择文件'

    def show_out_dir(self, *_):
        if IS_ANDROID:
            try:
                if _android_sdk() >= 29:
                    msg = '输出位置：Music/NCM Studio（系统「文件管理 → 音乐」或「手机存储/Music/NCM Studio」）'
                else:
                    msg = f'输出目录：{output_root()}'
            except Exception:
                msg = f'输出目录：{output_root()}'
        else:
            msg = f'输出目录：{output_root()}'
        self.status.text = msg
        self._log(msg)

    # ---- 转换 ----
    def start(self, *_):
        if not self.files:
            self.status.text = '请先在文件列表里选中 .ncm 文件'
            return
        if getattr(self, '_running', False):
            return
        self._running = True
        self._cancel = False
        self.btn_go.disabled = True
        self.btn_cancel.disabled = False
        self.progress.max = len(self.files)
        self.progress.value = 0
        self.log_label.text = ''
        self.status.text = f'准备转换 {len(self.files)} 个文件…'

        files = list(self.files)
        if IS_ANDROID and _android_sdk() >= 29:
            private_dir = Path(self.user_data_dir)
            private_dir.mkdir(parents=True, exist_ok=True)
            out = Path(tempfile.mkdtemp(prefix='ncmstudio-output-', dir=private_dir))
        else:
            out = output_root()
            try:
                out.mkdir(parents=True, exist_ok=True)
            except Exception:
                out = None
        Thread(target=self._work, args=(files, out), daemon=True).start()

    def _post(self, fn):
        """回调派发：主线程直接跑，子线程才排进 Kivy 时钟。"""
        if threading.current_thread() is threading.main_thread():
            fn()
        else:
            Clock.schedule_once(lambda dt: fn(), 0)

    def _work(self, files, out):
        if IS_ANDROID and _android_sdk() >= 29:
            self._work_scoped_android(files, out)
            return
        ok, skipped, failed = convert_batch(
            files,
            out_dir=out,
            use_title=self.opt_title.active,
            skip=self.opt_skip.active,
            on_progress=lambda i, d, t: self._post(lambda: self._progress(i, d, t)),
            on_file_done=lambda i, s, d: self._post(lambda: self._file_done(i, s, d)),
            should_cancel=lambda: self._cancel,
        )
        self._post(lambda: self._finished(ok, skipped, failed))

    def _work_scoped_android(self, files, out):
        ok = skipped = failed = 0
        for idx, path in enumerate(files):
            if self._cancel:
                self._post(lambda i=idx: self._file_done(i, '已取消', ''))
                continue
            try:
                item_dir = Path(out) / str(idx)
                item_dir.mkdir(parents=True, exist_ok=True)
                output = dump(
                    path, out_dir=item_dir, use_title=self.opt_title.active,
                    skip=False,
                    progress=lambda done, total, i=idx: self._post(
                        lambda: self._progress(i, done, total)))
                if output is None:
                    skipped += 1
                    self._post(lambda i=idx: self._file_done(i, '已跳过', ''))
                    continue
                name, existed = _publish_media_store(Path(output), self.opt_skip.active)
                if existed:
                    skipped += 1
                    self._post(lambda i=idx: self._file_done(i, '已跳过', '目标已存在'))
                else:
                    ok += 1
                    self._post(lambda i=idx, n=name: self._file_done(i, '完成', n))
            except Exception as exc:
                if self._cancel:
                    self._post(lambda i=idx: self._file_done(i, '已取消', ''))
                else:
                    failed += 1
                    self._post(lambda i=idx, e=exc: self._file_done(
                        i, '失败', f'{type(e).__name__}: {e}'))
        shutil.rmtree(out, ignore_errors=True)
        self._post(lambda: self._finished(ok, skipped, failed))

    def _progress(self, idx, done, total):
        if total:
            self.status.text = (f'正在转换第 {idx + 1}/{len(self.files)} 个 '
                                f'· {done * 100 // total}%')

    def _file_done(self, idx, state, detail):
        self.progress.value = min(self.progress.value + 1, self.progress.max)
        name = Path(self.files[idx]).name if idx < len(self.files) else ''
        # 用纯 ASCII 标记：不依赖字体是否覆盖 ✓/✗ 这类符号
        mark = {'完成': '+', '已跳过': '·', '失败': '!', '已取消': '-'}.get(state, '·')
        if state == '失败':
            self._log(f'{mark} {name}  {detail}')
        else:
            self._log(f'{mark} {name}  {state}')

    def _finished(self, ok, skipped, failed):
        self._running = False
        self.btn_go.disabled = False
        self.btn_cancel.disabled = True
        summary = f'完成 {ok}'
        if skipped:
            summary += f' · 跳过 {skipped}'
        if failed:
            summary += f' · 失败 {failed}'
        self.status.text = summary
        self._log(f'输出目录：{output_root()}')

    def _log(self, line):
        self.log_label.text = (self.log_label.text + '\n' + line).strip('\n')

    def cancel(self, *_):
        self._cancel = True
        self.btn_cancel.disabled = True
        self.status.text = '正在取消…'


if __name__ == '__main__':
    NCMApp().run()
