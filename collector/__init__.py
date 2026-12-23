"""İstMap canlı veri toplayıcı.

İETT SOAP servislerinden ve İBB Açık Veri Portalı'ndan ham veriyi kayıpsız biriktirir.
Sadece Python standart kütüphanesi kullanılır.
"""

import os

__version__ = "0.1.0"

# İsteğe bağlı iletişim bilgisi (ör. proje adresi): ISTMAP_CONTACT ortam değişkeni; yoksa yalnız istemci adı gider
CONTACT = os.environ.get("ISTMAP_CONTACT", "").strip()
USER_AGENT = f"IstMap-collector/{__version__}" + (f" (+{CONTACT})" if CONTACT else "")
