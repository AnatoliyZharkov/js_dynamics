import asyncio
import aiohttp
import logging
import os

from api import fetch_pdf, rate_limiter
from store import OUTPUT_PATH, iter_records

PDF_DIR = 'pdf_files'  # folder for pdf files
PDF_LIMIT = 10  # how much files to download ('all' for every record)

log = logging.getLogger('parsing_log')


def _pdf_targets(src, limit):
    if limit == 'all':
        limit = float('inf')
    elif not (isinstance(limit, int) and limit >= 0):
        raise ValueError(f"PDF_LIMIT must be a non-negative int or 'all', "
                         f"got {limit!r}")
    targets = []
    if limit == 0:
        return targets
    for record in iter_records(src):
        site_record_id = record.get('site_record_id')
        record_id = record.get('record_id')
        if not site_record_id:
            continue
        targets.append((site_record_id, f"declaration-{site_record_id}-{record_id}.pdf"))
        if len(targets) >= limit:
            break
    return targets


async def download_pdfs(src=OUTPUT_PATH, out_dir=PDF_DIR, limit=PDF_LIMIT, num_workers=8):
    targets = _pdf_targets(src, limit)
    stats = {"downloaded": 0, "skipped": 0, "failed": 0, "requested": len(targets)}
    if not targets:
        log.warning(f"No records with a site_record_id in {src}")
        return stats

    os.makedirs(out_dir, exist_ok=True)
    limiter = rate_limiter()
    timeout = aiohttp.ClientTimeout(total=600, connect=30, sock_read=300)
    connector = aiohttp.TCPConnector(limit=num_workers)
    log.info(f"Downloading {len(targets)} pdfs from {src} -> {out_dir}/")
    pending = iter(targets)

    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        async def download_worker():
            for site_record_id, filename in pending:
                path = os.path.join(out_dir, filename)
                if os.path.exists(path):
                    stats["skipped"] += 1
                    continue
                blob = await fetch_pdf(session, site_record_id, limiter)
                if blob is None:
                    stats["failed"] += 1
                    continue
                tmp = path + '.part'
                with open(tmp, 'wb') as fh:
                    fh.write(blob)
                os.replace(tmp, path)
                stats["downloaded"] += 1
        await asyncio.gather(*(download_worker() for _ in range(num_workers)))

    log.info(f"Pdf download finished: {stats}")
    return stats
