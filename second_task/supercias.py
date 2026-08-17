import base64
import hashlib
import html
import json
import logging
import re
import time
import lxml.html
import requests

BASE = "https://appscvsgen.supercias.gob.ec/consultaCompanias"
SEARCH_URL = f"{BASE}/societario/busquedaCompanias.jsf"
CHALLENGE_URL = f"{BASE}/altcha-challenge"
RESULT_URLS = {
    "societario": f"{BASE}/societario/informacionCompanias.jsf",
    "seguros": f"{BASE}/societario/informacionCompaniasSeguros.jsf",
}

FORM = "frmBusquedaCompanias"
RUC = "2"

SECTIONS = {
    # "informacion_general": "menuInformacionGeneral",
    "accionistas": "menuAccionistas",
    "beneficiarios_finales": "menuBeneficiariosFinales"
}

user_agent = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

free_us_proxy = "http://72.56.75.158:8080"

log = logging.getLogger("second_parsing_log")


class BaseError(Exception):
    pass


class BlockedError(Exception):
    pass


class SuperciasClient:
    def __init__(self, timeout=60):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = True
        self.session.headers.update({"User-Agent": user_agent, "Accept-Language": "es-EC,es;q=0.9"})
        self.session.proxies = {"http": free_us_proxy, "https": free_us_proxy}
        self.view_state = None
        self.result_url = RESULT_URLS["societario"]
        self.client_fields = {
            f"{FORM}:browser": "Chrome",
            f"{FORM}:altoBrowser": "900",
            f"{FORM}:anchoBrowser": "1440",
            f"{FORM}:menuDispositivoMovil": "hidden",
        }

    def _check(self, response):
        if "Unauthorized Request Blocked" in response.text:
            raise BlockedError("WAF block page returned - this IP is not allowed, use a proxy")
        return response

    def _ajax(self, url, form, source, execute, render, fields, behavior=None):
        data = {
            "javax.faces.partial.ajax": "true",
            "javax.faces.source": source,
            "javax.faces.partial.execute": execute,
            "javax.faces.partial.render": render,
            form: form,
            "javax.faces.ViewState": self.view_state,
            **fields,
        }
        if behavior:
            data["javax.faces.behavior.event"] = behavior
            if behavior == "valueChange":
                data["javax.faces.partial.event"] = "change"
        response = self._check(self.session.post(url, data=data, timeout=self.timeout, headers={
            "Faces-Request": "partial/ajax",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Referer": url,
            "Origin": "https://appscvsgen.supercias.gob.ec",
        }))
        if "<error-name>" in response.text:
            name = re.search(r"<error-name>([^<]*)</error-name>", response.text)
            raise BaseError(f"JSF error: {name.group(1) if name else 'unknown'}")
        self.view_state = _get_view_state(response.text) or self.view_state
        return response.text

    def _search_ajax(self, source, execute, render, fields, behavior=None):
        return self._ajax(SEARCH_URL, FORM, source, execute, render,
                          {**self.client_fields, **fields}, behavior)

    def _solve_challenge(self, referer):
        challenge = self._check(self.session.get(
            CHALLENGE_URL, headers={"Referer": referer}, timeout=self.timeout)).json()
        return solve_altcha(challenge)

    def open_search_page(self):
        body = self._check(self.session.get(SEARCH_URL, timeout=self.timeout)).text
        self.view_state = _get_view_state(body)
        if not self.view_state:
            raise BaseError("no ViewState on the search page")
        return body

    def select_search_type(self, tipo):
        self._search_ajax(f"{FORM}:tipoBusqueda", f"{FORM}:tipoBusqueda",
                          f"{FORM}:parametroBusqueda {FORM}:panelCompaniaSeleccionada {FORM}:panelCaptcha "
                          f"{FORM}:btnConsultarCompania", {f"{FORM}:tipoBusqueda": tipo}, behavior="valueChange")

    def suggest(self, tipo, term):
        body = self._search_ajax(f"{FORM}:parametroBusqueda", f"{FORM}:parametroBusqueda", f"{FORM}:parametroBusqueda",
                                 {f"{FORM}:tipoBusqueda": tipo, f"{FORM}:parametroBusqueda_input": term,
                                  f"{FORM}:parametroBusqueda_query": term})
        return [html.unescape(v) for v in re.findall(r'data-item-value="([^"]+)"', body)]

    def select_company(self, tipo, item):
        return self._search_ajax(f"{FORM}:parametroBusqueda", f"{FORM}:parametroBusqueda",
                                 f"{FORM}:parametroBusqueda {FORM}:panelCompaniaSeleccionada {FORM}:panelCaptcha "
                                 f"{FORM}:btnConsultarCompania",
                                 {f"{FORM}:tipoBusqueda": tipo, f"{FORM}:parametroBusqueda_input": item,
                                  f"{FORM}:parametroBusqueda_itemSelect": item}, behavior="itemSelect")

    def submit(self, tipo, item):
        body = self._search_ajax(
            f"{FORM}:btnConsultarCompania", FORM, "",
            {f"{FORM}:tipoBusqueda": tipo, f"{FORM}:parametroBusqueda_input": item,
             f"{FORM}:payloadOculto": self._solve_challenge(SEARCH_URL),
             f"{FORM}:btnConsultarCompania": f"{FORM}:btnConsultarCompania"})
        args = _ajax_args(body)
        if not args.get("procesamientoCorrecto"):
            raise BaseError(f"query rejected by the server (args={args})")
        return args.get("sector", "societario")

    def fetch_result_page(self, sector):
        self.result_url = RESULT_URLS.get(sector, RESULT_URLS["societario"])
        body = self._check(self.session.get(
            self.result_url, headers={"Referer": SEARCH_URL}, timeout=self.timeout)).text
        self.view_state = _get_view_state(body) or self.view_state
        return body

    def open_section(self, key):
        menu = SECTIONS[key]
        target = "frmInformacionCompanias:panelGroupInformacionCompanias frmCaptcha:panelCaptcha"
        body = self._ajax(self.result_url, "frmMenu", f"frmMenu:{menu}", f"frmMenu:{menu}", target,
                          {f"frmMenu:{menu}": f"frmMenu:{menu}"})
        if _ajax_args(body).get("presentarPopupCaptcha"):
            body = self._ajax(self.result_url, "frmCaptcha", "frmCaptcha:btnPresentarContenido", "frmCaptcha",
                              "frmInformacionCompanias:panelGroupInformacionCompanias frmCaptcha:msgCaptcha",
                              {"frmCaptcha:payloadOcultoPopup": self._solve_challenge(self.result_url),
                               "frmCaptcha:btnPresentarContenido": "frmCaptcha:btnPresentarContenido"})
        panel = re.search(r'<update id="frmInformacionCompanias:panelGroupInformacionCompanias">'
                          r'<!\[CDATA\[(.*?)\]\]></update>', body, re.S)
        if not panel:
            raise BaseError(f"section {key!r} returned no panel")
        return parse_panel(panel.group(1))

    def lookup(self, term, sections=()):
        self.open_search_page()
        self.select_search_type(RUC)
        options = self.suggest(RUC, term)
        if not options:
            raise BaseError(f"no company matches {term!r}")
        item = options[0]
        log.info("selected %s (of %d matches)", item, len(options))
        self.select_company(RUC, item)
        sector = self.submit(RUC, item)
        record = parse_result_page(self.fetch_result_page(sector))
        for key in sections:
            try:
                record[key] = self.open_section(key)
                log.info("loaded section %s", key)
            except BaseError as e:
                log.warning("section %s failed: %s", key, e)
                record[key] = {"error": str(e)}
        return record


def solve_altcha(challenge):
    salt, target = challenge["salt"], challenge["challenge"]
    maxnumber = int(challenge.get("maxnumber", 1_000_000))
    started = time.time()
    for number in range(maxnumber + 1):
        if hashlib.sha256(f"{salt}{number}".encode()).hexdigest() == target:
            break
    else:
        raise BaseError(f"ALTCHA unsolved within maxnumber={maxnumber}")
    payload = {
        "algorithm": challenge["algorithm"],
        "challenge": target,
        "number": number,
        "salt": salt,
        "signature": challenge["signature"],
        "took": int((time.time() - started) * 1000),
    }
    log.debug("ALTCHA solved: number=%s took=%sms", number, payload["took"])
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _ajax_args(body):
    match = re.search(r'<extension ln="primefaces" type="args">(\{.*?\})</extension>', body, re.S)
    return json.loads(match.group(1)) if match else {}


def _get_view_state(body):
    match = (re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"', body)
             or re.search(r'<update id="[^"]*ViewState[^"]*"><!\[CDATA\[(.*?)\]\]></update>', body, re.S))
    return match.group(1) if match else None


def _value_of(cell):
    field = cell.xpath('.//input[not(@type="hidden")] | .//textarea')
    if field:
        node = field[0]
        return _clean(node.get("value", "") if node.tag == "input" else node.text_content())
    for script in cell.xpath(".//script"):
        script.getparent().remove(script)
    return _clean(cell.text_content())


def _datatables_in(scope):
    for body in scope.xpath('.//tbody[contains(@class,"ui-datatable-data")]'):
        table = body.xpath("ancestor::table[1]")
        headers = [_clean(t) for t in table[0].xpath(
            './/thead//th//span[contains(@class,"ui-column-title")]/text()')] if table else []
        rows = []
        for tr in body.xpath("./tr"):
            cells = [_clean(td.text_content()) for td in tr.xpath("./td")]
            if not cells or any("No se ha encontrado" in c for c in cells):
                continue
            rows.append(dict(zip(headers, cells)) if headers else cells)
        if not rows:
            continue
    return {"rows": rows}


def _fields_in(scope):
    fields = {}
    labels = scope.xpath(
        './/td[count(label)=1 and not(.//input) and not(.//textarea)][not(ancestor::div[contains(@class,"ui-dialog")])]'
        '[not(ancestor::tbody[contains(@class,"ui-datatable-data")])]/label'
    )
    for label in labels:
        key = _clean(label.text_content()).strip(":").strip()
        if not key:
            continue
        value_td = label.xpath('../following-sibling::td[1]')
        value = _value_of(value_td[0]) if value_td else ''
        fields[key] = value
    return fields


def _parse_doc(doc):
    sections = {}
    for header in doc.xpath('//*[contains(@class,"ui-accordion-header")]'):
        title = _clean(header.text_content())
        content = header.xpath('following-sibling::*[contains(@class,"ui-accordion-content")][1]')
        if not title or not content:
            continue
        fields = _fields_in(content[0])
        if fields:
            sections[title] = {**sections.get(title, {}), **fields}
    return sections | _datatables_in(doc)


def parse_panel(body):
    return _parse_doc(_document(body))


def parse_result_page(body):
    doc = _document(body)
    banner = doc.xpath('//div[contains(@style,"barra.png")]')
    return {"company": _clean(banner[0].text_content()) if banner else None, **_parse_doc(doc)}


def _document(body):
    return lxml.html.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", body))


def _clean(text):
    return re.sub(r"\s+", " ", text or "").strip()
