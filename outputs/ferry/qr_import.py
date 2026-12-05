"""Local QR recognition for an image chosen by the user or a live GTK camera preview."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit

import platform_ops
from control import ControlError


def subscription_url(payload):
    try:
        value = payload.decode("utf-8").strip()
        parsed = urlsplit(value)
        if parsed.scheme in ("clash", "clashmeta", "flclash") and parsed.netloc == "install-config":
            links = parse_qs(parsed.query).get("url", [])
            value = links[0] if len(links) == 1 else ""
            parsed = urlsplit(value)
        if (parsed.scheme in ("http", "https") and parsed.hostname and len(value) <= 8192
                and all(c.isprintable() and not c.isspace() for c in value)):
            return value
    except (UnicodeError, ValueError):
        pass
    raise ControlError("二维码中没有有效的 HTTP 或 HTTPS 订阅链接。")


def decode_pixels(width, height, channels, stride, pixels):
    name = "qr-decode.exe" if platform_ops.IS_WINDOWS else "qr-decode"
    binary = platform_ops.resource_dir() / "runtime" / name
    try:
        result = subprocess.run([str(binary), str(width), str(height),
                                 str(channels), str(stride)],
                                input=pixels, capture_output=True, timeout=4,
                                **platform_ops.popen_kwargs())
    except (OSError, subprocess.SubprocessError):
        raise ControlError("二维码识别工具不可用，请检查安装包。") from None
    if result.returncode == 2:
        return None
    if result.returncode == 3:
        raise ControlError("画面中有多个二维码，请只保留要导入的一个。")
    if result.returncode:
        raise ControlError("二维码图像读取失败。")
    return subscription_url(result.stdout)


def decode(pixbuf):
    return decode_pixels(pixbuf.get_width(), pixbuf.get_height(),
                         pixbuf.get_n_channels(), pixbuf.get_rowstride(),
                         pixbuf.get_pixels())


def _decode_image_qt(path):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    img = QImage(str(path))
    if img.isNull():
        raise ControlError("无法读取二维码图片。")
    if max(img.width(), img.height()) > 3200:
        img = img.scaled(3200, 3200, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
    raw = bytes(rgba.constBits())[:rgba.bytesPerLine() * rgba.height()]
    return decode_pixels(rgba.width(), rgba.height(), 4, rgba.bytesPerLine(), raw)


def image_url(path):
    if not path or not Path(path).is_file():
        raise ControlError("请选择二维码图片文件。")
    if platform_ops.IS_WINDOWS:
        url = _decode_image_qt(path)
    else:
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf, GLib
            fmt, width, height = GdkPixbuf.Pixbuf.get_file_info(str(path))
            if not fmt or fmt.get_name() not in ("png", "jpeg") or min(width, height) <= 0:
                raise ControlError("请选择 PNG 或 JPEG 二维码图片。")
            scale = min(1, 3200 / max(width, height))
            image = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), max(1, round(width * scale)),
                                                            max(1, round(height * scale)), True)
            url = decode(image)
        except ImportError:
            url = _decode_image_qt(path)
        except Exception as err:
            if isinstance(err, ControlError):
                raise
            raise ControlError("无法读取二维码图片。") from None
    if not url:
        raise ControlError("没有识别到二维码，请使用清晰、完整的二维码图片。")
    return url


def scan_camera(parent):
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk
    try:
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        Gst.init(None)
        pipeline = Gst.parse_launch("v4l2src ! decodebin ! videoconvert ! videoscale ! video/x-raw,width=640,height=480 "
                                    "! gdkpixbufsink name=preview post-messages=false sync=false")
    except (ValueError, ImportError, GLib.Error):
        raise ControlError("摄像头扫码需要 GStreamer 视频插件，也可以选择二维码图片。") from None

    dialog = Gtk.Dialog(title="摄像头扫码", transient_for=parent, modal=True, destroy_with_parent=True)
    dialog.add_button("取消", Gtk.ResponseType.CANCEL)
    box = dialog.get_content_area()
    box.set_border_width(10)
    preview = Gtk.Image()
    preview.set_size_request(480, 360)
    box.pack_start(preview, True, True, 0)
    box.pack_start(Gtk.Label(label="请将订阅二维码置于画面中央。"), False, False, 6)
    sink = pipeline.get_by_name("preview")
    bus = pipeline.get_bus()
    worker = ThreadPoolExecutor(max_workers=1)
    pending = None
    url = error = None

    def tick():
        nonlocal pending, url, error
        if bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS):
            error = "无法获取摄像头画面，请检查设备权限或选择二维码图片。"
        elif pending is not None and pending.done():
            try:
                url = pending.result()
            except ControlError as err:
                error = str(err)
            pending = None
        if url or error:
            dialog.response(Gtk.ResponseType.OK)
            return True  # Removed in the dialog cleanup.
        frame = sink.get_property("last-pixbuf")
        if frame:
            preview.set_from_pixbuf(frame.scale_simple(480, 360, GdkPixbuf.InterpType.BILINEAR))
            if pending is None:
                pending = worker.submit(decode, frame)
        return True

    timer = None
    try:
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise ControlError("无法打开摄像头，请检查设备或选择二维码图片。")
        timer = GLib.timeout_add(180, tick)
        dialog.show_all()
        response = dialog.run()
        if error:
            raise ControlError(error)
        return url if response == Gtk.ResponseType.OK else None
    finally:
        if timer is not None:
            GLib.source_remove(timer)
        pipeline.set_state(Gst.State.NULL)
        worker.shutdown(wait=False, cancel_futures=True)
        dialog.destroy()
