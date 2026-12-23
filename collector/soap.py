"""İETT ASMX servisleri için SOAP 1.1 istemcisi.

WSDL'den otomatik keşif: targetNamespace, her operasyonun soapAction'ı ve parametre adları
(şema sırasıyla). Kod parametreleri konumsal verir, adlar WSDL'den eşlenir.
"""
import json
import logging
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

from .budget import Budget
from .http import LIMIT_WORDS, HttpError, LimitExceeded, request

log = logging.getLogger(__name__)

WSDL_NS = "http://schemas.xmlsoap.org/wsdl/"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
SOAP11_NS = "http://schemas.xmlsoap.org/wsdl/soap/"
ENV_NS = "http://schemas.xmlsoap.org/soap/envelope/"

WSDL_MAX_AGE = 7 * 24 * 3600

# Servis adı -> taban URL'e göre yol. `budgeted`: saatlik limitli servis (SeferGerceklesme).
SERVICES = {
    "SeferGerceklesme": ("/FiloDurum/SeferGerceklesme.asmx", True),
    "HatDurakGuzergah": ("/UlasimAnaVeri/HatDurakGuzergah.asmx", False),
    "Duyurular": ("/UlasimDinamikVeri/Duyurular.asmx", False),
    "ibb360": ("/ibb/ibb360.asmx", False),
    "PlanlananSeferSaati": ("/UlasimAnaVeri/PlanlananSeferSaati.asmx", False),
}


class SoapFault(Exception):
    pass


class BudgetUnavailable(Exception):
    """Saatlik bütçede yer yok; çağrı yapılmadı."""


@dataclass
class Operation:
    action: str
    params: list[str]


@dataclass
class Wsdl:
    tns: str
    ops: dict[str, Operation] = field(default_factory=dict)


def parse_wsdl(data: bytes) -> Wsdl:
    root = ET.fromstring(data)
    tns = root.get("targetNamespace") or "http://tempuri.org/"
    elements = {}
    for schema in root.iter(f"{{{XSD_NS}}}schema"):
        for el in schema.findall(f"{{{XSD_NS}}}element"):
            elements[el.get("name")] = el
    ops = {}
    for binding in root.iter(f"{{{WSDL_NS}}}binding"):
        if binding.find(f"{{{SOAP11_NS}}}binding") is None:
            continue  # sadece SOAP 1.1 bağlaması
        for op in binding.findall(f"{{{WSDL_NS}}}operation"):
            so = op.find(f"{{{SOAP11_NS}}}operation")
            name = op.get("name")
            el = elements.get(name)
            params = []
            if el is not None:
                params = [c.get("name") for c in el.iter(f"{{{XSD_NS}}}element")
                          if c is not el and c.get("name")]
            ops[name] = Operation(action=(so.get("soapAction") if so is not None else "")
                                  or f"{tns}{name}", params=params)
    return Wsdl(tns=tns, ops=ops)


def build_envelope(tns: str, method: str, params: list[str], args: tuple) -> bytes:
    if len(args) > len(params):
        raise ValueError(f"{method}: {len(args)} argüman verildi, WSDL'de {len(params)} parametre var")
    inner = "".join(f"<{p}>{escape(str(v))}</{p}>" for p, v in zip(params, args))
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="{ENV_NS}"><soap:Body>'
        f'<{method} xmlns="{tns}">{inner}</{method}>'
        "</soap:Body></soap:Envelope>"
    ).encode("utf-8")


def parse_response(data: bytes, method: str):
    """`<Metot>Result` metnini döndürür; JSON ise parse edilmiş halini. Fault -> SoapFault/LimitExceeded."""
    root = ET.fromstring(data)
    for el in root.iter():
        if el.tag == f"{{{ENV_NS}}}Fault":
            text = " ".join(t.strip() for t in el.itertext() if t.strip())
            if LIMIT_WORDS.search(text):
                raise LimitExceeded(text[:500])
            raise SoapFault(text[:500])
    for el in root.iter():
        if el.tag.endswith("}" + method + "Result") or el.tag == method + "Result":
            text = el.text or ""
            try:
                return json.loads(text)
            except ValueError:
                return text
    raise SoapFault(f"{method}Result elemanı yanıtta yok")


class SoapClient:
    def __init__(self, base_url: str, state_dir: str, budget: Budget, timeout: float = 60,
                 fallback_wsdl_dir: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.cache_dir = os.path.join(state_dir, "wsdl")
        self.budget = budget
        self.timeout = timeout
        self.fallback_wsdl_dir = fallback_wsdl_dir
        self._wsdl: dict[str, Wsdl] = {}

    def url(self, service: str) -> str:
        return self.base_url + SERVICES[service][0]

    def wsdl(self, service: str, refresh: bool = False) -> Wsdl:
        if service in self._wsdl and not refresh:
            return self._wsdl[service]
        path = os.path.join(self.cache_dir, f"{service}.wsdl")
        fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < WSDL_MAX_AGE
        data = None
        if refresh or not fresh:
            budgeted = SERVICES[service][1]
            if budgeted and not self.budget.try_acquire(reserve=1):
                log.info("%s WSDL yenilemesi bütçe yüzünden ertelendi", service)
            else:
                try:
                    data = request(self.url(service) + "?wsdl", timeout=self.timeout)
                    parse_wsdl(data)  # geçerli değilse önbelleği bozma
                    os.makedirs(self.cache_dir, exist_ok=True)
                    with open(path + ".tmp", "wb") as f:
                        f.write(data)
                    os.replace(path + ".tmp", path)
                    log.info("%s WSDL indirildi", service)
                except LimitExceeded:
                    if budgeted:
                        self.budget.block_until_next_hour()
                    data = None
                except Exception as e:
                    log.warning("%s WSDL indirilemedi: %s", service, e)
                    data = None
        if data is None:
            for p in (path, os.path.join(self.fallback_wsdl_dir or "", f"{service}.wsdl")):
                if p and os.path.exists(p):
                    with open(p, "rb") as f:
                        data = f.read()
                    break
        if data is None:
            raise RuntimeError(f"{service} WSDL'i yok (ağ ve önbellek başarısız)")
        self._wsdl[service] = parse_wsdl(data)
        return self._wsdl[service]

    def call(self, service: str, method: str, *args, reserve: int = 0):
        w = self.wsdl(service)
        op = w.ops.get(method)
        if op is None:
            raise SoapFault(f"{service} WSDL'inde {method} yok")
        body = build_envelope(w.tns, method, op.params, args)
        budgeted = SERVICES[service][1]
        if budgeted and not self.budget.try_acquire(reserve=reserve):
            raise BudgetUnavailable(service)
        try:
            data = request(self.url(service), data=body, timeout=self.timeout, headers={
                "Content-Type": "text/xml; charset=utf-8",
                "SOAPAction": f'"{op.action}"',
            })
            return parse_response(data, method)
        except HttpError as e:
            # ASMX, SOAP fault'ları HTTP 500 ile döndürür: gövdedeki fault'u ayrıştır.
            if "Envelope" in e.body:
                try:
                    parse_response(e.body.encode("utf-8"), method)
                except LimitExceeded:
                    if budgeted:
                        self.budget.block_until_next_hour()
                    raise
                except SoapFault:
                    raise
            if LIMIT_WORDS.search(e.body):
                if budgeted:
                    self.budget.block_until_next_hour()
                raise LimitExceeded(str(e)) from None
            raise
        except LimitExceeded:
            if budgeted:
                self.budget.block_until_next_hour()
            raise

    def params_for(self, service: str, method: str, args: tuple) -> dict:
        op = self.wsdl(service).ops.get(method)
        names = op.params if op else [f"arg{i}" for i in range(len(args))]
        return dict(zip(names, args))
