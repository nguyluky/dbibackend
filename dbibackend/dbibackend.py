#!/usr/bin/python3
import usb.core
import usb.util
import struct
import sys
import time
import argparse
import logging
import os
import json
from enum import IntEnum
from collections import OrderedDict, deque
from pathlib import Path


log = logging.getLogger(__name__)
log.addHandler(logging.StreamHandler(sys.stdout))
log.setLevel(logging.INFO)

BUFFER_SEGMENT_DATA_SIZE = 0x100000
SPEED_WINDOW = 8.0


class Progress:
    """Speed over a sliding window; bytes re-read by the Switch are counted once."""

    def __init__(self, total_size):
        self.total_size = total_size
        self.done = 0
        self.ranges = {}
        self.sent = 0
        self.started_at = None
        self.samples = deque()
        self.last_report = 0.0

    def start(self):
        now = time.monotonic()
        if self.started_at is None:
            self.started_at = now
        # A long pause (menu, confirmation) must not drag the speed down
        if not self.samples or now - self.samples[-1][0] > SPEED_WINDOW:
            self.samples = deque([(now, self.sent)])

    def add(self, path, offset, size):
        self.sent += size
        start, end = offset, offset + size
        overlap, keep = 0, []
        for a, b in self.ranges.get(path, []):
            if b < start or a > end:
                keep.append((a, b))
            else:
                overlap += max(0, min(b, offset + size) - max(a, offset))
                start, end = min(a, start), max(b, end)
        self.ranges[path] = keep + [(start, end)]
        self.done += size - overlap
        now = time.monotonic()
        self.samples.append((now, self.sent))
        while len(self.samples) > 2 and now - self.samples[1][0] >= SPEED_WINDOW:
            self.samples.popleft()

    def report(self, path):
        now = time.monotonic()
        file_size = Path(path).stat().st_size
        file_done = sum(b - a for a, b in self.ranges.get(path, []))
        if now - self.last_report < 0.5 and file_done < file_size:
            return
        self.last_report = now
        span = now - self.samples[0][0]
        speed = (self.sent - self.samples[0][1]) / span if span > 0 else 0
        left = max(0, self.total_size - self.done)
        print('DBI_PROGRESS ' + json.dumps({
            'file': Path(path).name,
            'file_done': file_done,
            'file_size': file_size,
            'done': self.done,
            'total_size': self.total_size,
            'speed': speed,
            'eta': left / speed if speed and span >= 1 else None,
            'elapsed': now - self.started_at,
        }), flush=True)


class CommandID(IntEnum):
    EXIT = 0
    LIST_DEPRECATED = 1
    FILE_RANGE = 2
    LIST = 3


class CommandType(IntEnum):
    REQUEST = 0
    RESPONSE = 1
    ACK = 2


class UsbContext:
    def __init__(self, vid: hex, pid: hex):
        dev = usb.core.find(idVendor=vid, idProduct=pid)
        if dev is None:
            raise ConnectionError(f'Device {vid}:{pid} not found')

        dev.reset()
        dev.set_configuration()
        cfg = dev.get_active_configuration()

        self._out = usb.util.find_descriptor(
            cfg[(0, 0)],
            custom_match=lambda ep: usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_OUT
        )
        self._in = usb.util.find_descriptor(
            cfg[(0, 0)],
            custom_match=lambda ep: usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN
        )

        if self._out is None:
            raise LookupError(f'Device {vid}:{pid} output endpoint not found')
        if self._in is None:
            raise LookupError(f'Device {vid}:{pid} input endpoint not found')

    def read(self, data_size, timeout=0):
        return self._in.read(data_size, timeout=timeout)

    def write(self, data, timeout=0):
        self._out.write(data, timeout=timeout)


def process_file_range_command(data_size, context, cache=None, progress_state=None):
    log.info('File range')
    context.write(struct.pack('<4sIII', b'DBI0', CommandType.ACK, CommandID.FILE_RANGE, data_size))
    file_range_header = context.read(data_size)
    range_size = struct.unpack('<I', file_range_header[:4])[0]
    range_offset = struct.unpack('<Q', file_range_header[4:12])[0]
    nsp_name_len = struct.unpack('<I', file_range_header[12:16])[0]
    nsp_name = bytes(file_range_header[16:]).decode('utf-8')
    if cache is not None and len(cache) > 0:
        if nsp_name in cache:
            nsp_name = cache[nsp_name]

    log.info(f'Range Size: {range_size}, Range Offset: {range_offset}, Name len: {nsp_name_len}, Name: {nsp_name}')

    response_bytes = struct.pack('<4sIII', b'DBI0', CommandType.RESPONSE, CommandID.FILE_RANGE, range_size)
    context.write(response_bytes)

    ack = bytes(context.read(16, timeout=0))
    cmd_type = struct.unpack('<I', ack[4:8])[0]
    cmd_id = struct.unpack('<I', ack[8:12])[0]
    data_size = struct.unpack('<I', ack[12:16])[0]
    log.debug(f'Cmd Type: {cmd_type}, Command id: {cmd_id}, Data size: {data_size}')
    log.debug('Ack')

    with open(nsp_name, 'rb') as f:
        f.seek(range_offset)

        curr_off = 0
        while curr_off < range_size:
            read_size = min(BUFFER_SEGMENT_DATA_SIZE, range_size - curr_off)
            buf = f.read(read_size)
            if len(buf) != read_size:
                raise EOFError(f'{nsp_name}: file is shorter than the requested range')
            if progress_state is not None:
                progress_state.start()
            context.write(data=buf, timeout=0)
            if progress_state is not None:
                progress_state.add(nsp_name, range_offset + curr_off, read_size)
                progress_state.report(nsp_name)
            curr_off += read_size


def process_exit_command(context):
    log.info('Exit')
    context.write(struct.pack('<4sIII', b'DBI0', CommandType.RESPONSE, CommandID.EXIT, 0))
    sys.exit(0)


def process_list_command(context, work_dir_path=None, file_paths=None):
    log.info('Get list')

    cached_titles = OrderedDict()
    if file_paths is None:
        file_paths = (
            str(Path(dir_name) / filename)
            for dir_name, _, file_list in os.walk(work_dir_path)
            for filename in file_list
        )
    for file_path in file_paths:
        path = Path(file_path)
        if path.is_file() and path.suffix.lower() in {'.nsp', '.nsz', '.xci', '.xcz'}:
            name, index = path.name, 2
            while name in cached_titles:
                name = f'({index}) {path.name}'
                index += 1
            log.debug(f'\t{name}')
            cached_titles[name] = str(path)

    nsp_path_list = ''
    for title in cached_titles.keys():
        nsp_path_list += f'{title}\n'
    nsp_path_list_bytes = nsp_path_list.encode('utf-8')
    nsp_path_list_len = len(nsp_path_list_bytes)

    context.write(struct.pack('<4sIII', b'DBI0', CommandType.RESPONSE, CommandID.LIST, nsp_path_list_len))

    ack = bytes(context.read(16, timeout=0))
    cmd_type = struct.unpack('<I', ack[4:8])[0]
    cmd_id = struct.unpack('<I', ack[8:12])[0]
    data_size = struct.unpack('<I', ack[12:16])[0]
    log.debug(f'Cmd Type: {cmd_type}, Command id: {cmd_id}, Data size: {data_size}')
    log.debug('Ack')

    context.write(nsp_path_list_bytes)
    return cached_titles


def poll_commands(context, work_dir_path=None, file_paths=None):
    log.info('Entering command loop')

    if file_paths is None:
        source_paths = (
            Path(dir_name) / filename
            for dir_name, _, filenames in os.walk(work_dir_path)
            for filename in filenames
        )
    else:
        source_paths = (Path(path) for path in file_paths)
    total_size = sum(
        path.stat().st_size for path in source_paths
        if path.is_file() and path.suffix.lower() in {'.nsp', '.nsz', '.xci', '.xcz'}
    )
    progress_state = Progress(total_size)
    cmd_cache = None
    while True:
        cmd_header = bytes(context.read(16, timeout=0))
        magic = cmd_header[:4]

        if magic != b'DBI0':  # Tinfoil USB Command 0
            continue

        cmd_type = struct.unpack('<I', cmd_header[4:8])[0]
        cmd_id = struct.unpack('<I', cmd_header[8:12])[0]
        data_size = struct.unpack('<I', cmd_header[12:16])[0]

        log.debug(f'Cmd Type: {cmd_type}, Command id: {cmd_id}, Data size: {data_size}')

        if cmd_id == CommandID.EXIT:
            process_exit_command(context)
        elif cmd_id == CommandID.LIST:
            cmd_cache = process_list_command(context, work_dir_path, file_paths)
        elif cmd_id == CommandID.FILE_RANGE:
            process_file_range_command(
                data_size, context=context, cache=cmd_cache, progress_state=progress_state
            )
        else:
            log.warning(f'Unknown command id: {cmd_id}')
            process_exit_command(context)


def connect_to_switch():
    while True:
        try:
            switch_context = UsbContext(vid=0x057E, pid=0x3000)
        except ConnectionError as e:
            log.info('Waiting for switch')
            time.sleep(1)
            continue
        return switch_context


def get_args(args):
    parser = argparse.ArgumentParser(
        prog='dbibackend',
        description='Install local titles into Nintendo switch via USB',
        add_help=True
    )
    parent_group = parser.add_argument_group(title='Command line params')
    parent_group.add_argument('titles', type=str, nargs='?', help='Path to titles dir')
    parent_group.add_argument('--files', nargs='+', help='Explicit list of title files to serve')
    parent_group.add_argument('--debug', action='store_true', default=False, required=False,
                              help='Enable debug output')
    return parser.parse_args(args)


def main():
    args = get_args(sys.argv[1:])

    if args.debug:
        log.setLevel(logging.DEBUG)

    if not args.files and not args.titles:
        raise ValueError('Specify a titles directory or --files')
    if args.titles and not Path(args.titles).is_dir():
        raise NotADirectoryError('Specified path must be a directory')
    if args.files and not any(Path(path).is_file() for path in args.files):
        raise FileNotFoundError('None of the specified title files exist')

    poll_commands(
        connect_to_switch(),
        work_dir_path=args.titles,
        file_paths=args.files,
    )


if __name__ == '__main__':
    main()