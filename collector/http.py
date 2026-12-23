"""Basit HTTP yardımcıları (urllib)."""
import errno
import hashlib
import ipaddress
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from . import USER_AGENT

LIMIT_WORDS = re.compile(r"limit|aşıl|asil|quota|kota|too many", re.I)

# Bellekte okunan yanıtların (SOAP, REST, CKAN package_show) üst sınırı. En büyük gerçek yanıt günlük görev arşivi
# (GetIettArsivGorev_json: ~20 MB JSON, 55 bin görev); filo ~1,1 MB. Aşılırsa yanıt hata olarak kaydedilir.
MAX_RESPONSE_BYTES = 128 * 1024 * 1024
# Diske akışla indirilen CKAN/CSV dosyası başına üst sınır. En büyük gerçek dosya İETT hat güzergahları GeoJSON'u
# (~257 MB, 13 Ekim 2026); trafik duyuruları CSV'si ondan küçük.
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
# İndirmeden sonra diskte en az bu kadar boş alan kalmalı (toplayıcının ham yazımları sürsün).
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
# Yönlendirme yanıtının gövdesinden okunacak en fazla bayt (urllib gövdeyi okuyup atar).
_REDIRECT_BODY_MAX = 64 * 1024

# CKAN kaynak dosyalarının indirilebileceği ana makineler (yalnız https). Gerçek kayıtlarda kaynak URL'leri
# https://data.ibb.gov.tr/dataset/<paket>/resource/<kaynak>/download/<ad> biçiminde. Komut satırından
# --ckan-download-host ile genişletilir.
ALLOWED_DOWNLOAD_HOSTS = ("data.ibb.gov.tr",)
MAX_REDIRECTS = 3

_HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
_URL_CHARS = re.compile(r"[\x21-\x7e]+")  # boşluk, denetim karakteri, ASCII dışı yok
_DEFAULT_PORT = {"http": 80, "https": 443}


class LimitExceeded(Exception):
    """Servis istek limitinin aşıldığını bildirdi (HTTP 429 veya limit metni)."""


class HttpError(Exception):
    def __init__(self, code: int, body: str):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code = code
        self.body = body


class ResponseTooLarge(Exception):
    """Yanıt ya da dosya boyut sınırını aştı; kısmi veri saklanmaz."""


class InsufficientSpace(Exception):
    """İndirme için diskte yeterli boş alan yok."""


class UnsafeUrl(ValueError):
    """URL indirme politikasına uymuyor (şema, ana makine, port, yönlendirme)."""


class UnsafePath(ValueError):
    """Hedef yol indirme kökünün dışına çıkıyor ya da güvenli değil."""


def _origin(url: str):
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    return scheme, (p.hostname or "").lower(), p.port or _DEFAULT_PORT.get(scheme)


class UrlPolicy:
    """Upstream'den (CKAN kaydından) gelen URL'ler için izin denetimi.

    Yalnız https, izin listesindeki ana makineler, varsayılan port; kullanıcı bilgisi, IP literal, localhost ve
    yazdırılamaz karakter reddedilir. `trusted_origins`: operatörün verdiği taban URL'lerin kökeni (ör. --ckan-url)
    olduğu gibi kabul edilir; yalnız yapılandırmadan gelir, kayıttan gelmez.
    """

    def __init__(self, hosts=ALLOWED_DOWNLOAD_HOSTS, trusted_origins=()):
        self.hosts = frozenset(h.lower().rstrip(".") for h in hosts)
        self.trusted = frozenset(_origin(u) for u in trusted_origins)

    def check(self, url) -> str:
        if not isinstance(url, str) or not _URL_CHARS.fullmatch(url) or "\\" in url:
            raise UnsafeUrl("URL boş, metin değil ya da yazdırılamaz/ASCII dışı karakter içeriyor")
        try:
            p = urllib.parse.urlsplit(url)
            port = p.port
        except ValueError as e:
            raise UnsafeUrl(f"URL ayrıştırılamadı: {e}") from None
        if "@" in p.netloc:
            raise UnsafeUrl("URL'de kullanıcı bilgisi var")
        scheme = p.scheme.lower()
        host = (p.hostname or "").lower()
        if (scheme, host, port or _DEFAULT_PORT.get(scheme)) in self.trusted:
            return url
        if scheme != "https":
            raise UnsafeUrl(f"şema izinli değil: {scheme or '-'}")
        if not host:
            raise UnsafeUrl("ana makine yok")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise UnsafeUrl("IP adresi hedefi izinli değil")
        host = host.rstrip(".")
        if (not _HOSTNAME.fullmatch(host) or host.rsplit(".", 1)[-1].isdigit()
                or host == "localhost" or host.endswith(".localhost")):
            raise UnsafeUrl("ana makine adı geçersiz")
        if port not in (None, 443):
            raise UnsafeUrl(f"port izinli değil: {port}")
        if host not in self.hosts:
            raise UnsafeUrl(f"ana makine izin listesinde değil: {host}")
        return url


def _drain_close(fp, limit: int):
    try:
        fp.read(limit)
    except Exception:
        pass
    try:
        fp.close()
    except Exception:
        pass


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Her yönlendirme adımında aynı politika; en fazla MAX_REDIRECTS yönlendirme."""
    max_redirections = MAX_REDIRECTS

    def __init__(self, policy: UrlPolicy):
        super().__init__()
        self.policy = policy

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib izinsiz şemayı (file: vb.) HTTPError ile reddeder; hepsi aynı hata türüyle reddedilsin diye önce
        # ham Location denetlenir. Son biçim redirect_request'te yeniden denetlenir.
        loc = headers.get("location") or headers.get("uri")
        if loc is not None:
            try:
                self.policy.check(urllib.parse.urljoin(req.full_url, loc))
            except UnsafeUrl as e:
                _drain_close(fp, 0)
                raise UnsafeUrl(f"yönlendirme reddedildi: {e}") from None
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hops = len(getattr(req, "redirect_dict", {})) + 1
        try:
            if hops > MAX_REDIRECTS:
                raise UnsafeUrl(f"{MAX_REDIRECTS} yönlendirmeden fazlası")
            self.policy.check(newurl)
        except UnsafeUrl as e:
            _drain_close(fp, 0)
            raise UnsafeUrl(f"yönlendirme reddedildi: {e}") from None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        # urllib yönlendirme gövdesini sınırsız okur; okumadan önce sınırla ve kapat.
        _drain_close(fp, _REDIRECT_BODY_MAX)
        return new


def _open(req, timeout: float, policy: UrlPolicy | None):
    if policy is None:
        return urllib.request.urlopen(req, timeout=timeout)
    policy.check(req.full_url)
    return urllib.request.build_opener(_SafeRedirectHandler(policy)).open(req, timeout=timeout)


def _read_capped(r, limit: int) -> bytes:
    parts, size = [], 0
    while True:
        chunk = r.read(min(1 << 20, limit + 1 - size))
        if not chunk:
            return b"".join(parts)
        size += len(chunk)
        if size > limit:
            raise ResponseTooLarge(f"yanıt {limit} baytı aşıyor")
        parts.append(chunk)


def request(url: str, *, data: bytes | None = None, headers: dict | None = None,
            timeout: float = 60, max_bytes: int | None = None, policy: UrlPolicy | None = None) -> bytes:
    limit = MAX_RESPONSE_BYTES if max_bytes is None else max_bytes
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with _open(req, timeout, policy) as r:
            return _read_capped(r, limit)
    except urllib.error.HTTPError as e:
        try:
            body = _read_capped(e, limit).decode("utf-8", "replace")
        finally:
            e.close()
        if e.code == 429:
            raise LimitExceeded(f"HTTP 429: {body[:300]}") from None
        raise HttpError(e.code, body) from None


def _check_free(path: str, need: int):
    free = shutil.disk_usage(path).free
    if free < need:
        raise InsufficientSpace(f"diskte {free} bayt boş, {need} gerekiyor")


def download(url: str, dest_dir: str, *, timeout: float = 600, policy: UrlPolicy | None = None,
             max_bytes: int | None = None) -> tuple[str, str, int]:
    """Büyük dosyayı parça parça geçici dosyaya indir. (geçici yol, sha256, boyut) döndürür.

    Dosya `max_bytes`'ı (varsayılan MAX_DOWNLOAD_BYTES) aşarsa ya da diskte boyut + MIN_FREE_BYTES kadar yer yoksa
    geçici dosya silinir ve hata yükseltilir. `policy` verilirse URL ve her yönlendirme denetlenir.
    """
    limit = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    os.makedirs(dest_dir, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha256()
    size = 0
    with _open(req, timeout, policy) as r:
        try:
            length = int(r.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length > limit:
            raise ResponseTooLarge(f"dosya {length} bayt, sınır {limit}")
        _check_free(dest_dir, (length if length >= 0 else limit) + MIN_FREE_BYTES)
        fd, tmp = tempfile.mkstemp(dir=dest_dir, suffix=".part")  # O_EXCL ile, yalnız sahibine açık
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise ResponseTooLarge(f"dosya {limit} baytı aşıyor")
                    h.update(chunk)
                    out.write(chunk)
        except BaseException:
            os.unlink(tmp)
            raise
    return tmp, h.hexdigest(), size


SAFE_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
MAX_NAME_LEN = 120


def safe_file_name(*candidates, digest: str) -> str:
    """Upstream'den gelen adaylardan ilk kullanılabilir dosya adı; hiçbiri olmazsa içerik özetinden.

    Yalnız [A-Za-z0-9._-] kalır (diğer karakter dizileri tek `_`), baştaki noktalar atılır, uzunluk
    MAX_NAME_LEN ile sınırlanır (uzantı korunur). Noktayla başlamayan, MAX_NAME_LEN'den kısa ASCII adlarda sonuç
    eski kuralla (`[^\\w.\\-]+` → `_`) aynıdır; gerçek CKAN adları değişmez.
    """
    for c in candidates:
        if not isinstance(c, str):
            continue
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", c).lstrip(".")
        if len(name) > MAX_NAME_LEN:
            stem, ext = os.path.splitext(name)
            ext = ext if len(ext) <= 16 else ""
            name = stem[:MAX_NAME_LEN - len(ext)] + ext
        if name and SAFE_NAME.fullmatch(name):
            return name
    return f"sha256-{digest[:16]}"


def contained_path(root: str, *parts: str) -> str:
    """root/parts... yolunu döndürür; her parça güvenli ad olmalı ve çözülmüş yol root'un altında kalmalı.

    Var olan hedef sembolik bağlantı ya da klasörse reddedilir. Dönen yol çözülmemiş biçimdedir (göreli yol kaydı
    eskisiyle aynı kalsın).
    """
    for p in parts:
        if not isinstance(p, str) or not SAFE_NAME.fullmatch(p) or len(p) > 255:
            raise UnsafePath(f"güvenli olmayan yol parçası: {p!r}"[:200])
    path = os.path.join(root, *parts)
    real_root = os.path.realpath(root)
    real = os.path.realpath(path)
    if real == real_root or os.path.commonpath([real_root, real]) != real_root:
        raise UnsafePath(f"yol indirme kökünün dışında: {real}")
    if os.path.islink(path) or os.path.isdir(path):
        raise UnsafePath(f"hedef sembolik bağlantı ya da klasör: {path}")
    return path


def place(src: str, dst: str):
    """Geçici dosyayı hedefe taşı. Hedef var ise (aynı güvenli ad) yerine geçer; bağlantı izlenmez."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.replace(src, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    fd, part = tempfile.mkstemp(dir=os.path.dirname(dst), suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            shutil.copyfileobj(f, out)
        os.replace(part, dst)
    except BaseException:
        os.unlink(part)
        raise
    os.unlink(src)
