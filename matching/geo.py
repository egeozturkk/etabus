"""Yerel düzlem izdüşümü ve çizgi geometrisi yardımcıları (İstanbul için eşdikdörtgen yaklaşım)."""
import math

LON0, LAT0 = 29.0, 41.0
KX = 111_320.0 * math.cos(math.radians(LAT0))  # m / derece boylam
KY = 110_540.0  # m / derece enlem


def to_xy(lon: float, lat: float) -> tuple[float, float]:
    return (lon - LON0) * KX, (lat - LAT0) * KY


def simplify(points: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas–Peucker (yinelemeli)."""
    if len(points) < 3:
        return list(points)
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = points[a]
        bx, by = points[b]
        best, idx = -1.0, -1
        for i in range(a + 1, b):
            d = seg_dist(points[i][0], points[i][1], ax, ay, bx, by)[0]
            if d > best:
                best, idx = d, i
        if best > tol:
            keep[idx] = True
            stack.append((a, idx))
            stack.append((idx, b))
    return [p for p, k in zip(points, keep) if k]


def seg_dist(px, py, ax, ay, bx, by) -> tuple[float, float]:
    """Noktanın AB doğru parçasına uzaklığı ve parça üzerindeki oran (0..1)."""
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    qx, qy = ax + t * dx, ay + t * dy
    return math.hypot(px - qx, py - qy), t
