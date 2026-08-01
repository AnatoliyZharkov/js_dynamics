import asyncio
import json
import logging
import os

OUTPUT_PATH = 'declarations.json'

EDGES = b' ,\r\n'  # array punctuation wrapping a record on its own line

log = logging.getLogger('parsing_log')


def _iter_json_lines(path):
    with open(path, 'rb') as fh:
        for line_no, raw in enumerate(fh, 1):
            text = raw.strip(EDGES)
            end = fh.tell() - len(raw) + len(raw.rstrip(EDGES))
            if text in (b'[', b']', b''):
                continue
            try:
                yield json.loads(text), end
            except ValueError as e:
                log.warning(f"{path}:{line_no}: skipping unreadable line: {e}")


def scan_output(path):
    if not os.path.exists(path):
        return set(), None
    done, offset = set(), None
    for record, end in _iter_json_lines(path):
        done.add(record.get("site_record_id"))
        offset = end
    done.discard(None)
    return done, offset


class JsonSink:
    def __init__(self, path, resume_offset=None):
        self.path = path
        self.resume_offset = resume_offset
        self.lock = asyncio.Lock()
        self.written = 0
        self.separator = ',\n  '

    def __enter__(self):
        if self.resume_offset:
            with open(self.path, 'r+b') as fh:
                fh.truncate(self.resume_offset)
            self.handle = open(self.path, 'a', encoding='utf-8')
        else:
            self.handle = open(self.path, 'w', encoding='utf-8')
            self.handle.write('[')
            self.separator = '\n  '
        return self

    def __exit__(self, *exc):
        self.handle.write('\n]\n')
        self.handle.close()

    async def write(self, record):
        chunk = json.dumps(record, ensure_ascii=False, default=str)
        async with self.lock:
            self.handle.write(self.separator + chunk)
            self.separator = ',\n  '
            self.written += 1
            if self.written % 500 == 0:
                self.handle.flush()


def iter_records(src=OUTPUT_PATH):
    if not os.path.exists(src):
        raise FileNotFoundError(f"{src} not found - run the crawl first")
    for record, _ in _iter_json_lines(src):
        yield record
