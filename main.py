import asyncio
import aiohttp
import logging
import os
import io
import openpyxl

from api import fetch_excel, fetch_main_page, get_total_pages, rate_limiter
from pdf_download import PDF_DIR, PDF_LIMIT, download_pdfs
from store import JsonSink, OUTPUT_PATH, scan_output

NO_DATA_TEXT = ("nuk ka të dhëna", "nuk ka te dhena")

log = logging.getLogger('parsing_log')


def _trim(row):
    cells = list(row)
    while cells and (cells[-1] is None or str(cells[-1]).strip() == ""):
        cells.pop()
    return cells


def _clean(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _is_no_data(cells):
    return len(cells) == 1 and isinstance(cells[0], str) and cells[0].strip().lower() in NO_DATA_TEXT


def _is_section_title(cells):
    if len(cells) != 1 or not isinstance(cells[0], str):
        return False
    text = cells[0].strip()
    if not any(ch.isalpha() for ch in text):
        return False
    return text == text.upper()


def _make_headers(cells):
    headers, seen = [], {}
    for j, cell in enumerate(cells):
        name = (str(cell).strip() if cell is not None else "") or f"col_{j}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        headers.append(name)
    return headers


def _parse_table(header_cells, data_rows):
    headers = _make_headers(header_cells)
    table = []
    for cells in data_rows:
        if _is_no_data(cells):
            continue
        record = {}
        for j, cell in enumerate(cells):
            value = _clean(cell)
            if value is None:
                continue
            record[headers[j] if j < len(headers) else f"col_{j}"] = value
        if record:
            table.append(record)
    return table


def _parse_key_values(rows):
    fields = {}
    for cells in rows:
        for i in range(0, len(cells) - 1, 2):
            key, value = _clean(cells[i]), _clean(cells[i + 1])
            if key is not None:
                fields[str(key)] = value
    return fields


def _parse_section(body):
    if not body:
        return []
    first = body[0]
    if _is_no_data(first):
        return []
    if len(first) > 1:
        if str(first[0]).strip().rstrip('.').lower() == 'nr':
            return _parse_table(first, body[1:])
        return _parse_key_values(body)

    return {"text": " ".join(str(r[0]).strip() for r in body)}


def parse_excel_data(excel_bytes):
    if not excel_bytes:
        return {}
    try:
        wb = openpyxl.load_workbook(io.BytesIO(excel_bytes), data_only=True, read_only=True)
    except Exception as e:
        log.warning(f"Could not open workbook ({len(excel_bytes)} bytes): {e}")
        return {}
    parsed_data = {}
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            sections = {}
            title, buffer = None, []
            for row in ws.iter_rows(values_only=True):
                cells = _trim(row)
                if not cells:
                    continue
                if _is_section_title(cells):
                    if title is not None:
                        sections[title] = _parse_section(buffer)
                    title, buffer = cells[0].strip(), []
                    continue
                buffer.append(cells)
            if title is not None:
                sections[title] = _parse_section(buffer)
            elif buffer:
                sections[sheet_name] = _parse_section(buffer)
            if sections:
                parsed_data[sheet_name] = sections
        return parsed_data
    finally:
        wb.close()


def build_record(item):
    name = (item.get("name") or "").strip()
    year = item.get("year")
    return {
        "record_id": f"{name.lower().replace(' ', '-')}-{year}",
        "site_record_id": item.get("id"),
        "source": {
            "main_info": {
                "emri": item.get("name"),
                "institucioni": item.get("institution"),
                "pozita": item.get("position"),
                "viti_i_deklarimit": year,
                "lloji_i_deklarimit": item.get("declarationType")
            },
            "declaration_file": f"{name.replace(' ', '-')}.xlsx"
        }
    }


def attach_sections(record, parsed):
    for sheet_sections in parsed.values():
        if not isinstance(sheet_sections, dict):
            continue
        for name, body in sheet_sections.items():
            key, suffix = name, 2
            while key in record:
                key = f"{name} ({suffix})"
                suffix += 1
            record[key] = body
    return record


async def handle_item(session, item, limiter, sink, stats):
    record = build_record(item)
    site_record_id = record["site_record_id"]
    if not site_record_id:
        stats["no_id"] += 1
        await sink.write(record)
        return
    blob = await fetch_excel(session, site_record_id, limiter)
    if blob is None:
        stats["doc_failed"] += 1
        return
    parsed = await asyncio.to_thread(parse_excel_data, blob)
    attach_sections(record, parsed)
    stats["ok"] += 1
    await sink.write(record)


async def worker(session, queue, limiter, sink, stats, done_ids, failed_pages):
    while True:
        page = await queue.get()
        if page is None:
            queue.task_done()
            break
        try:
            items = await fetch_main_page(session, page, limiter)
            if items is None:
                log.warning(f"Page {page}: could not be fetched, recording as failed")
                failed_pages.append(page)
            elif not items:
                log.info(f"Page {page}: is empty")
            else:
                pending = [it for it in items if it.get("id") not in done_ids]
                skipped = len(items) - len(pending)
                stats["skipped"] += skipped
                await asyncio.gather(*(handle_item(session, it, limiter, sink, stats) for it in pending))
                stats["pages_done"] += 1
                log.info(f"Page {page}: {len(pending)} fetched, {skipped} already had, total written {sink.written}")
        except Exception as e:
            log.exception(f"Page {page}: unexpected error: {e}")
            failed_pages.append(page)
        finally:
            queue.task_done()


async def run(num_workers=8, max_pages=None, output=OUTPUT_PATH):
    limiter = rate_limiter()
    stats = {"ok": 0, "doc_failed": 0, "no_id": 0, "skipped": 0, "pages_done": 0}
    failed_pages = []
    done_ids, resume_offset = scan_output(output)
    if done_ids:
        log.info(f"Resuming: {len(done_ids)} records already in {output}")

    timeout = aiohttp.ClientTimeout(total=180, connect=30, sock_read=120)
    connector = aiohttp.TCPConnector(limit=40)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        probe = await get_total_pages(session, limiter)
        if probe is None:
            log.error("Could not determine page count, aborting")
            return stats
        total_pages, total_count = probe
        if max_pages:
            total_pages = min(total_pages, max_pages)
        log.info(f"{total_count} declarations across {total_pages} pages -> {output}")
        with JsonSink(output, resume_offset) as sink:
            async def drain(pages):
                queue = asyncio.Queue(maxsize=num_workers * 2)
                workers = [asyncio.create_task(worker(session, queue, limiter, sink, stats, done_ids, failed_pages))
                           for _ in range(num_workers)]
                for page in pages:
                    await queue.put(page)
                for _ in range(num_workers):
                    await queue.put(None)
                await asyncio.gather(*workers)

            await drain(range(1, total_pages + 1))
            if failed_pages:
                retry_pages = sorted(set(failed_pages))
                failed_pages.clear()
                log.info(f"Retrying {len(retry_pages)} failed pages")
                await drain(retry_pages)
            written = sink.written

    log.info(f"Finished: {stats}, written this run {written}")
    if failed_pages:
        log.warning(f"Pages still failing after retry: {sorted(set(failed_pages))}")
    return stats


def main():
    logging.basicConfig(filename='parsing.log', level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    log.info("Start parsing process...")
    stats = asyncio.run(run())
    print(f"crawl: {stats} -> {OUTPUT_PATH}")
    if not os.path.exists(OUTPUT_PATH):
        log.error(f"No {OUTPUT_PATH}, skipping pdf download")
        print(f"crawl produced no {OUTPUT_PATH}; nothing to download")
        return
    if PDF_LIMIT:
        pdf_stats = asyncio.run(download_pdfs())
        print(f"{pdf_stats['downloaded']} pdfs downloaded, "
              f"{pdf_stats['skipped']} already on disk, {pdf_stats['failed']} failed "
              f"(of {pdf_stats['requested']}) -> {PDF_DIR}/")
    else:
        print(f"pdf download skipped (PDF_LIMIT = {PDF_LIMIT!r})")
    log.info("Finish parsing process")


if __name__ == "__main__":
    main()
