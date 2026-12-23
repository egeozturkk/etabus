"""Testler için sahte İETT ASMX + İBB REST/CKAN sunucusu. Gerçek API'ye asla istek atılmaz.

- GET  <servis>.asmx?wsdl          -> docs/wsdl/<servis>.wsdl
- POST <servis>.asmx               -> SOAPAction'daki metoda göre `responses[metot]` (JSON) zarfı
- SeferGerceklesme'ye `limit_after` çağrıdan sonra HTTP 500 + "limit aşıldı" fault'u
- /tkm/..., /metro/..., /ckan/api/3/action/package_show, /files/<ad> REST uçları
"""
import json
import os
import re
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WSDL_DIR = os.path.join(ROOT, "docs", "wsdl")

SERVICE_BY_PATH = {
    "/iett/FiloDurum/SeferGerceklesme.asmx": "SeferGerceklesme",
    "/iett/UlasimAnaVeri/HatDurakGuzergah.asmx": "HatDurakGuzergah",
    "/iett/UlasimDinamikVeri/Duyurular.asmx": "Duyurular",
    "/iett/ibb/ibb360.asmx": "ibb360",
    "/iett/UlasimAnaVeri/PlanlananSeferSaati.asmx": "PlanlananSeferSaati",
}

FLEET = [{"Operator": "İETT", "Garaj": "G1", "KapiNo": "X-472", "Saat": "10:24:56",
          "Boylam": "29.0", "Enlem": "41.0", "Hiz": "12", "Plaka": "34 X 1"},
         {"Operator": "ÖHO", "Garaj": None, "KapiNo": "A-001", "Saat": "10:24:50",
          "Boylam": "29.1", "Enlem": "41.1", "Hiz": "0", "Plaka": "34 X 2"}]


def line_rows(hat):
    return [{"kapino": f"{hat}-1", "boylam": "29", "enlem": "41", "hatkodu": hat,
             "guzergahkodu": f"{hat}_G_D0", "hatad": hat, "yon": "X",
             "son_konum_zamani": "2026-10-13 10:24:57", "yakinDurakKodu": "1"}]


def fault(text):
    return ('<?xml version="1.0" encoding="utf-8"?><soap:Envelope '
            'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><soap:Fault>'
            f'<faultcode>soap:Server</faultcode><faultstring>{escape(text)}</faultstring>'
            '</soap:Fault></soap:Body></soap:Envelope>')


class FakeServer:
    def __init__(self, limit_after: int | None = None):
        self.limit_after = limit_after
        self.calls = []  # (servis, metot|'WSDL'|path, params)
        self.lock = threading.Lock()
        self.responses = {
            "GetFiloAracKonum_json": lambda p: FLEET,
            "GetHatOtoKonum_json": lambda p: line_rows(p.get("HatKodu", "")),
            "GetHat_json": lambda p: [{"SHATKODU": "500T"}, {"SHATKODU": "15F"}],
            "GetDurak_json": lambda p: [{"SDURAKKODU": 1}],
            "GetDuyurular_json": lambda p: [{"HAT": "500T", "BILGI": "test"}],
            "GetIettArsivGorev_json": lambda p: [{"SKAPINUMARA": "X-472", "SHATKODU": "500T"}],
            "GetPlanlananSeferSaati_json": lambda p: [{"SHATKODU": p.get("HatKodu"), "DT": "06:00"}],
        }
        self.files = {}  # /files/<ad> -> bytes
        self.packages = {}  # CKAN paket adı -> kaynak listesi
        self.json_routes = {
            "/tkm/api/TrafficData/v1/TrafficIndexHistory/1/5M":
                [{"TrafficIndex": 49, "TrafficIndexDate": "2026-10-13T10:55:00"}],
            "/metro/api/MetroMobile/V2/GetServiceStatuses":
                {"Success": True, "Error": None, "Data": [{"LineName": "M7", "IsActive": True}]},
        }
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def count(self, service=None, method=None):
        with self.lock:
            return sum(1 for s, m, _ in self.calls
                       if (service is None or s == service) and (method is None or m == method))

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype):
                data = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path in SERVICE_BY_PATH and query.lower() == "wsdl":
                    svc = SERVICE_BY_PATH[path]
                    with srv.lock:
                        srv.calls.append((svc, "WSDL", {}))
                    with open(os.path.join(WSDL_DIR, f"{svc}.wsdl"), "rb") as f:
                        return self._send(200, f.read(), "text/xml; charset=utf-8")
                with srv.lock:
                    srv.calls.append(("rest", path, {"query": query}))
                if path in srv.json_routes:
                    return self._send(200, json.dumps(srv.json_routes[path], ensure_ascii=False),
                                      "application/json; charset=utf-8")
                if path == "/ckan/api/3/action/package_show":
                    pkg = re.search(r"id=([^&]+)", query).group(1)
                    res = srv.packages.get(pkg, [])
                    return self._send(200, json.dumps({"success": True, "result": {
                        "name": pkg, "resources": res}}), "application/json")
                if path in srv.files:
                    return self._send(200, srv.files[path], "application/octet-stream")
                self._send(404, "not found", "text/plain")

            def do_POST(self):
                svc = SERVICE_BY_PATH.get(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                action = self.headers.get("SOAPAction", "").strip('"')
                method = action.rsplit("/", 1)[-1]
                root = ET.fromstring(body)
                params = {}
                for el in root.iter():
                    if el.tag.endswith("}" + method):
                        params = {c.tag.split("}")[-1]: (c.text or "") for c in el}
                with srv.lock:
                    srv.calls.append((svc, method, params))
                    n = sum(1 for s, _, _ in srv.calls if s == "SeferGerceklesme")
                if svc == "SeferGerceklesme" and srv.limit_after is not None and n > srv.limit_after:
                    return self._send(500, fault("Saatlik istek limiti aşıldı."), "text/xml")
                if svc is None or method not in srv.responses:
                    return self._send(500, fault(f"bilinmeyen metot {method}"), "text/xml")
                payload = json.dumps(srv.responses[method](params), ensure_ascii=False)
                tns = "http://tempuri.org/"
                env = ('<?xml version="1.0" encoding="utf-8"?><soap:Envelope '
                       'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
                       f'<{method}Response xmlns="{tns}"><{method}Result>{escape(payload)}'
                       f'</{method}Result></{method}Response></soap:Body></soap:Envelope>')
                self._send(200, env, "text/xml; charset=utf-8")

        return H
