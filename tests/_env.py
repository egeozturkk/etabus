"""Test ortamı yardımcıları: yavaş ortam (VM: 2 çekirdek, nice 15, canlı servis aynı anda) ve eksik araçlar."""
import os
import shutil
import unittest

SLOW_FACTOR = 5


def slow_env():
    """Yavaş ortam: ISTMAP_SLOW=1, en çok 2 çekirdek ya da yüksek anlık yük (1 dk ortalaması)."""
    v = os.environ.get("ISTMAP_SLOW")
    if v is not None and v != "":
        return v not in ("0", "false", "no")
    n = os.cpu_count() or 1
    if n <= 2:
        return True
    try:                                    # makine başka işlerle meşgulse (yük >= çekirdeğin ~%75'i) de yavaş say
        return os.getloadavg()[0] >= 0.75 * n
    except (OSError, AttributeError):
        return False


def scale(t):
    """Bekleme/zaman aşımı süresi: yavaş ortamda x5."""
    return t * SLOW_FACTOR if slow_env() else t


def skip_if_slow(case):
    """Saf performans bütçesi testinde çağrılır (test gövdesinde ya da setUp'ta)."""
    if slow_env():
        case.skipTest("yavaş ortam: performans bütçesi atlandı")


def require_git():
    if shutil.which("git") is None:
        raise unittest.SkipTest("git yok: git gerektiren testler atlandı")


def require_node():
    if shutil.which("node") is None:
        raise unittest.SkipTest("node yok: JS testleri atlandı")
