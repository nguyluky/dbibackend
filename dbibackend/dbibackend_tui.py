#!/usr/bin/env python3
"""dbibackend với giao diện TUI (Textual). Cài: pip install pyusb textual"""
import argparse
import os
import queue
import struct
import sys
import threading
import time
from collections import deque
from enum import IntEnum
from pathlib import Path

import usb.core
import usb.util
from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import DataTable, Footer, Header, ProgressBar, RichLog, Static

BUFFER_SEGMENT_DATA_SIZE = 0x100000
EXTENSIONS = ('.nsp', '.nsz', '.xci')
VID, PID = 0x057E, 0x3000


class CommandID(IntEnum):
    EXIT = 0
    LIST_DEPRECATED = 1
    FILE_RANGE = 2
    LIST = 3


class CommandType(IntEnum):
    REQUEST = 0
    RESPONSE = 1
    ACK = 2


def scan_titles(work_dir):
    """Trả về {tên hiển thị: đường dẫn}."""
    titles = {}
    for dir_name, _, files in os.walk(work_dir):
        for filename in sorted(files):
            if not filename.lower().endswith(EXTENSIONS):
                continue
            name, n = filename, 2
            while name in titles:  # trùng tên ở thư mục khác
                name, n = f'({n}) {filename}', n + 1
            titles[name] = Path(dir_name) / filename
    return dict(sorted(titles.items(), key=lambda kv: kv[0].lower()))


class UsbContext:
    def __init__(self, vid, pid):
        dev = usb.core.find(idVendor=vid, idProduct=pid)
        if dev is None:
            raise ConnectionError('Không tìm thấy Switch')
        self.dev = dev
        dev.reset()
        dev.set_configuration()
        intf = dev.get_active_configuration()[(0, 0)]

        def endpoint(direction):
            return usb.util.find_descriptor(
                intf,
                custom_match=lambda ep: usb.util.endpoint_direction(ep.bEndpointAddress) == direction)

        self._out = endpoint(usb.util.ENDPOINT_OUT)
        self._in = endpoint(usb.util.ENDPOINT_IN)
        if self._out is None or self._in is None:
            raise LookupError('Không tìm thấy endpoint USB')

    def read(self, size, timeout=0):
        return bytes(self._in.read(size, timeout=timeout))

    def write(self, data, timeout=0):
        self._out.write(data, timeout=timeout)

    def close(self):
        usb.util.dispose_resources(self.dev)


class DbiServer:
    """Xử lý giao thức DBI, báo sự kiện qua hàm emit(loại, *dữ_liệu)."""

    def __init__(self, work_dir, emit):
        self.work_dir = work_dir
        self.emit = emit
        self.titles = scan_titles(work_dir)
        self.selected = set(self.titles)
        self.stop = threading.Event()

    def rescan(self):
        new = scan_titles(self.work_dir)
        added = set(new) - set(self.titles)
        self.selected = (self.selected & set(new)) | added
        self.titles = new

    def run(self):
        waiting = False
        while not self.stop.is_set():
            context = None
            try:
                context = UsbContext(VID, PID)
                waiting = False
                self.emit('status', 'Đã kết nối, đang chờ lệnh từ DBI')
                self.session(context)
            except ConnectionError:
                if not waiting:
                    self.emit('status', 'Đang chờ Switch…')
                    waiting = True
            except Exception as e:  # rút cáp, lỗi quyền, thiếu libusb...
                self.emit('log', f'Lỗi: {e}')
                self.emit('status', 'Mất kết nối, đang thử lại…')
            finally:
                if context:
                    context.close()
            self.stop.wait(2)

    def session(self, context):
        while not self.stop.is_set():
            try:
                header = context.read(16, timeout=1000)
            except usb.core.USBTimeoutError:
                continue
            if header[:4] != b'DBI0':
                continue
            _, cmd_id, size = struct.unpack('<III', header[4:16])
            if cmd_id == CommandID.LIST:
                self.send_list(context)
            elif cmd_id == CommandID.FILE_RANGE:
                self.send_range(context, size)
            else:
                self.reply(context, CommandType.RESPONSE, CommandID.EXIT, 0)
                self.emit('log', 'DBI đã đóng phiên')
                self.emit('status', 'Phiên kết thúc, đang chờ phiên mới…')
                return

    @staticmethod
    def reply(context, cmd_type, cmd_id, size):
        context.write(struct.pack('<4sIII', b'DBI0', cmd_type, cmd_id, size))

    def send_list(self, context):
        names = [n for n in self.titles if n in self.selected]
        data = ''.join(f'{n}\n' for n in names).encode('utf-8')
        self.reply(context, CommandType.RESPONSE, CommandID.LIST, len(data))
        context.read(16)  # ACK
        context.write(data)
        self.emit('log', f'Đã gửi danh sách: {len(names)} file')

    def send_range(self, context, data_size):
        self.reply(context, CommandType.ACK, CommandID.FILE_RANGE, data_size)
        header = context.read(data_size)
        range_size, range_offset, _ = struct.unpack('<IQI', header[:16])
        name = header[16:].decode('utf-8').rstrip('\0')
        # Chỉ phục vụ file nằm trong thư mục đã quét
        path = self.titles.get(name)
        if path is None:
            raise FileNotFoundError(f'Switch yêu cầu file không có trong danh sách: {name}')

        with open(path, 'rb') as f:
            total = os.fstat(f.fileno()).st_size
            self.reply(context, CommandType.RESPONSE, CommandID.FILE_RANGE, range_size)
            context.read(16)  # ACK
            f.seek(range_offset)
            sent = 0
            while sent < range_size:
                buf = f.read(min(BUFFER_SEGMENT_DATA_SIZE, range_size - sent))
                if not buf:
                    raise EOFError(f'File ngắn hơn dự kiến: {name}')
                context.write(buf)
                self.emit('progress', name, range_offset + sent, len(buf), total)
                sent += len(buf)


def merge(ranges, start, end):
    """Gộp các đoạn đã gửi để không đếm trùng khi Switch đọc lại."""
    result = []
    for s, e in ranges:
        if e < start or s > end:
            result.append((s, e))
        else:
            start, end = min(s, start), max(e, end)
    result.append((start, end))
    return result


def duration(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


class DbiApp(App):
    TITLE = 'DBI Backend'
    CSS = """
    #status, #current, #timing { height: 1; padding: 0 1; }
    #status { text-style: bold; color: $accent; }
    DataTable { height: 2fr; }
    ProgressBar { padding: 0 1; }
    RichLog { height: 1fr; border-top: solid $accent; }
    """
    BINDINGS = [
        ('space', 'toggle', 'Chọn/bỏ'),
        ('a', 'toggle_all', 'Tất cả'),
        ('r', 'rescan', 'Quét lại'),
        ('q', 'quit', 'Thoát'),
    ]

    def __init__(self, work_dir):
        super().__init__()
        self.ui_queue = queue.Queue()
        self.server = DbiServer(work_dir, lambda *event: self.ui_queue.put(event))
        self.sent_ranges = {}
        self.samples = deque()  # (thời điểm, số byte) để tính tốc độ
        self.current = None
        self.current_total = 0
        self.file_times = {}  # tên -> [bắt đầu, lần gửi cuối]
        self.session_start = None
        self.last_sent = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static('Đang khởi động…', id='status')
        yield DataTable(cursor_type='row', zebra_stripes=True)
        yield Static('Chưa truyền file nào', id='current', markup=False)
        yield ProgressBar(total=100, show_eta=False)
        yield Static('', id='timing')
        yield RichLog(markup=False, wrap=True, max_lines=500)
        yield Footer()

    def on_mount(self):
        table = self.query_one(DataTable)
        for key, label in (('sel', 'Chọn'), ('name', 'Tên file'), ('size', 'Dung lượng'), ('done', 'Đã gửi')):
            table.add_column(label, key=key)
        self.fill_table()
        table.focus()
        threading.Thread(target=self.server.run, daemon=True).start()
        self.set_interval(0.2, self.drain_queue)

    def on_unmount(self):
        self.server.stop.set()

    def mark(self, name):
        return '✔' if name in self.server.selected else ''

    def percent(self, name, total):
        done = sum(e - s for s, e in self.sent_ranges.get(name, []))
        return min(100, done * 100 / total) if total else 0

    def fill_table(self):
        table = self.query_one(DataTable)
        table.clear()
        for name, path in self.server.titles.items():
            size = path.stat().st_size
            done = f'{self.percent(name, size):.0f}%' if name in self.sent_ranges else ''
            table.add_row(self.mark(name), Text(name), f'{size / 1024**3:.2f} GB', done, key=name)
        self.sub_title = f'{len(self.server.selected)}/{len(self.server.titles)} file được chọn'

    def refresh_marks(self):
        table = self.query_one(DataTable)
        for name in self.server.titles:
            table.update_cell(name, 'sel', self.mark(name))
        self.sub_title = f'{len(self.server.selected)}/{len(self.server.titles)} file được chọn'

    def action_toggle(self):
        table = self.query_one(DataTable)
        if not table.row_count:
            return
        name = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        self.server.selected = self.server.selected ^ {name}
        self.refresh_marks()

    def on_data_table_row_selected(self, _):
        self.action_toggle()  # Enter hoặc click

    def action_toggle_all(self):
        everything = set(self.server.titles)
        self.server.selected = set() if self.server.selected == everything else everything
        self.refresh_marks()

    def action_rescan(self):
        self.server.rescan()
        self.fill_table()
        self.query_one(RichLog).write('Đã quét lại. Mở lại danh sách trên DBI để cập nhật.')

    def drain_queue(self):
        updated = {}
        while True:
            try:
                kind, *data = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == 'status':
                self.query_one('#status', Static).update(data[0])
                self.query_one(RichLog).write(f'{time.strftime("%H:%M:%S")} {data[0]}')
            elif kind == 'log':
                self.query_one(RichLog).write(f'{time.strftime("%H:%M:%S")} {data[0]}')
            else:
                self.track(*data)
                updated[data[0]] = data[3]

        for name, total in updated.items():
            if name in self.server.titles:
                self.query_one(DataTable).update_cell(name, 'done', f'{self.percent(name, total):.0f}%')
        if self.current:
            self.show_progress()

    def track(self, name, offset, length, total):
        now = time.monotonic()
        times = self.file_times.get(name)
        # Cài lại một file đã xong: tính lại từ đầu
        if times and now - times[1] > 10 and self.percent(name, total) >= 100:
            del self.file_times[name], self.sent_ranges[name]
        if name != self.current:
            self.samples.clear()
        self.file_times.setdefault(name, [now, now])[1] = now
        self.sent_ranges[name] = merge(self.sent_ranges.get(name, []), offset, offset + length)
        self.samples.append((now, length))
        self.session_start = self.session_start or now
        self.last_sent = now
        self.current, self.current_total = name, total

    def show_progress(self):
        now = time.monotonic()
        while self.samples and now - self.samples[0][0] > 10:
            self.samples.popleft()
        start, last = self.file_times[self.current]
        pct = self.percent(self.current, self.current_total)
        done = pct >= 100
        idle = now - last > 10
        # Tốc độ trung bình trong tối đa 10 giây gần nhất
        window = max(1, min(10, now - start))
        speed = 0 if done or idle else sum(n for _, n in self.samples) / window

        if done:
            eta = 'Đã gửi xong'
        elif speed:
            left = self.current_total * (100 - pct) / 100 / speed
            finish = time.strftime('%H:%M:%S', time.localtime(time.time() + left))
            eta = f'Còn lại ~{duration(left)} (xong lúc ~{finish})'
        else:
            eta = 'Tạm dừng, còn lại --:--'

        # Đồng hồ dừng khi đã xong hoặc không còn truyền
        elapsed = (last if done or idle else now) - start
        session = (self.last_sent if done or idle else now) - self.session_start
        self.query_one(ProgressBar).update(progress=pct)
        self.query_one('#current', Static).update(f'{speed / 1024**2:6.1f} MB/s  {self.current}')
        self.query_one('#timing', Static).update(
            f'File: {duration(elapsed)} | {eta} | Cả phiên: {duration(session)}')


def run_cli(work_dir):
    def emit(kind, *data):
        if kind != 'progress':
            print(data[0], flush=True)

    try:
        DbiServer(work_dir, emit).run()
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(prog='dbibackend', description='Cài title vào Switch qua USB')
    parser.add_argument('titles', help='Thư mục chứa title')
    parser.add_argument('--cli', action='store_true', help='Chạy dạng dòng lệnh, không TUI')
    args = parser.parse_args()
    if not Path(args.titles).is_dir():
        sys.exit('Đường dẫn phải là một thư mục')
    if args.cli:
        run_cli(args.titles)
    else:
        DbiApp(args.titles).run()


if __name__ == '__main__':
    main()