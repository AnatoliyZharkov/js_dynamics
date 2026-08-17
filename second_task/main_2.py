import json
import logging
import requests

from supercias import SECTIONS, BlockedError, SuperciasClient, BaseError, free_us_proxy, log

RUC_ID = '0993382671001'


def main_2():
    logging.basicConfig(filename='second_parsing.log', level=logging.INFO, format="%(levelname)s %(message)s")

    client = SuperciasClient()
    try:
        record = client.lookup(RUC_ID, sections=SECTIONS)
        with open("company.json", "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=2)
    except BlockedError as e:
        log.error(f"Blocked: {e}")
        raise e
    except BaseError as e:
        log.error(f"Parsing failed: {e}")
        raise e
    except requests.RequestException as e:
        log.error(f"Bad proxy: {free_us_proxy}, {type(e).__name__}: {e}")
        raise e
    except Exception as e:
        log.error(f"Unexpected error: {e}")
        raise e


if __name__ == "__main__":
    main_2()
