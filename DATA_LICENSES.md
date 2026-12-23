# Data licences

The MIT licence in [LICENSE](LICENSE) covers the source code of this project. It does **not** cover the data samples
listed here; those keep their own terms.

## Transit data (İBB / İETT)

Files: `docs/samples/GetHat_json.json` (public line list), `docs/wsdl/`, `ref/`, `priority_lines.txt`, and the measurements
reported in `docs/`.

- Source: İstanbul Metropolitan Municipality (İBB) Open Data Portal and its public web services,
  <https://data.ibb.gov.tr>.
- Licence: İBB Open Data Licence, <https://data.ibb.gov.tr/license>. Reuse, including commercial reuse, requires
  attribution.
- Attribution text prescribed by the licence: *Atıf 4.0 Uluslararası (CC BY 4.0) kapsamında lisanslanan kamu sektörü
  bilgilerini içerir.*
- Changes: the line list is truncated to 300 records.

The vehicle-position and task samples in `docs/samples/` (`GetFiloAracKonum_json`, `GetHatOtoKonum_json`,
`GetIettArsivGorev_json`) are **made up**. They copy the format of the real responses, not their content. No real vehicle,
licence plate, position or task record is published here.

This project is independent. It is not affiliated with, or endorsed by, İBB, İETT or any
other operator.
