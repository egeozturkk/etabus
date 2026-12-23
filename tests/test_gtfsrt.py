"""GTFS-RT kodlayıcı: elle çözülen protobuf baytlarıyla alan alan kontrol."""
import unittest

from realtime.gtfsrt import StopTimeUpdate, TripUpdate, _varint, feed


def decode(buf: bytes):
    """Basit protobuf çözücü: [(alan, tür, değer)]; iç mesajlar bytes olarak kalır."""
    i, out = 0, []
    while i < len(buf):
        key, i = _read_varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _read_varint(buf, i)
        elif wire == 2:
            n, i = _read_varint(buf, i)
            v, i = buf[i:i + n], i + n
        else:
            raise ValueError(wire)
        out.append((num, wire, v))
    return out


def _read_varint(buf, i):
    shift = n = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, i


class GtfsRtTest(unittest.TestCase):
    def test_varint(self):
        self.assertEqual(_varint(1), b"\x01")
        self.assertEqual(_varint(300), b"\xac\x02")
        self.assertEqual(len(_varint(-1)), 10)

    def test_feed_structure(self):
        tu = TripUpdate("T1", start_date="20261015",
                        stop_time_updates=[StopTimeUpdate(stop_sequence=1, departure_delay=600)])
        msg = decode(feed([tu], 1_790_000_000))
        self.assertEqual([m[0] for m in msg], [1, 2])
        header = decode(msg[0][2])
        self.assertEqual(header[0][2], b"2.0")
        self.assertEqual(header[2][2], 1_790_000_000)
        entity = decode(msg[1][2])
        self.assertEqual(entity[0][2], b"tu0")
        trip_update = decode(entity[1][2])
        trip = decode(trip_update[0][2])
        self.assertEqual(trip, [(1, 2, b"T1"), (3, 2, b"20261015")])
        stu = decode(trip_update[1][2])
        self.assertEqual(stu[0], (1, 0, 1))
        dep = decode(stu[1][2])
        self.assertEqual(stu[1][0], 3)
        self.assertEqual(dep, [(1, 0, 600)])


if __name__ == "__main__":
    unittest.main()
