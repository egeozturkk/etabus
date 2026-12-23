"""GTFS-Realtime TripUpdates için bağımlılıksız protobuf kodlayıcı (sadece kullandığımız alanlar).

Alan numaraları gtfs-realtime.proto'dan: FeedMessage{header=1, entity=2}, FeedHeader{version=1,
incrementality=2, timestamp=3}, FeedEntity{id=1, trip_update=3}, TripUpdate{trip=1,
stop_time_update=2, timestamp=4, delay=5}, TripDescriptor{trip_id=1, start_time=2, start_date=3,
schedule_relationship=4, route_id=5}, StopTimeUpdate{stop_sequence=1, arrival=2, departure=3,
stop_id=4, schedule_relationship=5}, StopTimeEvent{delay=1, time=2, uncertainty=3}.
"""
from dataclasses import dataclass, field


def _varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64  # int32/int64 negatifleri 10 baytlık varint olarak kodlanır
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _key(num: int, wire: int) -> bytes:
    return _varint((num << 3) | wire)


def f_varint(num: int, v: int) -> bytes:
    return _key(num, 0) + _varint(v)


def f_bytes(num: int, v: bytes | str) -> bytes:
    b = v.encode("utf-8") if isinstance(v, str) else v
    return _key(num, 2) + _varint(len(b)) + b


@dataclass
class StopTimeUpdate:
    stop_sequence: int | None = None
    stop_id: str | None = None
    arrival_delay: int | None = None  # sn
    departure_delay: int | None = None
    arrival_time: int | None = None  # epoch sn
    departure_time: int | None = None
    uncertainty: int | None = None

    def encode(self) -> bytes:
        out = b""
        if self.stop_sequence is not None:
            out += f_varint(1, self.stop_sequence)
        for num, delay, t in ((2, self.arrival_delay, self.arrival_time), (3, self.departure_delay, self.departure_time)):
            if delay is None and t is None:
                continue
            ev = b""
            if delay is not None:
                ev += f_varint(1, delay)
            if t is not None:
                ev += f_varint(2, t)
            if self.uncertainty is not None:
                ev += f_varint(3, self.uncertainty)
            out += f_bytes(num, ev)
        if self.stop_id is not None:
            out += f_bytes(4, self.stop_id)
        return out


@dataclass
class TripUpdate:
    trip_id: str
    start_date: str | None = None  # YYYYMMDD
    start_time: str | None = None  # HH:MM:SS
    route_id: str | None = None
    delay: int | None = None
    timestamp: int | None = None
    canceled: bool = False  # TripDescriptor.schedule_relationship = CANCELED (3)
    stop_time_updates: list[StopTimeUpdate] = field(default_factory=list)

    def encode(self) -> bytes:
        trip = f_bytes(1, self.trip_id)
        if self.start_time:
            trip += f_bytes(2, self.start_time)
        if self.start_date:
            trip += f_bytes(3, self.start_date)
        if self.canceled:
            trip += f_varint(4, 3)
        if self.route_id:
            trip += f_bytes(5, self.route_id)
        out = f_bytes(1, trip)
        for stu in self.stop_time_updates:
            out += f_bytes(2, stu.encode())
        if self.timestamp is not None:
            out += f_varint(4, self.timestamp)
        if self.delay is not None:
            out += f_varint(5, self.delay)
        return out


def feed(updates: list[TripUpdate], timestamp: int) -> bytes:
    header = f_bytes(1, "2.0") + f_varint(2, 0) + f_varint(3, timestamp)  # FULL_DATASET
    out = f_bytes(1, header)
    for i, tu in enumerate(updates):
        out += f_bytes(2, f_bytes(1, f"tu{i}") + f_bytes(3, tu.encode()))
    return out
